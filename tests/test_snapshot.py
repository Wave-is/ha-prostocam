"""Snapshots of enabled entities (1.1.1): the server learns the state it never saw change."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any
from unittest.mock import patch

from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.prostocam.const import CATALOG_COOLDOWN, MAX_QUEUE, SNAPSHOT_INTERVAL
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .conftest import calls_to, sent_alarms, sent_events, server_config

DOOR = "binary_sensor.front_door"
MOTION = "binary_sensor.hall_motion"
PANEL = "alarm_control_panel.home"
POWER = "sensor.power"


def _door(hass: HomeAssistant, state: str) -> None:
    hass.states.async_set(DOOR, state, {"device_class": "door", "friendly_name": "Front door"})


def _motion(hass: HomeAssistant, state: str) -> None:
    hass.states.async_set(MOTION, state, {"device_class": "motion"})


def _sent(aioclient_mock: AiohttpClientMocker) -> list[tuple[str, Any, Any]]:
    return [(e["entity_id"], e["from_state"], e["to_state"]) for e in sent_events(aioclient_mock)]


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


class _FakeClock:
    """Monotonic clock of HA the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_start_sends_every_enabled_state(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    mock_server: Callable[..., None],
    snapshots: None,
) -> None:
    """At start every enabled entity goes out as it is, `from_state` == `to_state`."""
    mock_server(enabled=[DOOR, MOTION, PANEL, POWER])
    _door(hass, "on")
    _motion(hass, "off")
    hass.states.async_set(PANEL, "disarmed")
    hass.states.async_set(POWER, "100")  # not a shared domain: never sent
    await _setup(hass, config_entry)

    events = sent_events(aioclient_mock)
    assert _sent(aioclient_mock) == [(DOOR, "on", "on"), (MOTION, "off", "off")]
    # 1 is the `initial` mode of the panel; the panel gets no snapshot of its own.
    assert [e["seq"] for e in events] == [2, 3]
    assert len(sent_alarms(aioclient_mock)) == 1
    assert sent_alarms(aioclient_mock)[0]["initial"] is True
    door = events[0]
    assert door["device_class"] == "door"
    assert door["friendly_name"] == "Front door"
    assert door["changed_at"] == hass.states.get(DOOR).last_changed.isoformat()
    assert door["queued_s"] == 0
    assert "initial" not in door
    assert not any(key.startswith("_") for key in door)
    assert not config_entry.runtime_data.queue

    # A real transition afterwards goes out as before, with the next number.
    aioclient_mock.clear_requests()
    mock_server(enabled=[DOOR, MOTION, PANEL, POWER])
    _door(hass, "off")
    await hass.async_block_till_done()
    events = sent_events(aioclient_mock)
    assert [(e["seq"], e["from_state"], e["to_state"]) for e in events] == [(4, "on", "off")]


async def test_newly_enabled_entity_is_sent_once(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    mock_server: Callable[..., None],
    snapshots: None,
) -> None:
    """A new id in `enabled_entities` sends one snapshot; the same list again sends nothing."""
    mock_server(enabled=[DOOR])
    _door(hass, "off")
    _motion(hass, "on")
    await _setup(hass, config_entry)
    bridge = config_entry.runtime_data
    assert _sent(aioclient_mock) == [(DOOR, "off", "off")]

    aioclient_mock.clear_requests()
    mock_server(enabled=[DOOR, MOTION])
    await bridge.async_heartbeat()
    await hass.async_block_till_done()
    assert _sent(aioclient_mock) == [(MOTION, "on", "on")]

    aioclient_mock.clear_requests()
    mock_server(enabled=[DOOR, MOTION])
    await bridge.async_heartbeat()
    await hass.async_block_till_done()
    assert sent_events(aioclient_mock) == []
    assert not bridge.queue


async def test_no_state_waits_until_there_is_one(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    mock_server: Callable[..., None],
    snapshots: None,
) -> None:
    """`unavailable`/`unknown` or no state at all is never sent; the state is, once it comes."""
    mock_server(enabled=[DOOR, MOTION])
    _door(hass, "unavailable")
    await _setup(hass, config_entry)
    bridge = config_entry.runtime_data
    assert sent_events(aioclient_mock) == []
    assert bridge.diagnostics()["snapshot_owed"] == [DOOR, MOTION]

    _door(hass, "unknown")
    await hass.async_block_till_done()
    assert sent_events(aioclient_mock) == []

    # The normal path drops `unknown → on`; the owed snapshot sends it as `on → on`.
    _door(hass, "on")
    _motion(hass, "off")  # appears only now (no old state)
    await hass.async_block_till_done()
    assert _sent(aioclient_mock) == [(DOOR, "on", "on"), (MOTION, "off", "off")]
    assert bridge.diagnostics()["snapshot_owed"] == []
    # The entity that appeared only now gets into the catalog as well.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=CATALOG_COOLDOWN + 1))
    await hass.async_block_till_done()
    catalog = calls_to(aioclient_mock, "entities")[-1][2]["entities"]
    assert MOTION in [item["entity_id"] for item in catalog]

    # Nothing is owed any more: the next change is a plain transition.
    _door(hass, "off")
    await hass.async_block_till_done()
    assert _sent(aioclient_mock)[-1] == (DOOR, "on", "off")


async def test_at_most_once_a_minute_per_entity(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    mock_server: Callable[..., None],
    snapshots: None,
) -> None:
    """Enabled, disabled and enabled again within a minute: the second snapshot waits."""
    mock_server(enabled=[])
    _door(hass, "off")
    await _setup(hass, config_entry)
    bridge = config_entry.runtime_data
    clock = _FakeClock()
    bridge._clock = clock

    aioclient_mock.clear_requests()
    mock_server(enabled=[DOOR])
    await bridge.async_heartbeat()
    await hass.async_block_till_done()
    assert _sent(aioclient_mock) == [(DOOR, "off", "off")]

    aioclient_mock.clear_requests()
    mock_server(enabled=[])
    await bridge.async_heartbeat()
    clock.now += 10
    aioclient_mock.clear_requests()
    mock_server(enabled=[DOOR])
    await bridge.async_heartbeat()
    await hass.async_block_till_done()
    assert sent_events(aioclient_mock) == []
    assert bridge.diagnostics()["snapshot_owed"] == [DOOR]

    clock.now += SNAPSHOT_INTERVAL
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SNAPSHOT_INTERVAL + 1))
    await hass.async_block_till_done()
    assert _sent(aioclient_mock) == [(DOOR, "off", "off")]
    assert bridge.diagnostics()["snapshot_owed"] == []


async def test_full_queue_takes_no_snapshot(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    mock_server: Callable[..., None],
    snapshots: None,
) -> None:
    """A snapshot never pushes a real event out of a full queue; it waits for room."""
    mock_server(enabled=[])
    _door(hass, "off")
    await _setup(hass, config_entry)
    bridge = config_entry.runtime_data

    with patch.object(bridge, "_schedule_flush"):
        bridge.queue.extend({"seq": n, "entity_id": DOOR, "_mono": 0.0} for n in range(MAX_QUEUE))
        bridge.apply_reply({"config": server_config([DOOR])})
        assert len(bridge.queue) == MAX_QUEUE
        assert bridge.stats["dropped"] == 0
        assert bridge.diagnostics()["snapshot_owed"] == [DOOR]
        bridge.queue.clear()

    aioclient_mock.clear_requests()
    mock_server(enabled=[DOOR])
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SNAPSHOT_INTERVAL + 1))
    await hass.async_block_till_done()
    assert _sent(aioclient_mock) == [(DOOR, "off", "off")]

    # A stopped bridge queues nothing.
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    bridge._snapshot([DOOR])
    assert not bridge.queue
