"""Compatibility with Home Assistant releases older than the minimum for new APIs.

Delete this module once hacs.json requires Home Assistant 2026.11 or newer.
"""

from homeassistant.components.climate import ClimateEntity

# Home Assistant 2026.11 renamed the climate and water heater temperature members
# to native_*; the old names stop working in 2027.11.
HAS_NATIVE_TEMPERATURE = hasattr(ClimateEntity, "native_current_temperature")


class NativeTemperatureCompat:
    """Let entities use the native_* attributes on older Home Assistant too.

    Must come before the platform entity class in the bases. It adds nothing on
    releases with the native API, where defining the old names logs a warning.
    """

    if not HAS_NATIVE_TEMPERATURE:
        _attr_native_current_temperature: float | None = None
        _attr_native_target_temperature: float | None = None
        _attr_native_temperature_unit: str

        @property
        def temperature_unit(self) -> str:
            """Return the unit of measurement."""
            return self._attr_native_temperature_unit

        @property
        def current_temperature(self) -> float | None:
            """Return the current temperature."""
            return self._attr_native_current_temperature

        @property
        def target_temperature(self) -> float | None:
            """Return the target temperature."""
            return self._attr_native_target_temperature
