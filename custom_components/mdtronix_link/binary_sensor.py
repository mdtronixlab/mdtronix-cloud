"""Binary sensors: the account's remote-access connection, and those of MDtronix devices."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, MANUFACTURER
from .descriptions import LinkBinarySensorDescription
from .entity import LinkDeviceEntity, descriptions_for
from .helpers import is_device_entry, state_signal


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    if is_device_entry(entry):
        async_add_entities(
            LinkBinarySensor(entry, d) for d in descriptions_for(entry, entry.runtime_data.driver.binary_sensors)
        )
    else:
        async_add_entities([RemoteAccessConnectedSensor(entry)])


class LinkBinarySensor(LinkDeviceEntity, BinarySensorEntity):
    entity_description: LinkBinarySensorDescription

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value_fn(self.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attributes_fn is None:
            return None
        return self.entity_description.attributes_fn(self.data)


class RemoteAccessConnectedSensor(BinarySensorEntity):
    """On while the tunnel to MDtronix is connected."""

    _attr_has_entity_name = True
    _attr_translation_key = "remote_access"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_remote_access"
        self._attr_is_on = False
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer=MANUFACTURER,
            model="MDtronix account",
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, state_signal(self._entry.entry_id), self._handle_state)
        )

    @callback
    def _handle_state(self, connected: bool) -> None:
        self._attr_is_on = connected
        self.async_write_ha_state()
