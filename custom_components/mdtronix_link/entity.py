"""Shared base for every MDtronix device's entities."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity, EntityDescription

from .const import CONF_SERIAL, DOMAIN, MANUFACTURER
from .devices import DeviceDriver
from .devices.link import DeviceData, DeviceLink, LinkError


@dataclass
class DeviceRuntime:
    """What a loaded device entry holds: its driver and its live link."""

    driver: DeviceDriver
    link: DeviceLink


type DeviceConfigEntry = ConfigEntry[DeviceRuntime]


def device_info(driver: DeviceDriver, serial: str) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, serial)},
        manufacturer=MANUFACTURER,
        model=driver.model,
        name=driver.device_name(serial),
        serial_number=serial,
    )


class LinkDeviceEntity(Entity):
    """Pushed by the device: no polling, unavailable while the link is down."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry: DeviceConfigEntry, description: EntityDescription) -> None:
        self.entity_description = description
        self._link = entry.runtime_data.link
        self._options = entry.options
        serial = entry.data[CONF_SERIAL]
        # Unchanged from MDtronix Smart Nivas, so its entities carry over.
        self._attr_unique_id = f"{serial}_{description.key}"
        self._attr_device_info = device_info(entry.runtime_data.driver, serial)

    @property
    def available(self) -> bool:
        return self._link.connected and bool(self._link.data.state)

    @property
    def data(self) -> DeviceData:
        return self._link.data

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._link.add_listener(self.async_write_ha_state))

    async def send(self, command: str) -> None:
        """Send a command, as a Home Assistant error if the device can't be reached."""
        try:
            await self._link.send(command)
        except LinkError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="not_connected",
                translation_placeholders={"host": self._link.host},
            ) from err


def descriptions_for(entry: DeviceConfigEntry, descriptions: tuple[Any, ...]) -> list[Any]:
    """The driver's descriptions that apply with this entry's options."""
    return [d for d in descriptions if d.exists_fn(entry.options)]
