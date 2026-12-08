"""Relay commands of ProstoCAM run in Home Assistant (1.1.0, contract 2124/2125)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
import json
import logging
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.prostocam import async_migrate_entry
from custom_components.prostocam.api import (
    ProstoCamConnectionError,
    ProstoCamRejectedError,
)
from custom_components.prostocam.commands import ProstoCamCommands
from custom_components.prostocam.const import (
    COMMAND_ID_MEMORY,
    CONF_DOMAINS,
    CONF_INTEGRATION_ID,
    CONF_SERVER,
    CONF_TOKEN,
    DATA_COMMANDS,
    DEFAULT_DOMAINS,
    DEFAULT_SERVER,
    DOMAIN,
    SUPPORTED_DOMAINS,
)
from custom_components.prostocam.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.prostocam.sse import SseParser
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .conftest import BASE, TOKEN, calls_to, server_config

RELAY = "switch.veranda"
RESULT_URL = f"{BASE}/command-result"
RELAY_DOMAINS = [
    "binary_sensor",
    "alarm_control_panel",
    "siren",
    "switch",
    "lock",
    "cover",
    "button",
    "input_boolean",
]


def relay_config() -> dict[str, Any]:
    """`config` of a server that takes relays into the catalog."""
    return {**server_config(), "catalog_domains": RELAY_DOMAINS, "event_domains": RELAY_DOMAINS}


def command(
    command_id: str = "cmd-1",
    entity_id: str = RELAY,
    action: str = "pulse",
    *,
    seconds: Any = 2,
    expires_in: float | None = 5,
    **extra: Any,
) -> dict[str, Any]:
    """A `device.command` as the server sends it."""
    data: dict[str, Any] = {
        "id": command_id,
        "entity_id": entity_id,
        "action": action,
        "seconds": seconds,
        "reason": "recognition:77",
        **extra,
    }
    if expires_in is not None:
        data["expires_at"] = (
            (dt_util.utcnow() + timedelta(seconds=expires_in))
            .isoformat()
            .replace("+00:00", "Z")
        )
    return data


def results(aioclient_mock: AiohttpClientMocker) -> list[dict[str, Any]]:
    """Bodies sent to `/command-result`, in order."""
    return [call[2] for call in calls_to(aioclient_mock, "command-result")]


def _states(hass: HomeAssistant) -> None:
    hass.states.async_set(RELAY, "off", {"friendly_name": "Veranda"})
    hass.states.async_set("lock.gate", "locked")
    hass.states.async_set("cover.garage", "closed")
    hass.states.async_set("button.bell", "unknown")
    hass.states.async_set("input_boolean.flag", "off")
    hass.states.async_set("siren.yard", "off")
    hass.states.async_set("light.kitchen", "off")
    hass.states.async_set("switch.dead", "unavailable")


@pytest.fixture
def relay_entry(hass: HomeAssistant) -> MockConfigEntry:
    """A paired entry that lists every relay domain."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="ProstoCAM",
        unique_id="42",
        data={CONF_SERVER: DEFAULT_SERVER, CONF_TOKEN: TOKEN, CONF_INTEGRATION_ID: "42"},
        options={CONF_DOMAINS: list(SUPPORTED_DOMAINS)},
    )
    entry.add_to_hass(hass)
    return entry


async def _setup(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entry: MockConfigEntry,
    mock_server: Callable[..., None],
    *,
    result: dict[str, Any] | None = None,
) -> ProstoCamCommands:
    mock_server(config=relay_config())
    aioclient_mock.post(RESULT_URL, **(result or {"status": 204}))
    _states(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    commands = entry.runtime_data.commands
    assert commands is not None
    commands._sleep = AsyncMock()
    return commands


async def _run(hass: HomeAssistant, commands: ProstoCamCommands, data: Any) -> None:
    commands.handle_command(data)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _wait_for(condition: Callable[[], bool], rounds: int = 300) -> None:
    for _ in range(rounds):
        if condition():
            return
        await asyncio.sleep(0.01)
    assert condition()


# ------------------------------------------------------------------ catalog


def test_relay_domains_are_offered() -> None:
    """Switches and locks are listed by default, covers, buttons and toggles on a tick."""
    for domain in ("switch", "lock", "cover", "button", "input_boolean"):
        assert domain in SUPPORTED_DOMAINS
    assert {"switch", "lock"} <= set(DEFAULT_DOMAINS)
    assert not {"cover", "button", "input_boolean"} & set(DEFAULT_DOMAINS)


async def test_relays_go_to_the_catalog(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """Relays leave in the catalog as any other entity; a light does not."""
    await _setup(hass, aioclient_mock, relay_entry, mock_server)
    entities = calls_to(aioclient_mock, "entities")[-1][2]["entities"]
    ids = {item["entity_id"] for item in entities}
    assert {RELAY, "lock.gate", "cover.garage", "button.bell", "input_boolean.flag"} <= ids
    assert "light.kitchen" not in ids


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({CONF_DOMAINS: ["binary_sensor"]}, ["binary_sensor", "switch", "lock"]),
        ({CONF_DOMAINS: ["binary_sensor", "lock"]}, ["binary_sensor", "lock", "switch"]),
        ({CONF_DOMAINS: ["switch", "lock"]}, ["switch", "lock"]),
    ],
)
async def test_saved_domains_get_switch_and_lock(
    hass: HomeAssistant, options: dict[str, Any], expected: list[str]
) -> None:
    """Config entry 1.2 → 1.3: switch and lock are added to the saved choice, nothing removed."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="42",
        minor_version=2,
        data={CONF_SERVER: DEFAULT_SERVER, CONF_TOKEN: TOKEN, CONF_INTEGRATION_ID: "42"},
        options={**options, "device_classes": ["door"]},
    )
    entry.add_to_hass(hass)
    assert await async_migrate_entry(hass, entry)
    assert entry.options[CONF_DOMAINS] == expected
    assert entry.options["device_classes"] == ["door"]
    assert entry.minor_version == 3
    assert entry.data[CONF_TOKEN] == TOKEN


async def test_entry_without_saved_domains_keeps_defaults(hass: HomeAssistant) -> None:
    """No saved choice: nothing is written, the new defaults apply by themselves."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="42",
        minor_version=2,
        data={CONF_SERVER: DEFAULT_SERVER, CONF_TOKEN: TOKEN, CONF_INTEGRATION_ID: "42"},
    )
    entry.add_to_hass(hass)
    assert await async_migrate_entry(hass, entry)
    assert CONF_DOMAINS not in entry.options
    assert entry.minor_version == 3


# ---------------------------------------------------------------- execution


async def test_pulse_turns_on_then_off_and_reports_done(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Pulse of a switch: on, wait `seconds`, off; `done` with one info line, no token."""
    caplog.set_level(logging.INFO)
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")

    await _run(hass, commands, command())

    assert [call.data["entity_id"] for call in on] == [RELAY]
    assert [call.data["entity_id"] for call in off] == [RELAY]
    commands._sleep.assert_any_await(2)
    [body] = results(aioclient_mock)
    assert body["id"] == "cmd-1"
    assert body["outcome"] == "done"
    assert body["detail"] == "pulse 2 s"
    assert body["at"].endswith("Z")
    lines = [r for r in caplog.records if r.getMessage().startswith("ProstoCAM command cmd-1")]
    assert len(lines) == 1
    assert lines[0].levelno == logging.INFO
    assert lines[0].getMessage() == "ProstoCAM command cmd-1: switch.veranda pulse -> done"
    assert TOKEN not in caplog.text
    [record] = commands.diagnostics()["recent"]
    assert record["off"] == "done"
    assert record["report"] == "sent"


@pytest.mark.parametrize(
    ("entity_id", "action", "domain", "service"),
    [
        ("switch.veranda", "turn_on", "switch", "turn_on"),
        ("switch.veranda", "turn_off", "switch", "turn_off"),
        ("input_boolean.flag", "turn_on", "input_boolean", "turn_on"),
        ("lock.gate", "unlock", "lock", "unlock"),
        ("lock.gate", "pulse", "lock", "unlock"),
        ("cover.garage", "open", "cover", "open_cover"),
        ("cover.garage", "pulse", "cover", "open_cover"),
        ("button.bell", "press", "button", "press"),
        ("button.bell", "pulse", "button", "press"),
    ],
)
async def test_actions_call_the_service_of_the_domain(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
    entity_id: str,
    action: str,
    domain: str,
    service: str,
) -> None:
    """Every allowed action calls exactly one service of the entity's domain."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    calls = async_mock_service(hass, domain, service)

    await _run(hass, commands, command(entity_id=entity_id, action=action))

    assert [call.data["entity_id"] for call in calls] == [entity_id]
    assert results(aioclient_mock)[0]["outcome"] == "done"


async def test_command_through_the_event_channel(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """`device.command` of `/v2/stream` reaches the relay."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    unlock = async_mock_service(hass, "lock", "unlock")
    hub = relay_entry.runtime_data.cameras
    parser = SseParser()
    raw = f"event: device.command\ndata: {json.dumps(command(entity_id='lock.gate', action='unlock'))}\n\n"
    for line in raw.splitlines(keepends=True):
        if (event := parser.feed(line)) is not None:
            assert hub.handle_event(event) is None
    await hass.async_block_till_done(wait_background_tasks=True)

    assert len(unlock) == 1
    assert results(aioclient_mock)[0]["outcome"] == "done"
    assert commands.diagnostics()["recent"][0]["reason"] == "recognition:77"


async def test_pulse_without_seconds_lasts_one_second(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """A pulse that names no length waits 1 s."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    async_mock_service(hass, "input_boolean", "turn_on")
    off = async_mock_service(hass, "input_boolean", "turn_off")

    await _run(hass, commands, command(entity_id="input_boolean.flag", seconds=None))

    assert len(off) == 1
    commands._sleep.assert_any_await(1)
    assert results(aioclient_mock)[0]["detail"] == "pulse 1 s"


# ---------------------------------------------------------------- refusals


async def test_expired_command_is_not_run(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """Past `expires_at` + 2 s: `expired`, the relay is not touched."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    on = async_mock_service(hass, "switch", "turn_on")

    await _run(hass, commands, command(expires_in=-3))

    assert not on
    assert results(aioclient_mock)[0]["outcome"] == "expired"


async def test_clock_tolerance_of_two_seconds(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """A second past `expires_at` is within the tolerance; a time without a zone is UTC."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    unlock = async_mock_service(hass, "lock", "unlock")

    await _run(hass, commands, command("a", "lock.gate", "unlock", expires_in=-1))
    naive = (dt_util.utcnow() + timedelta(seconds=5)).replace(tzinfo=None).isoformat()
    await _run(
        hass,
        commands,
        command("b", "lock.gate", "unlock", expires_in=None, expires_at=naive),
    )

    assert len(unlock) == 2
    assert [body["outcome"] for body in results(aioclient_mock)] == ["done", "done"]


async def test_same_id_runs_once_even_after_a_reload(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """A repeated id is `duplicate`: a reconnect or a reload never opens twice."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    unlock = async_mock_service(hass, "lock", "unlock")
    data = command("same", "lock.gate", "unlock")

    await _run(hass, commands, data)
    await _run(hass, commands, data)
    assert await hass.config_entries.async_reload(relay_entry.entry_id)
    await hass.async_block_till_done()
    again = relay_entry.runtime_data.commands
    assert again is not commands
    await _run(hass, again, data)

    assert len(unlock) == 1
    assert [body["outcome"] for body in results(aioclient_mock)] == [
        "done",
        "duplicate",
        "duplicate",
    ]


async def test_ids_are_forgotten_after_the_memory(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """Ids live at least 10 minutes; past the memory or the limit they are dropped."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    unlock = async_mock_service(hass, "lock", "unlock")
    now = [1000.0]
    commands._clock = lambda: now[0]

    await _run(hass, commands, command("old", "lock.gate", "unlock"))
    now[0] += 600
    await _run(hass, commands, command("old", "lock.gate", "unlock"))
    assert len(unlock) == 1
    now[0] += COMMAND_ID_MEMORY
    await _run(hass, commands, command("old", "lock.gate", "unlock"))
    assert len(unlock) == 2

    with patch("custom_components.prostocam.commands.COMMAND_ID_MAX", 2):
        for name in ("x", "y", "z"):
            await _run(hass, commands, command(name, "lock.gate", "unlock"))
        assert len(hass.data[DATA_COMMANDS][relay_entry.entry_id]["ids"]) <= 2


@pytest.mark.parametrize(
    ("kwargs", "outcome"),
    [
        ({"entity_id": "light.kitchen", "action": "turn_on"}, "unknown_entity"),
        ({"entity_id": "switch.nowhere"}, "unknown_entity"),
        ({"entity_id": None}, "unknown_entity"),
        ({"entity_id": "siren.yard", "action": "turn_on"}, "refused"),
        ({"action": "explode"}, "refused"),
        ({"action": None}, "refused"),
        ({"entity_id": "lock.gate", "action": "turn_on"}, "refused"),
        ({"entity_id": "lock.gate", "action": "lock"}, "refused"),
        ({"entity_id": "cover.garage", "action": "close"}, "refused"),
        ({"seconds": 0}, "refused"),
        ({"seconds": 31}, "refused"),
        ({"seconds": "2"}, "refused"),
        ({"seconds": True}, "refused"),
        ({"expires_in": None}, "refused"),
        ({"expires_in": None, "expires_at": "soon"}, "refused"),
        ({"entity_id": "switch.dead"}, "failed"),
    ],
)
async def test_refusals(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
    kwargs: dict[str, Any],
    outcome: str,
) -> None:
    """Only a chosen relay with an allowed action runs; nothing else is touched."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    touched: list[ServiceCall] = []

    async def _touch(call: ServiceCall) -> None:
        touched.append(call)

    for domain in ("switch", "lock", "cover", "siren", "light"):
        for service in ("turn_on", "turn_off", "unlock", "lock", "open_cover", "close_cover"):
            hass.services.async_register(domain, service, _touch)

    await _run(hass, commands, command(**kwargs))

    assert not touched
    [body] = results(aioclient_mock)
    assert body["outcome"] == outcome
    assert body["detail"]


async def test_entity_not_chosen_in_options_is_unknown(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """Covers are not chosen by default: a command to a cover is `unknown_entity`."""
    commands = await _setup(hass, aioclient_mock, config_entry, mock_server)
    opened = async_mock_service(hass, "cover", "open_cover")
    unlock = async_mock_service(hass, "lock", "unlock")

    await _run(hass, commands, command("c", "cover.garage", "open"))
    await _run(hass, commands, command("l", "lock.gate", "unlock"))

    assert not opened
    assert len(unlock) == 1
    assert [body["outcome"] for body in results(aioclient_mock)] == ["unknown_entity", "done"]


async def test_own_entities_are_never_run(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """A button of this integration is ProstoCAM itself: `unknown_entity`."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    own = er.async_get(hass).async_get_or_create("button", DOMAIN, "own-test-button")
    hass.states.async_set(own.entity_id, "unknown")
    pressed = async_mock_service(hass, "button", "press")

    await _run(hass, commands, command(entity_id=own.entity_id, action="press"))

    assert not pressed
    assert results(aioclient_mock)[0]["outcome"] == "unknown_entity"


async def test_command_without_id_is_dropped(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No id: nothing runs and nothing can be reported."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    on = async_mock_service(hass, "switch", "turn_on")

    await _run(hass, commands, command(command_id=""))
    await _run(hass, commands, ["not", "an", "object"])

    assert not on
    assert not results(aioclient_mock)
    assert "without an id" in caplog.text


# ------------------------------------------------------------------ failures


async def test_service_error_is_failed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """A device that refuses: `failed` with the kind of the error, never its text."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)

    async def _jammed(call: ServiceCall) -> None:
        raise HomeAssistantError("secret-ish text of the lock")

    hass.services.async_register("lock", "unlock", _jammed)

    await _run(hass, commands, command(entity_id="lock.gate", action="unlock"))

    [body] = results(aioclient_mock)
    assert body["outcome"] == "failed"
    assert body["detail"] == "unlock: HomeAssistantError"


async def test_service_that_hangs_times_out(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """A service call has 5 s; past them the command is `failed`."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)

    async def _hang(call: ServiceCall) -> None:
        await asyncio.sleep(1)

    hass.services.async_register("lock", "unlock", _hang)

    with patch("custom_components.prostocam.commands.COMMAND_SERVICE_TIMEOUT", 0.01):
        await _run(hass, commands, command(entity_id="lock.gate", action="unlock"))

    assert results(aioclient_mock)[0]["detail"] == "unlock: TimeoutError"


async def test_pulse_turns_off_after_a_failed_on(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """The on failed: the off is still sent, the result is `failed`."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    off = async_mock_service(hass, "switch", "turn_off")

    async def _broken(call: ServiceCall) -> None:
        raise HomeAssistantError("relay broken")

    hass.services.async_register("switch", "turn_on", _broken)

    await _run(hass, commands, command())

    assert len(off) == 1
    [body] = results(aioclient_mock)
    assert body["outcome"] == "failed"
    assert body["detail"] == "turn_on: HomeAssistantError"


async def test_pulse_with_a_failed_off(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The on worked (`done`), the off failed: a warning and a mark in diagnostics."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    on = async_mock_service(hass, "switch", "turn_on")

    async def _stuck(call: ServiceCall) -> None:
        raise HomeAssistantError("stuck")

    hass.services.async_register("switch", "turn_off", _stuck)

    await _run(hass, commands, command())

    assert len(on) == 1
    assert results(aioclient_mock)[0]["outcome"] == "done"
    assert "switch.veranda did not turn off (HomeAssistantError)" in caplog.text
    assert commands.diagnostics()["recent"][0]["off"] == "failed: HomeAssistantError"


async def test_unload_during_a_pulse_turns_the_relay_off(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """The entry unloads while the relay is on: the off runs before the end."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    commands._sleep = asyncio.sleep  # a real 30 s pause
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")

    commands.handle_command(command(seconds=30))
    await _wait_for(lambda: len(results(aioclient_mock)) == 1)
    assert len(on) == 1
    assert not off

    assert await hass.config_entries.async_unload(relay_entry.entry_id)
    await hass.async_block_till_done()

    assert len(off) == 1
    # A stopped hub takes no more commands.
    commands.handle_command(command("late"))
    await hass.async_block_till_done()
    assert len(on) == 1


async def test_unload_during_the_on_still_turns_off(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """The entry unloads while the on is still running: the off is sent anyway."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    off = async_mock_service(hass, "switch", "turn_off")
    started = asyncio.Event()

    async def _slow_on(call: ServiceCall) -> None:
        started.set()
        await asyncio.sleep(1)

    hass.services.async_register("switch", "turn_on", _slow_on)

    commands.handle_command(command())
    await asyncio.wait_for(started.wait(), 2)
    assert await hass.config_entries.async_unload(relay_entry.entry_id)
    await hass.async_block_till_done()

    assert len(off) == 1
    assert not results(aioclient_mock)


# -------------------------------------------------------------------- result


async def test_result_is_retried_twice_after_a_network_error(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """The network fails once: the second try delivers; the relay ran once."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    unlock = async_mock_service(hass, "lock", "unlock")
    post = AsyncMock(side_effect=[ProstoCamConnectionError("ClientError"), {}])
    commands.client.async_post = post

    await _run(hass, commands, command(entity_id="lock.gate", action="unlock"))

    assert len(unlock) == 1
    assert post.await_count == 2
    first, second = (call.args for call in post.await_args_list)
    assert first[0] == second[0] == "/command-result"
    assert first[1]["id"] == second[1]["id"] == "cmd-1"
    assert commands.diagnostics()["recent"][0]["report"] == "sent after 2 tries"


async def test_result_gives_up_after_three_tries(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The network stays down: one try and two more, then a warning."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    async_mock_service(hass, "lock", "unlock")
    post = AsyncMock(side_effect=ProstoCamConnectionError("ClientError"))
    commands.client.async_post = post

    await _run(hass, commands, command(entity_id="lock.gate", action="unlock"))

    assert post.await_count == 3
    assert "did not take the result of command cmd-1" in caplog.text
    assert commands.diagnostics()["recent"][0]["report"] == "not sent: ClientError"


async def test_result_refused_by_the_server_is_not_retried(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """A refusal of the server is final: one try."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    async_mock_service(hass, "lock", "unlock")
    post = AsyncMock(side_effect=ProstoCamRejectedError(400, "validation_failed"))
    commands.client.async_post = post

    await _run(hass, commands, command(entity_id="lock.gate", action="unlock"))

    assert post.await_count == 1
    assert commands.diagnostics()["recent"][0]["report"].startswith("refused:")


async def test_result_over_http_with_a_network_error(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """Through the real client: a 502 is a network error, retried twice."""
    commands = await _setup(
        hass, aioclient_mock, relay_entry, mock_server, result={"status": 502}
    )
    async_mock_service(hass, "lock", "unlock")

    await _run(hass, commands, command(entity_id="lock.gate", action="unlock"))

    bodies = results(aioclient_mock)
    assert len(bodies) == 3
    assert {body["outcome"] for body in bodies} == {"done"}
    headers = calls_to(aioclient_mock, "command-result")[0][3]
    assert headers["Authorization"] == f"Bearer {TOKEN}"


# --------------------------------------------------------------- diagnostics


async def test_diagnostics_list_the_last_commands(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    relay_entry: MockConfigEntry,
    mock_server: Callable[..., None],
) -> None:
    """The last 20 commands, without the token."""
    commands = await _setup(hass, aioclient_mock, relay_entry, mock_server)
    async_mock_service(hass, "lock", "unlock")
    for number in range(25):
        await _run(hass, commands, command(f"n{number}", "lock.gate", "unlock"))

    result = await async_get_config_entry_diagnostics(hass, relay_entry)

    assert TOKEN not in json.dumps(result)
    recent = result["commands"]["recent"]
    assert len(recent) == 20
    assert recent[0]["id"] == "n5"
    assert recent[-1] == {
        "id": "n24",
        "entity_id": "lock.gate",
        "action": "unlock",
        "seconds": 2,
        "reason": "recognition:77",
        "received_at": recent[-1]["received_at"],
        "outcome": "done",
        "detail": "unlock",
        "report": "sent",
    }
    assert result["commands"]["remembered_ids"] == 25
    assert result["commands"]["running"] == 0
