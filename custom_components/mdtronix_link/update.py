"""Firmware updates of MDtronix devices, from the MDtronix firmware catalog (devices/firmware.py)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
from typing import Any

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityDescription,
    UpdateEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_SERIAL, DOMAIN
from .devices.firmware import Catalog, FirmwareError, download, fetch_catalog, install, release_notes
from .entity import LinkDeviceEntity
from .helpers import is_device_entry

_LOGGER = logging.getLogger(__name__)

# The catalog changes a few times a month.
SCAN_INTERVAL = timedelta(hours=6)
# How long to wait for the device to come back on the new build after it accepted it.
RESTART_TIMEOUT = 120.0

FIRMWARE = UpdateEntityDescription(key="firmware", device_class=UpdateDeviceClass.FIRMWARE)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    if not is_device_entry(entry) or not entry.runtime_data.driver.firmware_product:
        return
    async_add_entities([LinkFirmwareUpdate(entry)], update_before_add=False)


class LinkFirmwareUpdate(LinkDeviceEntity, UpdateEntity):
    """The device's firmware against the newest signed build in the catalog. Installs over the home Wi-Fi."""

    _attr_should_poll = True
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS | UpdateEntityFeature.RELEASE_NOTES
    )

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, FIRMWARE)
        self._product: str = entry.runtime_data.driver.firmware_product
        self._serial: str = entry.data[CONF_SERIAL]
        self._catalog = Catalog(latest=None)
        self._attr_in_progress = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # The first check right away, rather than after a whole scan interval.
        self.async_schedule_update_ha_state(force_refresh=True)

    async def async_update(self) -> None:
        try:
            self._catalog = await fetch_catalog(async_get_clientsession(self.hass), self._product)
        except FirmwareError as err:
            _LOGGER.debug("Firmware catalog: %s", err)  # keep what we had; try again next time

    @property
    def installed_version(self) -> str | None:
        return self.data.state.get("fw")

    @property
    def latest_version(self) -> str | None:
        # Until the catalog answers, nothing to offer: show the installed one as current.
        return self._catalog.latest or self.installed_version

    @property
    def release_summary(self) -> str | None:
        notes = self._notes()
        return notes[:255] if notes else None

    async def async_release_notes(self) -> str | None:
        return self._notes()

    def _notes(self) -> str | None:
        latest = self._catalog.latest
        return release_notes(self._catalog.notes, self.installed_version, latest) if latest else None

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        target = version or self._catalog.latest
        if not target:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="update_failed", translation_placeholders={"reason": "no build found"}
            )
        session = async_get_clientsession(self.hass)
        self._attr_in_progress = True
        self._attr_update_percentage = None
        self.async_write_ha_state()
        try:
            image = await download(session, self._product, target)
            await install(session, self._link.host, self._serial, image, progress=self._sent)
            # Sent: the device checks the build and restarts on it.
            self._attr_update_percentage = None
            self.async_write_ha_state()
            await self._wait_for(target)
        except FirmwareError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="update_failed", translation_placeholders={"reason": str(err)}
            ) from err
        finally:
            self._attr_in_progress = False
            self._attr_update_percentage = None
            self.async_write_ha_state()

    @callback
    def _sent(self, fraction: float) -> None:
        """The progress bar, as the build goes out to the device."""
        percent = int(fraction * 100)
        if percent != self._attr_update_percentage:
            self._attr_update_percentage = percent
            self.async_write_ha_state()

    async def _wait_for(self, version: str) -> None:
        """Until the device reports the new version after its restart (or a while has passed)."""
        back = asyncio.Event()

        @callback
        def check() -> None:
            if self.data.state.get("fw") == version:
                back.set()

        remove = self._link.add_listener(check)
        try:
            async with asyncio.timeout(RESTART_TIMEOUT):
                await back.wait()
        except TimeoutError:
            _LOGGER.warning("%s accepted firmware %s but hasn't reported it yet", self._serial, version)
        finally:
            remove()
