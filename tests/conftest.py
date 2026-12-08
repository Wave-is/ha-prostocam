"""Fixtures for the ProstoCAM tests."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Iterable
from typing import Any
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.prostocam.bridge import ProstoCamBridge
from custom_components.prostocam.const import (
    API_PREFIX,
    CONF_INTEGRATION_ID,
    CONF_SERVER,
    CONF_TOKEN,
    DEFAULT_SERVER,
    DOMAIN,
)

TOKEN = "test-token-0123456789abcdef"
BASE = f"{DEFAULT_SERVER}{API_PREFIX}"
ENABLED = ("binary_sensor.front_door", "alarm_control_panel.home")


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: Any) -> None:
    """Load integrations from custom_components."""
    return


@pytest.fixture(autouse=True)
def no_deprecated_calls(caplog: pytest.LogCaptureFixture) -> Iterable[None]:
    """Home Assistant only logs deprecated calls of a custom integration: fail on them."""
    yield
    reports = [
        record.getMessage()
        for record in caplog.records
        if "custom integration 'prostocam'" in record.getMessage()
    ]
    assert not reports, reports


@pytest.fixture
def snapshots() -> None:
    """Opt in: the bridge sends snapshots of enabled entities (1.1.1, tests/test_snapshot.py)."""
    return


@pytest.fixture(autouse=True)
def no_snapshots(request: pytest.FixtureRequest) -> Iterable[None]:
    """Tests written before 1.1.1 count transitions only: snapshots are off there.

    A test that asks for the `snapshots` fixture gets the real bridge.
    """
    if "snapshots" in request.fixturenames:
        yield
        return
    with patch.object(ProstoCamBridge, "_snapshot", lambda self, entity_ids: None):
        yield


@pytest.fixture(autouse=True)
async def unload_entries(hass: Any) -> AsyncGenerator[None]:
    """Unload ProstoCAM entries after each test, so no timer lingers."""
    yield
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.fixture
def config_entry(hass: Any) -> MockConfigEntry:
    """A paired ProstoCAM entry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="ProstoCAM",
        unique_id="42",
        data={CONF_SERVER: DEFAULT_SERVER, CONF_TOKEN: TOKEN, CONF_INTEGRATION_ID: "42"},
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def mock_server(aioclient_mock: AiohttpClientMocker) -> Callable[..., None]:
    """Register server replies; `events`/`alarm`/`heartbeat` take mocker kwargs."""

    def _register(
        enabled: Iterable[str] = ENABLED,
        events: dict[str, Any] | None = None,
        alarm: dict[str, Any] | None = None,
        heartbeat: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
    ) -> None:
        reply = {"data": {"accepted": True, "config": config or server_config(enabled)}}
        aioclient_mock.post(f"{BASE}/heartbeat", **(heartbeat or {"json": reply}))
        aioclient_mock.post(f"{BASE}/entities", json=reply)
        aioclient_mock.post(f"{BASE}/events", **(events or {"json": reply}))
        aioclient_mock.post(f"{BASE}/alarm", **(alarm or {"json": reply}))

    return _register


def calls_to(aioclient_mock: AiohttpClientMocker, path: str) -> list[tuple]:
    """Requests made to one endpoint: (method, url, json, headers)."""
    return [call for call in aioclient_mock.mock_calls if str(call[1]).endswith(f"/{path}")]


def sent_events(aioclient_mock: AiohttpClientMocker) -> list[dict]:
    """All events sent to `/events`, in order."""
    return [event for call in calls_to(aioclient_mock, "events") for event in call[2]["events"]]


def sent_alarms(aioclient_mock: AiohttpClientMocker) -> list[dict]:
    """All bodies sent to `/alarm`, in order."""
    return [call[2] for call in calls_to(aioclient_mock, "alarm")]


def server_config(enabled: Iterable[str] = ENABLED) -> dict[str, Any]:
    """The `config` block the server puts into every reply."""
    return {
        "protocol_version": 1,
        "min_client_version": "0.1.0",
        "heartbeat_interval_s": 60,
        "catalog_domains": ["binary_sensor", "alarm_control_panel", "siren"],
        "event_domains": ["binary_sensor", "alarm_control_panel", "siren"],
        "enabled_entities": list(enabled),
        "max_events_per_batch": 100,
        "max_catalog_entities": 2000,
        "late_after_s": 120,
    }
