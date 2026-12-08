"""Bridge between the Home Assistant state machine and the ProstoCAM server.

What it does:

* sends the catalog of matching entities (domains and device classes chosen in
  the options) when Home Assistant has started and whenever the entity, device
  or area registry changes;
* listens to `state_changed` and queues every transition of an entity the
  subscriber enabled in the ProstoCAM web account, and of every alarm panel
  (the server returns the enabled list and its limits in each reply);
* sends the queue in order: sensors in batches to `/events`, alarm panel modes
  one by one to `/alarm`. A failed request stays in the queue and is retried
  with a backoff, a new event retries at once; sequence numbers make a resent
  batch harmless. The queue and the counter survive a restart;
* reports the mode of each alarm panel at start (`initial`, not an event);
* reports the current state of each enabled entity at start and when the server
  enables it (a snapshot: `from_state` == `to_state`, so the server takes it for
  no alarm), at most once a minute per entity; an entity with no usable state
  then gets it as soon as it has one;
* sends a heartbeat so the server knows Home Assistant is alive.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterable
from contextlib import suppress
from datetime import timedelta
import hashlib
import json
from typing import TYPE_CHECKING, Any
import time
import uuid

from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import EVENT_STATE_CHANGED, __version__ as HA_VERSION
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.data_entry_flow import UnknownFlow
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import (
    ProstoCamAuthError,
    ProstoCamClient,
    ProstoCamConnectionError,
    ProstoCamError,
    ProstoCamOutdatedError,
    ProstoCamRateLimitedError,
    ProstoCamRejectedError,
)
from .const import (
    ALARM_DOMAIN,
    AUTH_FAILURE_WINDOW,
    AUTH_FAILURES_TO_REAUTH,
    BATCH_SIZE,
    BATTERY_ATTRIBUTES,
    CATALOG_COOLDOWN,
    CONF_DEVICE_CLASSES,
    CONF_DOMAINS,
    DATA_AUTH_STRIKES,
    DEFAULT_DEVICE_CLASSES,
    DEFAULT_DOMAINS,
    DISABLED_RECHECK,
    DOMAIN,
    ERROR_NOT_FOUND,
    HEARTBEAT_INTERVAL,
    HEARTBEAT_MAX,
    HEARTBEAT_MIN,
    ISSUE_OUTDATED,
    KEY_BATTERY_LEVELS,
    KEY_CAPABILITIES,
    KEY_CATALOG_DOMAINS,
    KEY_CONFIG,
    KEY_ENABLED,
    KEY_EVENT_DOMAINS,
    KEY_HEARTBEAT_INTERVAL,
    KEY_LATE_AFTER,
    KEY_MAX_BATCH,
    KEY_MAX_CATALOG,
    KEY_PROTOCOL_VERSION,
    KEY_RESULTS,
    LATE_AFTER,
    LOGGER,
    MAX_CATALOG,
    MAX_QUEUE,
    MAX_QUEUED_S,
    MAX_USER_LENGTH,
    PATH_ALARM,
    PATH_ENTITIES,
    PATH_EVENTS,
    PATH_HEARTBEAT,
    PROTOCOL_VERSION,
    RATE_LIMIT_PAUSE,
    RETRY_MAX,
    RETRY_MIN,
    SAVE_DELAY,
    SKIP_STATES,
    SNAPSHOT_INTERVAL,
    STORAGE_VERSION,
    VERSION,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .cameras import ProstoCamCameras
    from .commands import ProstoCamCommands


def _battery_level(value: Any) -> int | None:
    """0…100 from a state or an attribute; None when it is not a level."""
    if isinstance(value, bool):
        return None
    try:
        level = float(value)
    except (TypeError, ValueError):
        return None
    if not 0 <= level <= 100:
        return None
    return round(level)


def _str_list(value: Any) -> set[str] | None:
    if not isinstance(value, list):
        return None
    return {item for item in value if isinstance(item, str)}


class ProstoCamBridge:
    """Pushes catalog, events, alarm panel modes and heartbeats to ProstoCAM."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: ProstoCamClient
    ) -> None:
        """Prepare the bridge; nothing runs until `async_start`."""
        self.hass = hass
        self.entry = entry
        self.client = client
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self.queue: deque[dict[str, Any]] = deque()
        self.stream = ""
        self.seq = 0
        # What the server said in its last reply.
        self.enabled: set[str] | None = None
        self.catalog_domains: set[str] | None = None
        self.event_domains: set[str] | None = None
        self.max_batch = BATCH_SIZE
        self.max_catalog = MAX_CATALOG
        self.heartbeat_interval = HEARTBEAT_INTERVAL
        # A new pairing was asked for (the token is believed dead). Heartbeats go on:
        # the first accepted one withdraws the request by itself.
        self.auth_failed = False
        # The last heartbeat or send failed (network, 5xx, a passing 401): the
        # entities are unavailable until the server answers again.
        self.server_unreachable = False
        # Plain 401s in a row; kept across reloads of the entry (hass.data).
        self._auth_strikes: dict[str, Any] = hass.data.setdefault(
            DATA_AUTH_STRIKES, {}
        ).setdefault(entry.entry_id, {"count": 0, "first": None})
        self.outdated = False
        # The bridge is switched off on the server (404 not_found): only heartbeats.
        self.disabled = False
        self.late_after = LATE_AFTER
        # The server takes battery levels in the catalog (config `battery_levels`).
        self.battery_levels = False
        self._battery_entities: set[str] = set()
        self.catalog_size = 0
        self.stats: dict[str, Any] = {
            "sent": 0,
            "dropped": 0,
            "rejected": 0,
            "last_success": None,
            "last_error": None,
            "last_error_at": None,
            "outcomes": {},
        }
        # Monotonic clock of HA: queued_s is a difference of two of its readings.
        self._clock = time.monotonic
        self._stopped = False
        self._unsubs: list[CALLBACK_TYPE] = []
        self._started_unsub: CALLBACK_TYPE | None = None
        self._heartbeat_unsub: CALLBACK_TYPE | None = None
        self._retry_unsub: CALLBACK_TYPE | None = None
        self._retry_delay = 0.0
        self._split_until = 0
        self._flush_task: asyncio.Task[None] | None = None
        self._catalog_hash: str | None = None
        self._catalog_pending = False
        self._hass_started = False
        self._protocol_warned = False
        # Protocol of the server and areas of the token (protocol 2), from `config`.
        self.server_protocol: int | None = None
        self.capabilities: frozenset[str] | None = None
        self._config_listeners: list[Callable[[], None]] = []
        # Cameras of ProstoCAM in Home Assistant (set up after the bridge).
        self.cameras: ProstoCamCameras | None = None
        # Relay commands of ProstoCAM (1.1.0), set up right after the bridge.
        self.commands: ProstoCamCommands | None = None
        self._last_heartbeat_try: float | None = None
        # Snapshots (1.1.1): when each entity's state last went out as it is, which
        # enabled entities still wait for one, and the timer of the waiting ones.
        self._snapshot_at: dict[str, float] = {}
        self._snapshot_owed: set[str] = set()
        self._snapshot_unsub: CALLBACK_TYPE | None = None
        self._catalog_debouncer = Debouncer(
            hass,
            LOGGER,
            cooldown=CATALOG_COOLDOWN,
            immediate=False,
            function=self.async_send_catalog,
        )

    # ------------------------------------------------------------------ filter

    @property
    def domains(self) -> set[str]:
        """Domains the subscriber chose to share."""
        return set(self.entry.options.get(CONF_DOMAINS, DEFAULT_DOMAINS))

    @property
    def device_classes(self) -> set[str]:
        """Binary sensor device classes the subscriber chose to share."""
        return set(self.entry.options.get(CONF_DEVICE_CLASSES, DEFAULT_DEVICE_CLASSES))

    def matches(self, state: State, server_domains: set[str] | None = None) -> bool:
        """Whether an entity may be shared with ProstoCAM at all."""
        if state.domain not in self.domains:
            return False
        if server_domains is not None and state.domain not in server_domains:
            return False
        entity = er.async_get(self.hass).async_get(state.entity_id)
        if entity is not None and entity.platform == DOMAIN:
            # Our own entities (camera detections, the ProstoCAM arming panel) are
            # ProstoCAM already: sending them back would make a loop.
            return False
        if state.domain == "binary_sensor":
            return state.attributes.get("device_class") in self.device_classes
        return True

    def in_catalog(self, entity_id: str) -> bool:
        """Whether an entity is in the catalog now (chosen by the subscriber, taken by the server)."""
        state = self.hass.states.get(entity_id)
        return state is not None and self.matches(state, self.catalog_domains)

    # -------------------------------------------------------------- life cycle

    async def async_start(self) -> None:
        """Restore the queue, check the token and start listening.

        Raises `ProstoCamAuthError` when the server rejects the token; a server
        that can not be reached does not stop the start (events are queued).
        """
        stored = await self._store.async_load() or {}
        self.stream = str(stored.get("stream") or uuid.uuid4().hex)
        self.seq = int(stored.get("seq") or 0)
        for item in stored.get("pending") or []:
            if isinstance(item, dict) and isinstance(item.get("seq"), int):
                self._restore_age(item)
                self.queue.append(item)
        while len(self.queue) > MAX_QUEUE:
            self.queue.popleft()
            self.stats["dropped"] += 1

        await self.async_heartbeat(raise_auth=True)

        self._unsubs.append(
            self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._async_state_changed)
        )
        for event_type in (
            er.EVENT_ENTITY_REGISTRY_UPDATED,
            dr.EVENT_DEVICE_REGISTRY_UPDATED,
            ar.EVENT_AREA_REGISTRY_UPDATED,
        ):
            self._unsubs.append(
                self.hass.bus.async_listen(event_type, self._async_registry_updated)
            )
        self._reschedule_heartbeat()
        self._started_unsub = async_at_started(self.hass, self._async_hass_started)

    async def _async_hass_started(self, _hass: HomeAssistant) -> None:
        self._started_unsub = None
        self._hass_started = True
        await self.async_send_catalog()
        # The current mode of every alarm panel: remembered by the server, not an event.
        for state in self.hass.states.async_all(ALARM_DOMAIN):
            if self.matches(state) and state.state not in SKIP_STATES:
                self._enqueue(state, None, initial=True)
        # The current state of every enabled entity: the server may hold an old one
        # (a door enabled while closed and never moved, a restart of HA). Those the
        # reply to the catalog has just enabled went out already.
        if self.enabled:
            self._snapshot(
                entity_id for entity_id in self.enabled if entity_id not in self._snapshot_at
            )
        self._schedule_flush()

    async def async_stop(self) -> None:
        """Stop listening and keep the unsent queue for the next start."""
        self._stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for name in ("_started_unsub", "_heartbeat_unsub", "_retry_unsub", "_snapshot_unsub"):
            unsub = getattr(self, name)
            if unsub is not None:
                unsub()
                setattr(self, name, None)
        self._catalog_debouncer.async_shutdown()
        task = self._flush_task
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await self._store.async_save(self._data_to_save())

    # ------------------------------------------------------------------ catalog

    def build_catalog(self) -> list[dict[str, Any]]:
        """Describe every entity that matches the options."""
        ent_reg = er.async_get(self.hass)
        dev_reg = dr.async_get(self.hass)
        area_reg = ar.async_get(self.hass)
        catalog: list[dict[str, Any]] = []
        for state in self.hass.states.async_all(sorted(self.domains)):
            if not self.matches(state, self.catalog_domains):
                continue
            entity = ent_reg.async_get(state.entity_id)
            device = (
                dev_reg.async_get(entity.device_id)
                if entity is not None and entity.device_id
                else None
            )
            area_id = (entity.area_id if entity is not None else None) or (
                device.area_id if device is not None else None
            )
            area = area_reg.async_get_area(area_id) if area_id else None
            catalog.append(
                {
                    "entity_id": state.entity_id,
                    "name": state.name,
                    "device_class": state.attributes.get("device_class"),
                    "area": area.name if area is not None else None,
                    "manufacturer": device.manufacturer if device is not None else None,
                    "model": device.model if device is not None else None,
                    "platform": entity.platform if entity is not None else None,
                }
            )
            if self.battery_levels:
                catalog[-1]["battery"] = self._battery_of(state, entity, ent_reg)
        catalog.sort(key=lambda item: item["entity_id"])
        return catalog[: self.max_catalog]

    def _battery_of(
        self, state: State, entity: er.RegistryEntry | None, ent_reg: er.EntityRegistry
    ) -> int | None:
        """Battery of the device: its battery sensor, else a battery attribute."""
        if entity is not None and entity.device_id:
            for other in er.async_entries_for_device(ent_reg, entity.device_id):
                if other.domain != "sensor" or (
                    other.device_class or other.original_device_class
                ) != "battery":
                    continue
                self._battery_entities.add(other.entity_id)
                battery_state = self.hass.states.get(other.entity_id)
                level = _battery_level(battery_state.state if battery_state else None)
                if level is not None:
                    return level
        for attribute in BATTERY_ATTRIBUTES:
            level = _battery_level(state.attributes.get(attribute))
            if level is not None:
                return level
        return None

    async def async_send_catalog(self) -> None:
        """Send the catalog unless the server already has the same one."""
        if self._stopped or self.auth_failed or self.outdated:
            return
        catalog = self.build_catalog()
        digest = hashlib.sha256(
            json.dumps(catalog, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        if digest == self._catalog_hash:
            return
        try:
            data = await self.client.async_post(PATH_ENTITIES, {"entities": catalog})
        except ProstoCamError as err:
            self._catalog_pending = True
            self._handle_error(err)
            return
        self._catalog_hash = digest
        self._catalog_pending = False
        self.catalog_size = len(catalog)
        self._note_success()
        self._apply_server_data(data)

    @callback
    def _async_registry_updated(self, _event: Event) -> None:
        if self._hass_started:
            self._catalog_debouncer.async_schedule_call()

    # ------------------------------------------------------------------- events

    @callback
    def _async_state_changed(self, event: Event) -> None:
        new_state: State | None = event.data.get("new_state")
        old_state: State | None = event.data.get("old_state")
        if new_state is None:
            return
        if self.battery_levels and self._hass_started and (
            new_state.entity_id in self._battery_entities
            or (
                old_state is not None
                and self.matches(new_state)
                and any(
                    new_state.attributes.get(a) != old_state.attributes.get(a)
                    for a in BATTERY_ATTRIBUTES
                )
            )
        ):
            # The battery is part of the catalog; the hash skips unchanged levels.
            self._catalog_debouncer.async_schedule_call()
        if (
            new_state.entity_id in self._snapshot_owed
            and new_state.state not in SKIP_STATES
            and (old_state is None or old_state.state in SKIP_STATES)
        ):
            # An enabled entity that had no usable state for its snapshot has one now
            # (after a restart of HA many come up `unavailable` first).
            if old_state is None and self._hass_started and self.matches(new_state):
                # It appears only now: the catalog of the start did not hold it.
                self._catalog_debouncer.async_schedule_call()
            self._snapshot((new_state.entity_id,))
            return
        if not self.matches(new_state):
            return
        if old_state is None:
            # A new entity: the catalog changed, the appearance is not an event.
            if self._hass_started:
                self._catalog_debouncer.async_schedule_call()
            return
        if new_state.state == old_state.state:
            return
        if new_state.state in SKIP_STATES or old_state.state in SKIP_STATES:
            return
        if self.event_domains is not None and new_state.domain not in self.event_domains:
            return
        if new_state.domain != ALARM_DOMAIN and (
            self.enabled is None or new_state.entity_id not in self.enabled
        ):
            return
        # A transition tells the server the state as well: no snapshot is owed any more.
        self._snapshot_owed.discard(new_state.entity_id)
        self._enqueue(new_state, old_state)

    @callback
    def _snapshot(self, entity_ids: Iterable[str]) -> None:
        """Queue the current state of enabled entities as it is (1.1.1).

        Same path as a transition, with `from_state` == `to_state`: the server
        never takes `X → X` for an alarm (`on → on` is not a transition into
        `on`), it logs the line and keeps the state; a null `from_state` would make
        it compare with its own, maybe old, state and could wake the cameras.
        `/events` has no snapshot mark, so there is none. Alarm panels have their
        own `initial`; `unavailable`/`unknown` is never sent: such an entity waits
        until it has a state. At most once in SNAPSHOT_INTERVAL per entity, and
        never into a full queue; the rest waits for a timer. The queue goes out in
        batches of the server's `max_events_per_batch`.
        """
        if self._stopped:
            return
        now = self._clock()
        wait: float | None = None
        for entity_id in sorted(set(entity_ids)):
            state = self.hass.states.get(entity_id)
            if (
                self.enabled is None
                or entity_id not in self.enabled
                or entity_id.startswith(f"{ALARM_DOMAIN}.")
                or (state is not None and not self.matches(state, self.event_domains))
            ):
                self._snapshot_owed.discard(entity_id)
                continue
            self._snapshot_owed.add(entity_id)
            if state is None or state.state in SKIP_STATES:
                continue  # sent by `_async_state_changed` once it has a state
            last = self._snapshot_at.get(entity_id)
            if last is not None and now - last < SNAPSHOT_INTERVAL:
                left = SNAPSHOT_INTERVAL - (now - last)
                wait = left if wait is None else min(wait, left)
                continue
            if len(self.queue) >= MAX_QUEUE:
                # A snapshot must not push a real event out of the queue.
                wait = SNAPSHOT_INTERVAL if wait is None else min(wait, SNAPSHOT_INTERVAL)
                continue
            self._snapshot_owed.discard(entity_id)
            self._snapshot_at[entity_id] = now
            self._enqueue(state, state)
        if wait is not None and self._snapshot_unsub is None:
            self._snapshot_unsub = async_call_later(
                self.hass, max(wait, 1.0), self._async_snapshot_retry
            )

    @callback
    def _async_snapshot_retry(self, _now: Any) -> None:
        self._snapshot_unsub = None
        self._snapshot(set(self._snapshot_owed))

    def _enqueue(
        self, new_state: State, old_state: State | None, *, initial: bool = False
    ) -> None:
        self.seq += 1
        item: dict[str, Any] = {
            "seq": self.seq,
            "entity_id": new_state.entity_id,
            "from_state": old_state.state if old_state is not None else None,
            "to_state": new_state.state,
            "friendly_name": new_state.name,
            "changed_at": new_state.last_changed.isoformat(),
            # Private keys (never sent): when the event entered the queue.
            "_mono": self._clock(),
            "_wall": dt_util.utcnow().timestamp(),
        }
        if new_state.domain == ALARM_DOMAIN:
            changed_by = new_state.attributes.get("changed_by")
            if isinstance(changed_by, str) and changed_by.strip():
                item["user"] = changed_by.strip()[:MAX_USER_LENGTH]
            if initial:
                item["initial"] = True
        else:
            item["device_class"] = new_state.attributes.get("device_class")
        if len(self.queue) >= MAX_QUEUE:
            self.queue.popleft()
            self.stats["dropped"] += 1
        self.queue.append(item)
        self._schedule_save()
        self._schedule_flush()

    @callback
    def _schedule_flush(self) -> None:
        if (
            self._stopped
            or self.auth_failed
            or self.outdated
            or self.disabled
            or not self.queue
        ):
            return
        if self._flush_task is not None and not self._flush_task.done():
            return  # the running flush picks up new items
        if self._retry_unsub is not None:
            # A new event does not wait for the backoff.
            self._retry_unsub()
            self._retry_unsub = None
        self._flush_task = self.entry.async_create_task(
            self.hass, self._async_flush(), "prostocam_flush"
        )

    def _restore_age(self, item: dict[str, Any]) -> None:
        """After a restart the monotonic clock starts anew: rebuild it from the wall clock."""
        wall = item.get("_wall")
        waited = dt_util.utcnow().timestamp() - wall if isinstance(wall, (int, float)) else 0
        item["_mono"] = self._clock() - min(max(waited, 0), MAX_QUEUED_S)

    def _queued_s(self, item: dict[str, Any], now: float) -> int:
        """Whole seconds the event waited in the queue (monotonic clock of HA)."""
        start = item.get("_mono")
        if not isinstance(start, (int, float)):
            return 0
        return int(min(max(now - start, 0), MAX_QUEUED_S))

    def _event_body(self, item: dict[str, Any], now: float) -> dict[str, Any]:
        body = {
            key: value
            for key, value in item.items()
            if not key.startswith("_") and key != "initial"
        }
        body["queued_s"] = self._queued_s(item, now)
        return body

    def _next_request(self) -> tuple[str, dict[str, Any], int]:
        """Path, body and the last sequence number of the next request."""
        head = self.queue[0]
        now = self._clock()
        if head["entity_id"].startswith(f"{ALARM_DOMAIN}."):
            body = {"stream": self.stream, "seq": head["seq"], "entity_id": head["entity_id"]}
            body["state"] = head["to_state"]
            for key in ("from_state", "friendly_name", "user", "changed_at", "initial"):
                if head.get(key) is not None:
                    body[key] = head[key]
            body["queued_s"] = self._queued_s(head, now)
            return PATH_ALARM, body, head["seq"]
        limit = 1 if head["seq"] <= self._split_until else self.max_batch
        batch: list[dict[str, Any]] = []
        for item in self.queue:
            if item["entity_id"].startswith(f"{ALARM_DOMAIN}.") or len(batch) >= limit:
                break
            batch.append(self._event_body(item, now))
        return PATH_EVENTS, {"stream": self.stream, "events": batch}, batch[-1]["seq"]

    async def _async_flush(self) -> None:
        while self.queue and not self._stopped:
            path, body, last_seq = self._next_request()
            count = len(body["events"]) if path == PATH_EVENTS else 1
            try:
                data = await self.client.async_post(path, body)
            except ProstoCamRejectedError as err:
                self._note_error(err)
                if err.status == 404 and err.code == ERROR_NOT_FOUND:
                    self._set_disabled()
                    return
                if count > 1:
                    # One bad event refuses the whole batch: find it one by one.
                    self._split_until = last_seq
                    continue
                LOGGER.warning("ProstoCAM refused an event (%s); it is dropped", err)
                self.stats["rejected"] += 1
                self._remove_upto(last_seq)
                self._schedule_save()
                continue
            except ProstoCamError as err:
                if self._handle_error(err):
                    self._schedule_retry(
                        RATE_LIMIT_PAUSE
                        if isinstance(err, ProstoCamRateLimitedError)
                        else None
                    )
                return
            self._remove_upto(last_seq)
            self.stats["sent"] += count
            if self._retry_delay:
                # Back after an outage: tell the server at once that HA is alive.
                self.entry.async_create_task(
                    self.hass, self.async_heartbeat(), "prostocam_heartbeat"
                )
            self._retry_delay = 0.0
            self._note_success()
            self._apply_server_data(data)
            self._schedule_save()

    def _remove_upto(self, seq: int) -> None:
        while self.queue and self.queue[0]["seq"] <= seq:
            self.queue.popleft()

    def _schedule_retry(self, pause: float | None = None) -> None:
        self._retry_delay = min(RETRY_MAX, max(RETRY_MIN, self._retry_delay * 2))
        if pause is not None:
            self._retry_delay = max(self._retry_delay, pause)
        LOGGER.debug("ProstoCAM unreachable, retry in %s s", self._retry_delay)
        self._retry_unsub = async_call_later(
            self.hass, self._retry_delay, self._async_retry
        )

    @callback
    def _async_retry(self, _now: Any) -> None:
        self._retry_unsub = None
        self._schedule_flush()

    # ---------------------------------------------------------------- heartbeat

    def _reschedule_heartbeat(self) -> None:
        if self._heartbeat_unsub is not None:
            self._heartbeat_unsub()
        self._heartbeat_unsub = async_track_time_interval(
            self.hass,
            self._async_heartbeat_tick,
            timedelta(seconds=self.heartbeat_interval),
            cancel_on_shutdown=True,
        )

    async def _async_heartbeat_tick(self, _now: Any) -> None:
        await self.async_heartbeat()

    async def async_heartbeat(self, *, raise_auth: bool = False) -> None:
        """Tell the server Home Assistant is alive and refresh the enabled list.

        Goes on after a new pairing was asked for: the first accepted heartbeat
        withdraws the request (the 401 came from a server in trouble, not from a
        dead token). With `raise_auth` (the start) a 401 is raised only when it
        is to be believed (`integration_revoked`, or repeated for long enough).
        """
        if self._stopped:
            return
        now = self._clock()
        if (
            self.disabled
            and self._last_heartbeat_try is not None
            and now - self._last_heartbeat_try < DISABLED_RECHECK
        ):
            return
        self._last_heartbeat_try = now
        payload = {"client_version": VERSION, "ha_version": HA_VERSION}
        try:
            data = await self.client.async_post(PATH_HEARTBEAT, payload)
        except ProstoCamAuthError as err:
            self._note_error(err)
            if raise_auth:
                if self._count_auth_failure(err):
                    raise
                # A passing refusal at the start: load, retry with the heartbeats.
                self._set_reachable(False)
                return
            self._async_auth_failed(err)
            return
        except ProstoCamError as err:
            self._handle_error(err)
            return
        if self.outdated:
            # The server accepts this version again (an update, or a lower minimum).
            self.outdated = False
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_OUTDATED)
        if self.disabled:
            LOGGER.info("ProstoCAM accepts Home Assistant again")
            self.disabled = False
        self._note_success()
        self._apply_server_data(data)
        if self._catalog_pending and self._hass_started:
            await self.async_send_catalog()
        self._schedule_flush()

    # ------------------------------------------------------------------ helpers

    def _apply_server_data(self, data: dict[str, Any]) -> None:
        results = data.get(KEY_RESULTS)
        if isinstance(results, list):
            outcomes: dict[str, int] = self.stats["outcomes"]
            for result in results:
                if not isinstance(result, dict):
                    continue
                outcome = result.get("outcome") or result.get("status")
                if isinstance(outcome, str):
                    outcomes[outcome] = outcomes.get(outcome, 0) + 1
                if outcome == "late":
                    LOGGER.info(
                        "Event %s reached ProstoCAM later than %s s; it is only logged there",
                        result.get("seq"),
                        self.late_after,
                    )
        config = data.get(KEY_CONFIG)
        if not isinstance(config, dict):
            return
        enabled = _str_list(config.get(KEY_ENABLED))
        added: set[str] = set()
        if enabled is not None:
            added = enabled - (self.enabled or set())
            self.enabled = enabled
            # No longer enabled: nothing is owed (enabled again later — a new snapshot).
            self._snapshot_owed &= enabled
        catalog_domains = _str_list(config.get(KEY_CATALOG_DOMAINS))
        if catalog_domains is not None:
            self.catalog_domains = catalog_domains
        event_domains = _str_list(config.get(KEY_EVENT_DOMAINS))
        if event_domains is not None:
            self.event_domains = event_domains
        max_batch = config.get(KEY_MAX_BATCH)
        if isinstance(max_batch, int) and max_batch >= 1:
            self.max_batch = min(BATCH_SIZE, max_batch)
        max_catalog = config.get(KEY_MAX_CATALOG)
        if isinstance(max_catalog, int) and max_catalog >= 1:
            self.max_catalog = min(MAX_CATALOG, max_catalog)
        battery_levels = config.get(KEY_BATTERY_LEVELS)
        if isinstance(battery_levels, bool) and battery_levels != self.battery_levels:
            self.battery_levels = battery_levels
            if self._hass_started:
                self._catalog_debouncer.async_schedule_call()
        late_after = config.get(KEY_LATE_AFTER)
        if isinstance(late_after, int) and late_after >= 0:
            self.late_after = late_after
        protocol = config.get(KEY_PROTOCOL_VERSION)
        changed = False
        if isinstance(protocol, int) and not isinstance(protocol, bool):
            if protocol > PROTOCOL_VERSION and not self._protocol_warned:
                # A newer server: what this version knows keeps working.
                self._protocol_warned = True
                LOGGER.warning(
                    "ProstoCAM speaks protocol %s, this integration %s; update ProstoCAM in HACS",
                    protocol,
                    PROTOCOL_VERSION,
                )
            changed = protocol != self.server_protocol
            self.server_protocol = protocol
        capabilities = _str_list(config.get(KEY_CAPABILITIES))
        if capabilities is None and isinstance(protocol, int):
            # Protocol 1 has no areas: the token may only send.
            capabilities = set()
        if capabilities is not None and frozenset(capabilities) != self.capabilities:
            self.capabilities = frozenset(capabilities)
            changed = True
        if changed:
            for listener in list(self._config_listeners):
                listener()
        interval = config.get(KEY_HEARTBEAT_INTERVAL)
        if (
            isinstance(interval, int)
            and HEARTBEAT_MIN <= interval <= HEARTBEAT_MAX
            and interval != self.heartbeat_interval
        ):
            self.heartbeat_interval = interval
            if self._heartbeat_unsub is not None:
                self._reschedule_heartbeat()
        if added and self._hass_started:
            # Enabled in the web account just now: the server knows only the state of
            # the last transition, maybe weeks old (a closed door, 08.12). Last, so the
            # domains of this very reply apply.
            self._snapshot(added)

    def _handle_error(self, err: ProstoCamError) -> bool:
        """Record an error; True when the request should be retried later."""
        self._note_error(err)
        if isinstance(err, ProstoCamAuthError):
            # A passing 401 is retried with the backoff like an outage; a believed one stops.
            return not self._async_auth_failed(err)
        if isinstance(err, ProstoCamConnectionError) and not isinstance(
            err, ProstoCamRateLimitedError
        ):
            self._set_reachable(False)
        if isinstance(err, ProstoCamOutdatedError):
            self._async_outdated()
            return False
        if isinstance(err, ProstoCamRejectedError):
            if err.status == 404 and err.code == ERROR_NOT_FOUND:
                self._set_disabled()
            else:
                LOGGER.warning("ProstoCAM refused a request: %s", err)
            return False
        return True

    def apply_reply(self, data: dict[str, Any]) -> None:
        """Take the `config` of a reply read by somebody else (the camera catalog)."""
        self._apply_server_data(data)

    @callback
    def async_add_config_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call `listener` when the protocol or the areas of the token change."""
        self._config_listeners.append(listener)

        @callback
        def _remove() -> None:
            with suppress(ValueError):
                self._config_listeners.remove(listener)

        return _remove

    @callback
    def report_auth_failed(self, err: ProstoCamAuthError | None = None) -> bool:
        """Another reader saw a 401: True when a new pairing is asked for (stop).

        False — a passing refusal (a server in trouble answers 401 too): the
        reader keeps its data and tries again later, nothing is asked of the user.
        """
        return self._async_auth_failed(err)

    def _count_auth_failure(self, err: ProstoCamAuthError | None) -> bool:
        """Count a 401; True when it is to be believed.

        `integration_revoked` is believed at once. Any other 401 only when it
        repeats: AUTH_FAILURES_TO_REAUTH refusals in a row with no accepted
        heartbeat between, the first one at least AUTH_FAILURE_WINDOW ago.
        """
        if err is not None and err.revoked:
            return True
        now = self._clock()
        strikes = self._auth_strikes
        if strikes["first"] is None:
            strikes["first"] = now
        strikes["count"] += 1
        return (
            strikes["count"] >= AUTH_FAILURES_TO_REAUTH
            and now - strikes["first"] >= AUTH_FAILURE_WINDOW
        )

    @callback
    def _async_auth_failed(self, err: ProstoCamAuthError | None = None) -> bool:
        """A 401: ask for a new pairing when it is to be believed; True then."""
        if self.auth_failed:
            return True
        if not self._count_auth_failure(err):
            if self._auth_strikes["count"] == 1:
                LOGGER.warning(
                    "ProstoCAM refused the token (%s); retrying, a new pairing is asked "
                    "for only if this lasts %s s",
                    err.code if err is not None and err.code else "401",
                    AUTH_FAILURE_WINDOW,
                )
            self._set_reachable(False)
            return False
        self.auth_failed = True
        self._set_reachable(False)
        LOGGER.warning("ProstoCAM rejected the token; pair Home Assistant again")
        self.entry.async_start_reauth(self.hass)
        return True

    @callback
    def _async_auth_recovered(self) -> None:
        """The server accepts the token again: withdraw the pairing request."""
        self.auth_failed = False
        LOGGER.info("ProstoCAM accepts the token again; the request to pair is withdrawn")
        for flow in list(self.entry.async_get_active_flows(self.hass, {SOURCE_REAUTH})):
            with suppress(UnknownFlow):
                self.hass.config_entries.flow.async_abort(flow["flow_id"])
        if self.cameras is not None:
            self.cameras.async_resume()

    @callback
    def _set_reachable(self, reachable: bool) -> None:
        """Entities are available only while the server answers."""
        if self.server_unreachable == (not reachable):
            return
        self.server_unreachable = not reachable
        async_dispatcher_send(self.hass, self.signal_availability)

    @property
    def signal_availability(self) -> str:
        """Dispatcher signal: the server stopped or started answering."""
        return f"{DOMAIN}_{self.entry.entry_id}_availability"

    def _set_disabled(self) -> None:
        if not self.disabled:
            LOGGER.warning(
                "Home Assistant connections are switched off on the ProstoCAM server; "
                "checking again every %s s",
                DISABLED_RECHECK,
            )
        self.disabled = True

    @callback
    def _async_outdated(self) -> None:
        if self.outdated:
            return
        self.outdated = True
        LOGGER.warning("ProstoCAM needs a newer version of this integration")
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_OUTDATED,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_OUTDATED,
        )

    def _note_success(self) -> None:
        self.stats["last_success"] = dt_util.utcnow().isoformat()
        self._auth_strikes["count"] = 0
        self._auth_strikes["first"] = None
        self._set_reachable(True)
        if self.auth_failed:
            self._async_auth_recovered()

    def _note_error(self, err: ProstoCamError) -> None:
        self.stats["last_error"] = f"{type(err).__name__}: {err}"
        self.stats["last_error_at"] = dt_util.utcnow().isoformat()

    def _data_to_save(self) -> dict[str, Any]:
        return {"stream": self.stream, "seq": self.seq, "pending": list(self.queue)}

    def _schedule_save(self) -> None:
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)

    def diagnostics(self) -> dict[str, Any]:
        """State of the bridge for diagnostics (no secrets inside)."""
        return {
            "server": self.client.server,
            "stream": self.stream,
            "seq": self.seq,
            "queue": len(self.queue),
            "queue_head": [
                {k: v for k, v in item.items() if not k.startswith("_")}
                for item in list(self.queue)[:5]
            ],
            "enabled_entities": sorted(self.enabled) if self.enabled is not None else None,
            "snapshot_owed": sorted(self._snapshot_owed),
            "catalog_domains": sorted(self.catalog_domains)
            if self.catalog_domains is not None
            else None,
            "event_domains": sorted(self.event_domains)
            if self.event_domains is not None
            else None,
            "catalog_size": self.catalog_size,
            "catalog_pending": self._catalog_pending,
            "heartbeat_interval": self.heartbeat_interval,
            "auth_failed": self.auth_failed,
            "auth_refusals_in_a_row": self._auth_strikes["count"],
            "server_unreachable": self.server_unreachable,
            "outdated": self.outdated,
            "disabled": self.disabled,
            "late_after": self.late_after,
            "battery_levels": self.battery_levels,
            "server_protocol": self.server_protocol,
            "capabilities": sorted(self.capabilities)
            if self.capabilities is not None
            else None,
            "domains": sorted(self.domains),
            "device_classes": sorted(self.device_classes),
            "stats": dict(self.stats),
        }
