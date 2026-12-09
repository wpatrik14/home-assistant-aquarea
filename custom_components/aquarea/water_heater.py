"""Defines the water heater entity to control the Aquarea water tank."""

import asyncio
import logging

from aioaquarea.data import DeviceAction, DeviceDirection, OperationStatus
from homeassistant.components.water_heater import (
    WaterHeaterEntity,
    WaterHeaterEntityFeature,
)
from homeassistant.const import (
    ATTR_TEMPERATURE,
    PRECISION_WHOLE,
    STATE_OFF,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .compat import NativeTemperatureCompat
from .const import HEATING, IDLE
from .coordinator import AquareaConfigEntry, AquareaDataUpdateCoordinator
from .entity import AquareaBaseEntity

_LOGGER = logging.getLogger(__name__)

# Commands go to the Panasonic cloud one at a time, so they cannot race.
PARALLEL_UPDATES = 1

WATER_HEATER_DELAY = 10.0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: AquareaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Aquarea sensors from config entry."""

    data: dict[str, AquareaDataUpdateCoordinator] = config_entry.runtime_data

    async_add_entities(
        [
            WaterHeater(coordinator)
            for coordinator in data.values()
            if coordinator.device.has_tank
        ]
    )


class WaterHeater(NativeTemperatureCompat, AquareaBaseEntity, WaterHeaterEntity):
    """Representation of a Aquarea sensor."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: AquareaDataUpdateCoordinator) -> None:
        """Initialize the water heater."""
        super().__init__(coordinator)

        self._attr_translation_key = "tank"
        self._attr_unique_id = f"{super().unique_id}_tank"
        self._attr_native_temperature_unit = UnitOfTemperature.CELSIUS
        self._attr_supported_features = (
            WaterHeaterEntityFeature.TARGET_TEMPERATURE
            | WaterHeaterEntityFeature.OPERATION_MODE
            | WaterHeaterEntityFeature.ON_OFF
        )
        self._attr_operation_list = [HEATING, STATE_OFF]
        self._attr_precision = PRECISION_WHOLE
        self._attr_target_temperature_step = 1
        self._update_temperature()
        self._update_operation_state()

    @property
    def target_temperature_step(self) -> float | None:
        """Return the supported step of target temperature."""
        return self._attr_target_temperature_step

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""

        self._update_temperature()
        self._update_operation_state()
        super()._handle_coordinator_update()

    def _update_operation_state(self) -> None:
        if self.coordinator.device.tank.operation_status == OperationStatus.OFF:
            self._attr_current_operation = STATE_OFF
            self._attr_icon = (
                "mdi:water-boiler-alert"
                if self.coordinator.device.is_on_error
                else "mdi:water-boiler-off"
            )
            return

        # Device reports tank is on; treat the water heater as a heat pump device.
        self._attr_icon = "mdi:water-boiler"

        # The tank is heating only when the pump is directed at the water.
        # DeviceAction.HEATING means space heating (direction PUMP), not the tank.
        is_directed_at_water = (
            getattr(self.coordinator.device, "current_direction", None)
            == DeviceDirection.WATER
            or getattr(self.coordinator.device, "current_action", None)
            == DeviceAction.HEATING_WATER
        )

        # The cloud keeps reporting direction WATER while the pump is stopped
        # (e.g. the installer's outdoor-temperature heating stop), so the tank
        # only counts as heating when the pump is actually running. If the pump
        # duty is unavailable, fall back to the direction alone.
        pump_duty = getattr(self.coordinator.device, "pump_duty", None)
        is_heating = is_directed_at_water and (pump_duty is None or pump_duty == 1)

        self._attr_current_operation = HEATING if is_heating else IDLE

    def _update_temperature(self) -> None:
        self._attr_min_temp = self.coordinator.device.tank.heat_min
        self._attr_max_temp = self.coordinator.device.tank.heat_max
        self._attr_native_target_temperature = (
            self.coordinator.device.tank.target_temperature
        )
        self._attr_native_current_temperature = self.coordinator.device.tank.temperature

    async def _schedule_refresh(self, delay: float = 10.0) -> None:
        """Schedule a single coordinator refresh after a short delay."""
        await asyncio.sleep(delay)
        await self.coordinator.async_request_refresh(force_fetch=True)

    async def async_turn_on(self, **kwargs) -> None:
        """Turn the water heater on."""
        await self.async_set_operation_mode(HEATING)

    async def async_turn_off(self, **kwargs) -> None:
        """Turn the water heater off."""
        await self.async_set_operation_mode(STATE_OFF)

    async def async_set_temperature(self, **kwargs):
        """Set new target temperature."""
        temperature: float | None = kwargs.get(ATTR_TEMPERATURE)
        if temperature is not None:
            _LOGGER.debug(
                "Setting %s water tank temperature to %s",
                self.coordinator.device.device_id,
                str(temperature),
            )
            old_temperature = self._attr_native_target_temperature
            self._attr_native_target_temperature = temperature
            self.async_write_ha_state()

            try:
                await self._async_send_command(
                    self.coordinator.device.tank.set_target_temperature(
                        int(temperature)
                    )
                )
            except Exception:
                self._attr_native_target_temperature = old_temperature
                self.async_write_ha_state()
                raise

            self._start_delayed_refresh(self._schedule_refresh(WATER_HEATER_DELAY))

    async def async_set_operation_mode(self, operation_mode):
        """Set the operation mode: heating or off."""
        _LOGGER.debug(
            "Turning %s water tank %s",
            self.coordinator.device.device_id,
            operation_mode,
        )
        old_operation = self._attr_current_operation
        try:
            if operation_mode == HEATING:
                self._attr_current_operation = IDLE
                await self._async_send_command(self.coordinator.device.tank.turn_on())
            elif operation_mode == STATE_OFF:
                self._attr_current_operation = STATE_OFF
                await self._async_send_command(self.coordinator.device.tank.turn_off())
        except Exception:
            self._attr_current_operation = old_operation
            self.async_write_ha_state()
            raise

        self.async_write_ha_state()

        self._start_delayed_refresh(self._schedule_refresh(WATER_HEATER_DELAY))
