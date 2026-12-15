"""Buttons of MDtronix devices."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .descriptions import LinkButtonDescription
from .entity import LinkDeviceEntity, descriptions_for
from .helpers import is_device_entry


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    if not is_device_entry(entry):
        return
    async_add_entities(
        LinkButton(entry, d) for d in descriptions_for(entry, entry.runtime_data.driver.buttons)
    )


class LinkButton(LinkDeviceEntity, ButtonEntity):
    entity_description: LinkButtonDescription

    async def async_press(self) -> None:
        await self.send(self.entity_description.command)
