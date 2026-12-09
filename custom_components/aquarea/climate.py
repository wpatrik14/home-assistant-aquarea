"""Climate entity to control a zone for a Panasonic Aquarea Device."""

import asyncio
import logging
from typing import Any

from aioaquarea import (
    DeviceAction,
    ExtendedOperationMode,
    OperationStatus,
    SpecialStatus,
    UpdateOperationMode,
)
from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    PRESET_COMFORT,
    PRESET_ECO,
    PRESET_NONE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, PRECISION_WHOLE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .compat import NativeTemperatureCompat
from .const import DOMAIN
from .coordinator import AquareaConfigEntry, AquareaDataUpdateCoordinator
from .entity import AquareaBaseEntity

_LOGGER = logging.getLogger(__name__)

# Commands go to the Panasonic cloud one at a time, so they cannot race.
PARALLEL_UPDATES = 1

SPECIAL_STATUS_LOOKUP: dict[str, SpecialStatus | None] = {
    PRESET_ECO: SpecialStatus.ECO,
    PRESET_COMFORT: SpecialStatus.COMFORT,
    PRESET_NONE: None,
}
SPECIAL_STATUS_REVERSE_LOOKUP = {v: k for k, v in SPECIAL_STATUS_LOOKUP.items()}


ATTR_AUTO_MODE = "auto_mode"

CLIMATE_DELAY_SHORT = 5.0
CLIMATE_DELAY_LONG = 10.0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: AquareaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Aquarea climate entities from config entry."""
    data: dict[str, AquareaDataUpdateCoordinator] = config_entry.runtime_data
    _remove_orphaned_zone_entities(hass, config_entry, data)
    async_add_entities(
        [
            HeatPumpClimate(coordinator, zone_id)
            for coordinator in data.values()
            for zone_id in coordinator.device.zones
        ]
    )


def _remove_orphaned_zone_entities(
    hass: HomeAssistant,
    config_entry: AquareaConfigEntry,
    coordinators: dict[str, AquareaDataUpdateCoordinator],
) -> None:
    """Remove zone climate entities of zones the device no longer reports.

    Before aioaquarea-ng 1.4.0 a single-zone unit got a placeholder zone 2,
    whose climate entity can still sit in the registry. A device without
    zones is skipped: that is a failed read, not a unit with no zones.
    """
    registry = er.async_get(hass)
    for device_id, coordinator in coordinators.items():
        zones = coordinator.device.zones
        if not zones:
            continue
        prefix = f"{device_id}_climate_"
        for entry in er.async_entries_for_config_entry(registry, config_entry.entry_id):
            if entry.domain != "climate" or not entry.unique_id.startswith(prefix):
                continue
            suffix = entry.unique_id.removeprefix(prefix)
            if suffix.isdigit() and int(suffix) not in zones:
                _LOGGER.info(
                    "Removing %s: zone %s no longer exists on device %s",
                    entry.entity_id,
                    suffix,
                    device_id,
                )
                registry.async_remove(entry.entity_id)


def get_hvac_mode_from_ext_op_mode(
    mode: ExtendedOperationMode,
    zone_status: OperationStatus,
    device_status: OperationStatus,
) -> HVACMode:
    """Convert extended operation mode to HVAC mode."""
    if zone_status == OperationStatus.OFF:
        return HVACMode.OFF
    if mode == ExtendedOperationMode.HEAT:
        return HVACMode.HEAT
    if mode == ExtendedOperationMode.COOL:
        return HVACMode.COOL
    if mode in (ExtendedOperationMode.AUTO_COOL, ExtendedOperationMode.AUTO_HEAT):
        return HVACMode.AUTO
    return HVACMode.OFF


def get_auto_mode_from_ext_op_mode(
    mode: ExtendedOperationMode, hvac_mode: HVACMode
) -> str | None:
    """Return the side an AUTO zone is on: "heat", "cool" or None.

    HVAC mode is AUTO for both AUTO_HEAT and AUTO_COOL, and the HVAC action
    only tells them apart while the pump runs, so this is exposed as the
    `auto_mode` state attribute. None whenever the zone isn't in AUTO.
    """
    if hvac_mode != HVACMode.AUTO:
        return None
    if mode == ExtendedOperationMode.AUTO_HEAT:
        return "heat"
    if mode == ExtendedOperationMode.AUTO_COOL:
        return "cool"
    return None


def get_hvac_action_from_ext_action(action: DeviceAction) -> HVACAction:
    """Convert the device action to a zone's HVAC action.

    Heating the water tank is not heating the zone, so it maps to idle.
    """
    if action == DeviceAction.OFF:
        return HVACAction.OFF
    if action == DeviceAction.HEATING:
        return HVACAction.HEATING
    if action == DeviceAction.COOLING:
        return HVACAction.COOLING
    if action == DeviceAction.IDLE:
        return HVACAction.IDLE
    return HVACAction.IDLE


def get_update_operation_mode_from_hvac_mode(mode: HVACMode) -> UpdateOperationMode:
    """Convert HVAC mode to update operation mode."""
    if mode == HVACMode.HEAT:
        return UpdateOperationMode.HEAT
    if mode == HVACMode.COOL:
        return UpdateOperationMode.COOL
    if mode == HVACMode.AUTO:
        return UpdateOperationMode.AUTO
    return UpdateOperationMode.OFF


class HeatPumpClimate(NativeTemperatureCompat, AquareaBaseEntity, ClimateEntity):
    """The ClimateEntity that controls one zone of the Aquarea heat pump. Some settings are shared between zones. The entity, the library and the API will keep a consistent state between zones."""

    zone_id: int

    def __init__(self, coordinator: AquareaDataUpdateCoordinator, zone_id: int) -> None:
        """Initialize the climate entity."""
        super().__init__(coordinator)
        self._zone_id = zone_id
        self._attr_native_temperature_unit = UnitOfTemperature.CELSIUS
        zone = self.coordinator.device.zones.get(zone_id)
        self._attr_name = zone.name
        self._attr_unique_id = f"{super().unique_id}_climate_{zone_id}"
        self._attr_supported_features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )
        if self.coordinator.device.support_special_status:
            self._attr_supported_features |= ClimateEntityFeature.PRESET_MODE
            self._attr_preset_modes = list(SPECIAL_STATUS_LOOKUP.keys())
            self._attr_preset_mode = SPECIAL_STATUS_REVERSE_LOOKUP.get(
                self.coordinator.device.special_status
            )
        self._attr_precision = PRECISION_WHOLE
        self._attr_hvac_modes = [
            HVACMode.HEAT,
            HVACMode.OFF,
            HVACMode.COOL,
            HVACMode.AUTO,
        ]
        self._attr_hvac_mode = HVACMode.OFF
        self._attr_extra_state_attributes = {ATTR_AUTO_MODE: None}

    async def async_added_to_hass(self) -> None:
        """Fill in the state from the data the coordinator already has.

        CoordinatorEntity only subscribes to future updates, so without this
        every zone would report "off" with no temperatures until the next poll.
        """
        await super().async_added_to_hass()
        self._handle_coordinator_update()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        device = self.coordinator.device
        zone = device.zones.get(self._zone_id)
        self._attr_hvac_mode = get_hvac_mode_from_ext_op_mode(
            device.mode, zone.operation_status, device.operation_status
        )
        self._attr_extra_state_attributes = {
            ATTR_AUTO_MODE: get_auto_mode_from_ext_op_mode(
                device.mode, self._attr_hvac_mode
            )
        }
        # The library's current_action resolves AUTO_HEAT / AUTO_COOL to
        # heating / cooling; the HVAC mode can't, as it is AUTO for both.
        self._attr_hvac_action = (
            HVACAction.OFF
            if zone.operation_status == OperationStatus.OFF
            else get_hvac_action_from_ext_action(device.current_action)
        )
        self._attr_icon = (
            "mdi:hvac-off" if device.mode == ExtendedOperationMode.OFF else "mdi:hvac"
        )
        self._attr_native_current_temperature = zone.temperature
        if device.support_special_status:
            self._attr_preset_mode = SPECIAL_STATUS_REVERSE_LOOKUP.get(
                device.special_status
            )
        # If the device doesn't allow to set the temperature directly
        # We set the max and min to the current temperature.
        # This is a workaround to make the UI work.
        if zone.supports_set_temperature and device.mode != ExtendedOperationMode.OFF:
            self._attr_max_temp = (
                zone.cool_max
                if device.mode
                in (ExtendedOperationMode.COOL, ExtendedOperationMode.AUTO_COOL)
                else zone.heat_max
            )
            self._attr_min_temp = (
                zone.cool_min
                if device.mode
                in (ExtendedOperationMode.COOL, ExtendedOperationMode.AUTO_COOL)
                else zone.heat_min
            )
        else:
            self._attr_max_temp = zone.temperature
            self._attr_min_temp = zone.temperature

        self._attr_native_target_temperature = (
            zone.cool_target_temperature
            if device.mode
            in (
                ExtendedOperationMode.COOL,
                ExtendedOperationMode.AUTO_COOL,
            )
            else zone.heat_target_temperature
        )
        self._attr_target_temperature_step = 1
        super()._handle_coordinator_update()

    async def _schedule_refresh(self, delay: float = 5.0) -> None:
        """Schedule a single coordinator refresh after a short delay.

        Many Panasonic Aquarea API changes take a few seconds to propagate.
        Instead of polling repeatedly, request a fresh read once after `delay`
        seconds so the entity state updates shortly after the command.
        """
        await asyncio.sleep(delay)
        await self.coordinator.async_request_refresh(force_fetch=True)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new target hvac mode.

        Instead of polling repeatedly, schedule a single delayed refresh so the
        coordinator fetches the updated state a short time after the change.
        """
        if hvac_mode not in self.hvac_modes:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unsupported_value",
                translation_placeholders={"value": str(hvac_mode)},
            )
        _LOGGER.debug(
            "Setting operation mode of %s to %s",
            self.coordinator.device.device_id,
            hvac_mode,
        )
        # Optimistic update
        old_hvac_mode = self._attr_hvac_mode
        self._attr_hvac_mode = hvac_mode
        self.async_write_ha_state()

        try:
            await self._async_send_command(
                self.coordinator.device.set_mode(
                    get_update_operation_mode_from_hvac_mode(hvac_mode), self._zone_id
                )
            )
        except Exception:
            _LOGGER.error("Failed to set HVAC mode to %s, rolling back", hvac_mode)
            self._attr_hvac_mode = old_hvac_mode
            self.async_write_ha_state()
            raise

        # Schedule a single delayed refresh (non-blocking)
        self._start_delayed_refresh(self._schedule_refresh(CLIMATE_DELAY_LONG))

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature if supported by the zone.

        Schedule a single delayed refresh after the change instead of active polling.
        """
        zone = self.coordinator.device.zones.get(self._zone_id)
        temperature: float | None = kwargs.get(ATTR_TEMPERATURE)
        hvac_mode: HVACMode | None = kwargs.get(ATTR_HVAC_MODE)
        if hvac_mode is not None:
            await self.async_set_hvac_mode(hvac_mode)
        if temperature is not None and zone.supports_set_temperature:
            _LOGGER.debug(
                "Setting temperature of device:zone == %s:%s to %s",
                self.coordinator.device.device_id,
                zone.name,
                str(temperature),
            )
            _LOGGER.debug(
                "Attempting to set temperature for zone %s to %s",
                zone.zone_id,
                temperature,
            )

            # Optimistic update
            old_temp = self._attr_native_target_temperature
            self._attr_native_target_temperature = temperature
            self.async_write_ha_state()

            try:
                await self._async_send_command(
                    self.coordinator.device.set_temperature(
                        int(temperature), zone.zone_id
                    )
                )
            except Exception:
                _LOGGER.error(
                    "Failed to set temperature to %s, rolling back", temperature
                )
                self._attr_native_target_temperature = old_temp
                self.async_write_ha_state()
                raise

            # Schedule a single delayed refresh (non-blocking)
            self._start_delayed_refresh(self._schedule_refresh(CLIMATE_DELAY_SHORT))

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set new target preset mode.

        Schedule a single delayed refresh after applying the preset so the
        coordinator fetches the resulting state once it's available.
        """
        preset_modes = self.preset_modes
        if preset_modes is None or preset_mode not in preset_modes:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unsupported_value",
                translation_placeholders={"value": preset_mode},
            )
        _LOGGER.debug(
            "Setting preset mode of device %s to %s",
            self.coordinator.device.device_id,
            preset_mode,
        )
        # Optimistic update
        old_preset = self._attr_preset_mode
        self._attr_preset_mode = preset_mode
        self.async_write_ha_state()

        try:
            await self._async_send_command(
                self.coordinator.device.set_special_status(
                    SPECIAL_STATUS_LOOKUP[preset_mode]
                )
            )
        except Exception:
            _LOGGER.error("Failed to set preset mode to %s, rolling back", preset_mode)
            self._attr_preset_mode = old_preset
            self.async_write_ha_state()
            raise

        # Schedule a single delayed refresh (non-blocking)
        self._start_delayed_refresh(self._schedule_refresh(CLIMATE_DELAY_LONG))

    async def async_turn_on(self) -> None:
        """Turn the entity on and schedule a delayed refresh."""
        _LOGGER.debug(
            "Turning on device %s",
            self.coordinator.device.device_id,
        )
        # Optimistic update (assuming HEAT as default or last mode)
        old_hvac_mode = self._attr_hvac_mode
        self._attr_hvac_mode = HVACMode.HEAT
        self.async_write_ha_state()

        try:
            await self._async_send_command(self.coordinator.device.turn_on())
        except Exception:
            _LOGGER.error("Failed to turn on device, rolling back")
            self._attr_hvac_mode = old_hvac_mode
            self.async_write_ha_state()
            raise

        # Schedule a single delayed refresh (non-blocking)
        self._start_delayed_refresh(self._schedule_refresh(CLIMATE_DELAY_LONG))

    async def async_turn_off(self) -> None:
        """Turn the entity off and schedule a delayed refresh."""
        _LOGGER.debug(
            "Turning off device %s",
            self.coordinator.device.device_id,
        )
        # Optimistic update
        old_hvac_mode = self._attr_hvac_mode
        self._attr_hvac_mode = HVACMode.OFF
        self.async_write_ha_state()

        try:
            await self._async_send_command(self.coordinator.device.turn_off())
        except Exception:
            _LOGGER.error("Failed to turn off device, rolling back")
            self._attr_hvac_mode = old_hvac_mode
            self.async_write_ha_state()
            raise

        # Schedule a single delayed refresh (non-blocking)
        self._start_delayed_refresh(self._schedule_refresh(CLIMATE_DELAY_LONG))
