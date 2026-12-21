"""Actions, polls and startup with the real aioaquarea library.

The other tests mock ``aioaquarea.Device``; these check what is really sent to
the cloud (see fake_cloud.py).
"""

from __future__ import annotations

from collections.abc import Generator
from datetime import timedelta
from unittest.mock import patch

import aiohttp
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from .fake_cloud import FakeCloud

TANK = "water_heater.heat_pump_tank"
ENERGY = "sensor.heat_pump_accumulated_consumption"


@pytest.fixture
def cloud() -> Generator[FakeCloud]:
    """Put a fake cloud behind the real client."""
    cloud = FakeCloud(zones=("Down", "Up"))

    async def _do_login(client: object) -> None:
        await cloud.login(client)

    with (
        patch(
            "custom_components.aquarea.async_create_clientsession",
            return_value=cloud,
        ),
        patch("aioaquarea.core.AquareaClient._do_login", _do_login),
        patch("aioaquarea.decorators.FRESH_TOKEN_RETRY_DELAYS", (0, 0, 0, 0)),
    ):
        yield cloud


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    # A setup retry runs as a background task.
    await hass.async_block_till_done(wait_background_tasks=True)


async def _call(
    hass: HomeAssistant, domain: str, service: str, entity_id: str, **data: object
) -> None:
    await hass.services.async_call(
        domain, service, {"entity_id": entity_id, **data}, blocking=True
    )


def _zones(command: dict) -> list[int]:
    return [zone["operationStatus"] for zone in command["zoneStatus"]]


async def test_tank_off_survives_a_following_zone_command(
    hass: HomeAssistant, cloud: FakeCloud, mock_config_entry: MockConfigEntry
) -> None:
    """A zone command right after switching the tank off keeps the tank off."""
    await _setup(hass, mock_config_entry)

    await _call(hass, "water_heater", "turn_off", TANK)
    await _call(
        hass, "climate", "set_hvac_mode", "climate.heat_pump_down", hvac_mode="off"
    )

    assert cloud.commands[-1]["tankStatus"] == {"operationStatus": 0}
    assert _zones(cloud.commands[-1]) == [0, 1]


async def test_temperature_with_cool_mode_writes_the_cooling_setpoint(
    hass: HomeAssistant, cloud: FakeCloud, mock_config_entry: MockConfigEntry
) -> None:
    """set_temperature with hvac_mode cool sends COOL and coolSet."""
    await _setup(hass, mock_config_entry)

    await _call(
        hass,
        "climate",
        "set_temperature",
        "climate.heat_pump_down",
        hvac_mode="cool",
        temperature=18,
    )

    mode, temperature = cloud.commands
    assert mode["operationMode"] == 3
    assert temperature == {"zoneStatus": [{"zoneId": 1, "coolSet": 18}]}


@pytest.mark.parametrize(
    ("domain", "entity_id", "on", "off", "key"),
    [
        (
            "switch",
            "switch.heat_pump_force_heater",
            ("turn_on", {}),
            ("turn_off", {}),
            "forceHeater",
        ),
        (
            "switch",
            "switch.heat_pump_holiday_timer",
            ("turn_on", {}),
            ("turn_off", {}),
            "holidayTimer",
        ),
        (
            "select",
            "select.heat_pump_quiet_mode",
            ("select_option", {"option": "level1"}),
            ("select_option", {"option": "off"}),
            "quietMode",
        ),
        (
            "select",
            "select.heat_pump_powerful",
            ("select_option", {"option": "on-30m"}),
            ("select_option", {"option": "off"}),
            "powerfulRequest",
        ),
        (
            "water_heater",
            TANK,
            ("turn_off", {}),
            ("turn_on", {}),
            "tankStatus",
        ),
    ],
)
async def test_quick_change_back_is_sent(
    hass: HomeAssistant,
    cloud: FakeCloud,
    mock_config_entry: MockConfigEntry,
    domain: str,
    entity_id: str,
    on: tuple[str, dict],
    off: tuple[str, dict],
    key: str,
) -> None:
    """A change and its reversal before the next poll are both sent."""
    await _setup(hass, mock_config_entry)

    await _call(hass, domain, on[0], entity_id, **on[1])
    await _call(hass, domain, off[0], entity_id, **off[1])

    assert len([c for c in cloud.commands if key in c]) == 2


async def test_lagging_cloud_does_not_revert_the_entity(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeCloud,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The refresh after a command still reads the old state from the cloud."""
    await _setup(hass, mock_config_entry)

    await _call(
        hass, "climate", "set_hvac_mode", "climate.heat_pump_down", hvac_mode="cool"
    )
    reads = cloud.requests["status"]
    await _advance(hass, freezer, timedelta(seconds=15))

    assert cloud.requests["status"] > reads
    assert hass.states.get("climate.heat_pump_down").state == "cool"


async def test_zone_turn_off_and_on_affect_only_that_zone(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeCloud,
    mock_config_entry: MockConfigEntry,
) -> None:
    """climate.turn_off/turn_on of one zone leave the other zone and the mode."""
    cloud.status["operationMode"] = 2  # cooling
    await _setup(hass, mock_config_entry)

    await _call(hass, "climate", "turn_off", "climate.heat_pump_up")
    assert _zones(cloud.commands[-1]) == [1, 0]
    assert cloud.commands[-1]["operationStatus"] == 1
    assert hass.states.get("climate.heat_pump_down").state == "cool"

    await _call(hass, "climate", "turn_on", "climate.heat_pump_up")
    assert _zones(cloud.commands[-1]) == [1, 1]
    assert cloud.commands[-1]["operationMode"] == 3  # still cooling
    assert hass.states.get("climate.heat_pump_up").state == "cool"

    sent = len(cloud.commands)
    await _call(hass, "climate", "turn_on", "climate.heat_pump_up")
    assert len(cloud.commands) == sent  # already on: nothing to send


async def test_fresh_token_rejection_at_setup_and_in_a_poll(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeCloud,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A briefly rejected new token neither fails the setup nor logs in again."""
    cloud.expired["devices"] = 2
    cloud.expired["status"] = 2
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert cloud.logins == 1

    cloud.expired["status"] = 2
    await _advance(hass, freezer, timedelta(seconds=61))

    assert hass.states.get("climate.heat_pump_down").state == "heat"
    assert cloud.logins <= 2  # at most the one login for the no longer new token


async def test_rejected_device_list_is_read_again(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeCloud,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A failed first read of the device list does not leave the entry empty."""
    cloud.expired["devices"] = 5
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY

    await _advance(hass, freezer, timedelta(minutes=2))

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get("climate.heat_pump_down") is not None


async def test_empty_device_list_retries_the_setup(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeCloud,
    mock_config_entry: MockConfigEntry,
) -> None:
    """No devices is not a successful setup."""
    devices, cloud.devices = cloud.devices, []
    await _setup(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY
    assert mock_config_entry.error_reason_translation_key == "no_devices"

    cloud.devices = devices
    await _advance(hass, freezer, timedelta(minutes=2))

    assert mock_config_entry.state is ConfigEntryState.LOADED


async def test_one_status_request_per_poll(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeCloud,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Every poll reads the status once; consumption keeps its own interval."""
    freezer.move_to("2026-10-14 12:00:00+00:00")
    await _setup(hass, mock_config_entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    cloud.requests.clear()

    for _ in range(5):
        await _advance(hass, freezer, timedelta(seconds=61))

    assert cloud.requests["status"] == 5
    assert cloud.requests["month"] == 0
    assert cloud.requests["devices"] == 0


async def test_failed_month_fetch_keeps_the_values(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeCloud,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A failed monthly fetch keeps the cache and retries at the interval."""
    freezer.move_to("2026-10-14 12:00:00+00:00")
    await _setup(hass, mock_config_entry)
    assert hass.states.get(ENERGY).state == "5.0"

    cloud.month_fails = True
    await _advance(hass, freezer, timedelta(minutes=16))
    assert hass.states.get(ENERGY).state == "5.0"

    cloud.requests.clear()
    await _advance(hass, freezer, timedelta(seconds=61))
    assert cloud.requests["month"] == 0  # not on every poll

    cloud.month_fails, cloud.energy = False, 6.0
    await _advance(hass, freezer, timedelta(minutes=15))
    assert hass.states.get(ENERGY).state == "6.0"


@pytest.mark.parametrize("first_fetch_fails", [False, True])
async def test_first_install_never_publishes_zero(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeCloud,
    mock_config_entry: MockConfigEntry,
    first_fetch_fails: bool,
) -> None:
    """The first number of an accumulated sensor is the month to date."""
    freezer.move_to("2026-10-14 12:00:00+00:00")
    cloud.month_fails = first_fetch_fails
    states: list[str] = []

    @callback
    def _record(event: Event) -> None:
        states.append(event.data["new_state"].state)

    async_track_state_change_event(hass, ENERGY, _record)
    await _setup(hass, mock_config_entry)
    cloud.month_fails = False
    await _advance(hass, freezer, timedelta(minutes=16))

    expected = ["unknown", "5.0"] if first_fetch_fails else ["5.0"]
    assert list(dict.fromkeys(states)) == expected


@pytest.mark.parametrize("error", [TimeoutError(), aiohttp.ServerDisconnectedError()])
@pytest.mark.parametrize(
    ("domain", "entity_id", "attempt", "back"),
    [
        (
            "select",
            "select.heat_pump_quiet_mode",
            ("select_option", {"option": "level1"}),
            ("select_option", {"option": "off"}),
        ),
        (
            "select",
            "select.heat_pump_powerful",
            ("select_option", {"option": "on-30m"}),
            ("select_option", {"option": "off"}),
        ),
        (
            "switch",
            "switch.heat_pump_force_heater",
            ("turn_on", {}),
            ("turn_off", {}),
        ),
        ("water_heater", TANK, ("turn_off", {}), ("turn_on", {})),
        ("climate", "climate.heat_pump_down", ("turn_off", {}), ("turn_on", {})),
    ],
)
async def test_switching_back_after_an_unanswered_command_is_sent(
    hass: HomeAssistant,
    cloud: FakeCloud,
    mock_config_entry: MockConfigEntry,
    domain: str,
    entity_id: str,
    attempt: tuple[str, dict],
    back: tuple[str, dict],
    error: Exception,
) -> None:
    """The unit may have got the command, so the way back is not "no change"."""
    await _setup(hass, mock_config_entry)
    cloud.command_errors = [error]

    with pytest.raises(HomeAssistantError):
        await _call(hass, domain, attempt[0], entity_id, **attempt[1])
    await _call(hass, domain, back[0], entity_id, **back[1])

    assert len(cloud.commands) == 1
