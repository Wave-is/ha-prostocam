"""Relay commands of ProstoCAM: open a door or a gate through Home Assistant.

Contract 2124/2125. ProstoCAM never connects to Home Assistant: a command comes
down the event channel the integration already keeps (`device.command` of
`/v2/stream`), the result goes up with `POST /v2/smart-home/ha/command-result`.

A command runs only when:

* its `id` was not seen in the last 15 minutes (a reconnect of the channel or a
  reload of the entry never opens the door twice);
* `expires_at` has not passed (clock of Home Assistant, 2 s of tolerance);
* the entity is in the catalog the subscriber chose (options of the integration
  and domains the server takes) and is not an entity of this integration;
* the action is allowed for its domain (`COMMAND_ACTIONS`); anything else is refused.

`pulse` of a switch or an input boolean turns it on, waits `seconds` (1–30) and
turns it off; the off runs after an error of the on and on unload too. The result
`done` goes up right after the on: the server waits 8 s, a pulse may last 30.

One info line of the log per command (id, entity, action, outcome); the last 20
commands are in diagnostics. No token anywhere.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
import time
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .api import ProstoCamClient, ProstoCamConnectionError, ProstoCamError
from .const import (
    COMMAND_ACTIONS,
    COMMAND_DETAIL_MAX,
    COMMAND_EXPIRY_GRACE,
    COMMAND_HISTORY,
    COMMAND_ID_MAX,
    COMMAND_ID_MEMORY,
    COMMAND_RESULT_RETRIES,
    COMMAND_RESULT_RETRY_DELAY,
    COMMAND_SERVICE_TIMEOUT,
    DATA_COMMANDS,
    LOGGER,
    PATH_COMMAND_RESULT,
    PULSE_DEFAULT,
    PULSE_MAX,
    PULSE_MIN,
)

if TYPE_CHECKING:
    from .bridge import ProstoCamBridge

# Domains whose `pulse` is on → wait → off; the others call one service.
PULSE_DOMAINS = frozenset({"switch", "input_boolean"})
MAX_ID_LENGTH = 100
MAX_TEXT_LENGTH = 255


def _text(value: Any, limit: int = MAX_TEXT_LENGTH) -> str | None:
    """A string of the command, cut to a sane length; anything else is None."""
    return value[:limit] if isinstance(value, str) and value else None


def _now_iso() -> str:
    return dt_util.utcnow().replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class _Plan:
    """What an accepted command does."""

    entity_id: str
    domain: str
    # The service of the domain; None = pulse (turn_on, wait, turn_off).
    service: str | None
    seconds: int


class ProstoCamCommands:
    """Takes `device.command` of the event channel, runs it, reports the result."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: ProstoCamClient,
        bridge: ProstoCamBridge,
    ) -> None:
        """Prepare; the remembered ids and the history outlive a reload of the entry."""
        self.hass = hass
        self.entry = entry
        self.client = client
        self.bridge = bridge
        memory = hass.data.setdefault(DATA_COMMANDS, {}).setdefault(
            entry.entry_id,
            {"ids": OrderedDict(), "history": deque(maxlen=COMMAND_HISTORY)},
        )
        self._ids: OrderedDict[str, float] = memory["ids"]
        self._history: deque[dict[str, Any]] = memory["history"]
        self._tasks: set[asyncio.Task[None]] = set()
        self._clock = time.monotonic
        # Replaceable in tests: the pause of a pulse and between two tries of a result.
        self._sleep = asyncio.sleep
        self._stopped = False

    # ------------------------------------------------------------- intake

    @callback
    def handle_command(self, data: Any) -> None:
        """One `device.command` of the event channel; never blocks the channel."""
        if self._stopped:
            return
        if not isinstance(data, dict):
            data = {}
        command_id = _text(data.get("id"), MAX_ID_LENGTH)
        if command_id is None:
            LOGGER.warning("ProstoCAM sent a command without an id; it is not run")
            return
        record: dict[str, Any] = {
            "id": command_id,
            "entity_id": _text(data.get("entity_id")),
            "action": _text(data.get("action"), 32),
            "seconds": data.get("seconds")
            if isinstance(data.get("seconds"), int | float)
            and not isinstance(data.get("seconds"), bool)
            else None,
            "reason": _text(data.get("reason"), COMMAND_DETAIL_MAX),
            "received_at": _now_iso(),
            "outcome": None,
            "detail": None,
        }
        self._history.append(record)
        now = self._clock()
        self._forget(now)
        if command_id in self._ids:
            decision: tuple[str, str] | _Plan = ("duplicate", "already received")
        else:
            # Remembered at once: a second copy that arrives while this one runs is a duplicate.
            self._ids[command_id] = now
            decision = self._check(data)
        self._spawn(self._async_handle(record, decision))

    def _forget(self, now: float) -> None:
        """Drop ids older than the memory, and the oldest ones past the limit."""
        while self._ids:
            oldest_id, seen = next(iter(self._ids.items()))
            if now - seen < COMMAND_ID_MEMORY and len(self._ids) < COMMAND_ID_MAX:
                break
            del self._ids[oldest_id]

    def _check(self, data: dict[str, Any]) -> tuple[str, str] | _Plan:
        """The refusal (outcome, detail), or what to do."""
        raw_expires = data.get("expires_at")
        expires_at = (
            dt_util.parse_datetime(raw_expires) if isinstance(raw_expires, str) else None
        )
        if expires_at is None:
            return ("refused", "no expires_at")
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=dt_util.UTC)
        if dt_util.utcnow() > expires_at + timedelta(seconds=COMMAND_EXPIRY_GRACE):
            return ("expired", "expires_at passed")
        raw_entity = data.get("entity_id")
        if not isinstance(raw_entity, str) or not self.bridge.in_catalog(raw_entity):
            return ("unknown_entity", "not in the catalog")
        state = self.hass.states.get(raw_entity)
        if state is None:  # pragma: no cover — in_catalog has just read it
            return ("unknown_entity", "not in the catalog")
        entity_id = state.entity_id
        domain = state.domain
        actions = COMMAND_ACTIONS.get(domain)
        if actions is None:
            return ("refused", f"{domain} is not a relay")
        action = data.get("action")
        if not isinstance(action, str) or action not in actions:
            return ("refused", "action not allowed")
        seconds = PULSE_DEFAULT
        service = actions[action]
        if service is None:
            raw = data.get("seconds")
            if raw is None:
                raw = PULSE_DEFAULT
            if (
                isinstance(raw, bool)
                or not isinstance(raw, int | float)
                or not PULSE_MIN <= raw <= PULSE_MAX
            ):
                return ("refused", f"seconds must be {PULSE_MIN}-{PULSE_MAX}")
            seconds = int(raw)
        if state.state == STATE_UNAVAILABLE:
            return ("failed", "entity unavailable")
        return _Plan(entity_id, domain, service, seconds)

    # ---------------------------------------------------------- execution

    def _spawn(self, coro: Any) -> None:
        task = self.entry.async_create_background_task(
            self.hass, coro, "prostocam_command"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _async_handle(
        self, record: dict[str, Any], decision: tuple[str, str] | _Plan
    ) -> None:
        if isinstance(decision, _Plan):
            outcome, detail = await self._async_run(record, decision)
        else:
            outcome, detail = decision
        record["outcome"] = outcome
        record["detail"] = detail[:COMMAND_DETAIL_MAX]
        LOGGER.info(
            "ProstoCAM command %s: %s %s -> %s",
            record["id"],
            record["entity_id"],
            record["action"],
            outcome,
        )
        await self._async_report(record)

    async def _async_run(self, record: dict[str, Any], plan: _Plan) -> tuple[str, str]:
        if plan.service is not None:
            try:
                await self._async_call(plan.domain, plan.service, plan.entity_id)
            except Exception as err:  # noqa: BLE001 — any refusal of the device is "failed"
                return ("failed", f"{plan.service}: {type(err).__name__}")
            return ("done", plan.service)
        # Pulse: on now, off after `seconds`; the off runs after an error and on unload too.
        try:
            await self._async_call(plan.domain, "turn_on", plan.entity_id)
        except asyncio.CancelledError:
            await self._async_off(record, plan)
            raise
        except Exception as err:  # noqa: BLE001
            await self._async_off(record, plan)
            return ("failed", f"turn_on: {type(err).__name__}")
        self._spawn(self._async_pulse_off(record, plan))
        return ("done", f"pulse {plan.seconds} s")

    async def _async_pulse_off(self, record: dict[str, Any], plan: _Plan) -> None:
        try:
            await self._sleep(plan.seconds)
        finally:
            await self._async_off(record, plan)

    async def _async_off(self, record: dict[str, Any], plan: _Plan) -> None:
        try:
            await self._async_call(plan.domain, "turn_off", plan.entity_id)
        except Exception as err:  # noqa: BLE001
            record["off"] = f"failed: {type(err).__name__}"
            LOGGER.warning(
                "ProstoCAM command %s: %s did not turn off (%s)",
                record["id"],
                plan.entity_id,
                type(err).__name__,
            )
            return
        record["off"] = "done"

    async def _async_call(self, domain: str, service: str, entity_id: str) -> None:
        async with asyncio.timeout(COMMAND_SERVICE_TIMEOUT):
            await self.hass.services.async_call(
                domain,
                service,
                {ATTR_ENTITY_ID: entity_id},
                blocking=True,
                context=Context(),
            )

    # ------------------------------------------------------------- result

    async def _async_report(self, record: dict[str, Any]) -> None:
        """Send the result; a network error is retried twice, nothing else."""
        payload = {
            "id": record["id"],
            "outcome": record["outcome"],
            "detail": record["detail"],
            "at": _now_iso(),
        }
        last_error: ProstoCamError | None = None
        for attempt in range(COMMAND_RESULT_RETRIES + 1):
            if attempt:
                await self._sleep(COMMAND_RESULT_RETRY_DELAY)
            try:
                await self.client.async_post(PATH_COMMAND_RESULT, payload)
            except ProstoCamConnectionError as err:
                last_error = err
                continue
            except ProstoCamError as err:
                record["report"] = f"refused: {err}"
                LOGGER.warning(
                    "ProstoCAM refused the result of command %s (%s)", record["id"], err
                )
                return
            record["report"] = "sent" if not attempt else f"sent after {attempt + 1} tries"
            return
        record["report"] = f"not sent: {last_error}"
        LOGGER.warning(
            "ProstoCAM did not take the result of command %s (%s)", record["id"], last_error
        )

    # --------------------------------------------------------- life cycle

    async def async_stop(self) -> None:
        """Stop with the entry: a pulse still on is turned off before the end."""
        self._stopped = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task

    def diagnostics(self) -> dict[str, Any]:
        """The last commands (no token, no address) and the size of the id memory."""
        return {
            "remembered_ids": len(self._ids),
            "running": len(self._tasks),
            "recent": [dict(record) for record in self._history],
        }
