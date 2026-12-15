"""Sensors of MDtronix devices."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .descriptions import LinkSensorDescription
from .entity import LinkDeviceEntity, descriptions_for
from .helpers import is_device_entry


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    if not is_device_entry(entry):
        return
    async_add_entities(
        LinkSensor(entry, d) for d in descriptions_for(entry, entry.runtime_data.driver.sensors)
    )


class LinkSensor(LinkDeviceEntity, SensorEntity):
    entity_description: LinkSensorDescription

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.data, self._options)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attributes_fn is None:
            return None
        return self.entity_description.attributes_fn(self.data)
