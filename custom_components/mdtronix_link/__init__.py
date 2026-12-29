"""MDtronix Link: one integration for everything MDtronix in Home Assistant.

Two kinds of config entry share the domain:

- the MDtronix account (account.py): remote access through the MDtronix relay, Google Home and Alexa;
- one entry per MDtronix device on the home network (device.py), handled by its driver (devices/).

With either of them, it also sends alerts to the Smart Nivas app on phones that ask for them (alerts.py).

It replaces MDtronix Cloud and MDtronix Smart Nivas, and takes over their entries on first start
(migrate.py).
"""

from __future__ import annotations

import json
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .account import async_setup_account, async_unload_account
from .alerts import async_setup_alerts
from .const import CONF_MIGRATED_FROM, DOMAIN
from .device import async_setup_device, async_unload_device
from .helpers import is_device_entry
from .migrate import async_adopt, async_disable_legacy, async_import_legacy

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# Sent to the relay as the tunnel client's version. Read once from manifest.json so it can't drift.
INTEGRATION_VERSION: str = json.loads((Path(__file__).parent / "manifest.json").read_text(encoding="utf-8"))[
    "version"
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Stop MDtronix Cloud and Smart Nivas entries at once, then bring them over in the background."""
    pending = await async_disable_legacy(hass)
    if pending:
        # Not awaited here: a new entry's setup waits for this integration's own setup to finish.
        hass.async_create_task(async_import_legacy(hass, pending), f"{DOMAIN} import legacy entries")
    async_setup_alerts(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if CONF_MIGRATED_FROM in entry.data:
        await async_adopt(hass, entry)
    if is_device_entry(entry):
        return await async_setup_device(hass, entry)
    return await async_setup_account(hass, entry, INTEGRATION_VERSION)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if is_device_entry(entry):
        return await async_unload_device(hass, entry)
    return await async_unload_account(hass, entry)
