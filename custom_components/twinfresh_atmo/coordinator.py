"""DataUpdateCoordinator for TwinFresh Atmo Mini."""
from __future__ import annotations

from datetime import timedelta
import logging
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import slugify

from .atmo_fan import AtmoFan
from .const import (
    CONF_DEVICE_ID,
    CONF_NAME,
    CONF_UPDATE_INTERVAL,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DOMAIN,
    UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

# Maximum age of cached telemetry before marking entities unavailable on failed polls.
MAX_STALE_SECONDS = 90.0


class AtmoCoordinator(DataUpdateCoordinator):
    """Coordinator that periodically fetches data from the ventilation unit."""

    def __init__(self, hass: HomeAssistant, config: ConfigEntry) -> None:
        merged = {**config.data, **config.options}
        self.fan = AtmoFan(
            merged[CONF_HOST],
            merged[CONF_PASSWORD],
            config.data[CONF_DEVICE_ID],
            merged.get(CONF_PORT, DEFAULT_PORT),
        )
        self.device_name: str = config.data.get(CONF_NAME, DEFAULT_NAME)
        self.slug: str = slugify(self.device_name)
        self._consecutive_failures = 0
        self._last_success_monotonic: float | None = None
        interval = int(merged.get(CONF_UPDATE_INTERVAL, UPDATE_INTERVAL))

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval),
            config_entry=config,
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return shared DeviceInfo with firmware and model metadata."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.fan.id)},
            name=self.device_name,
            manufacturer="VENTS",
            model=self.fan.unit_type or "TwinFresh Atmo Mini",
            sw_version=self.fan.firmware,
        )

    async def _async_update_data(self):
        """Fetch supported parameters from the device."""
        ok = await self.hass.async_add_executor_job(self.fan.update)
        now = time.monotonic()
        if not ok:
            self._consecutive_failures += 1
            stale_age = (
                now - self._last_success_monotonic
                if self._last_success_monotonic is not None
                else None
            )
            # Keep cached state briefly when the TwinFresh Wi-Fi MCU pauses its UDP listener,
            # bounded by wall time rather than poll count so long poll intervals don't hide outages.
            if self.fan.data and stale_age is not None and stale_age <= MAX_STALE_SECONDS:
                _LOGGER.debug(
                    "Transient poll miss #%d for TwinFresh at %s:%s "
                    "(last success %.1fs ago <= %.0fs); keeping cached state",
                    self._consecutive_failures,
                    self.fan._host,
                    self.fan._port,
                    stale_age,
                    MAX_STALE_SECONDS,
                )
                return self.fan.data
            raise UpdateFailed(
                f"TwinFresh unit at {self.fan._host}:{self.fan._port} did not respond "
                f"({self._consecutive_failures} consecutive failed polls)"
            )
        self._consecutive_failures = 0
        self._last_success_monotonic = now
        return self.fan.data
