"""A device entry: one MDtronix device on the home network, through its driver (devices/)."""

from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
from homeassistant.const import CONF_HOST

from .const import CONF_DEVICE_TYPE, CONF_KEY, CONF_SERIAL, DOMAIN
from .devices import get_driver
from .devices.link import DeviceLink
from .entity import DeviceConfigEntry, DeviceRuntime

_LOGGER = logging.getLogger(__name__)


def _clock() -> tuple[int, int]:
    """Now, and Home Assistant's UTC offset in minutes, for the device's clock."""
    now = dt_util.now()
    offset = now.utcoffset()
    return int(now.timestamp()), int(offset.total_seconds() // 60) if offset else 0


async def async_setup_device(hass: HomeAssistant, entry: DeviceConfigEntry) -> bool:
    """Open the device's live link. Its entities stay unavailable until it answers."""
    driver = get_driver(entry.data.get(CONF_DEVICE_TYPE))
    if driver is None:
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="unknown_device_type",
            translation_placeholders={"type": str(entry.data.get(CONF_DEVICE_TYPE))},
        )
    link = DeviceLink(
        async_get_clientsession(hass),
        entry.data[CONF_HOST],
        entry.data[CONF_KEY],
        keep=driver.keep_messages,
        volatile=driver.volatile_fields,
        clock=_clock if driver.wants_clock else None,
        on_invalid_key=lambda: entry.async_start_reauth(hass),
    )
    entry.runtime_data = DeviceRuntime(driver=driver, link=link)
    reported: list[str | None] = []

    @callback
    def update_firmware() -> None:
        # The device page shows the firmware the device reports, which changes when it is updated.
        firmware = link.data.state.get("fw")
        hardware = link.data.state.get("hw")
        if not firmware or [firmware, hardware] == reported:
            return
        reported[:] = [firmware, hardware]
        # Same identifiers as the entities' DeviceInfo, so this updates that device.
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.data[CONF_SERIAL])},
            sw_version=firmware,
            hw_version=hardware,
        )

    entry.async_on_unload(link.add_listener(update_firmware))
    await hass.config_entries.async_forward_entry_setups(entry, driver.platforms)
    entry.async_create_background_task(hass, link.run_forever(), f"{DOMAIN} {entry.data[CONF_SERIAL]}")
    entry.async_on_unload(entry.add_update_listener(_options_updated))
    return True


async def async_unload_device(hass: HomeAssistant, entry: DeviceConfigEntry) -> bool:
    """Stop the live link (its background task is cancelled with the entry)."""
    return await hass.config_entries.async_unload_platforms(entry, entry.runtime_data.driver.platforms)


async def _options_updated(hass: HomeAssistant, entry: DeviceConfigEntry) -> None:
    """Options can add or remove entities (a FloX's tank size adds the litre sensors)."""
    await hass.config_entries.async_reload(entry.entry_id)
