"""Settings of MDtronix devices that take a number."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .descriptions import LinkNumberDescription
from .entity import LinkDeviceEntity, descriptions_for
from .helpers import is_device_entry


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    if not is_device_entry(entry):
        return
    async_add_entities(
        LinkNumber(entry, d) for d in descriptions_for(entry, entry.runtime_data.driver.numbers)
    )


class LinkNumber(LinkDeviceEntity, NumberEntity):
    entity_description: LinkNumberDescription

    @property
    def native_value(self) -> float | None:
        return self.entity_description.value_fn(self.data)

    async def async_set_native_value(self, value: float) -> None:
        if self.entity_description.check_fn:
            self.entity_description.check_fn(value, self.data)
        await self.send(self.entity_description.command_fn(value))
