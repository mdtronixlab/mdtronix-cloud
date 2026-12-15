"""Switches of MDtronix devices."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .descriptions import LinkSwitchDescription
from .entity import LinkDeviceEntity, descriptions_for
from .helpers import is_device_entry


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    if not is_device_entry(entry):
        return
    async_add_entities(
        LinkSwitch(entry, d) for d in descriptions_for(entry, entry.runtime_data.driver.switches)
    )


class LinkSwitch(LinkDeviceEntity, SwitchEntity):
    entity_description: LinkSwitchDescription

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.is_on_fn(self.data)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.send(self.entity_description.on_command)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.send(self.entity_description.off_command)
