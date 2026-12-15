"""Taking over from MDtronix Cloud (mdtronix_cloud) and MDtronix Smart Nivas (mdtronix_nivas).

Home Assistant can't move a config entry to another domain, so on start MDtronix Link:

1. disables each legacy entry at once, so the old integration (if its folder is still installed) can't
   run a second tunnel with the same token next to ours;
2. starts an import flow with the entry's data, options, title and unique id, which makes an
   mdtronix_link entry marked with where it came from;
3. when that entry is set up, before its entities are, moves the legacy entry's devices and entities
   over (same entity ids, names, areas and settings; the account's ids built from the entry id are
   rewritten to the new one), then removes the legacy entry and its repair issues.

The tunnel token is reused, so the public address stays the same and nobody signs in again. Google
Home and Alexa keep working: the agent user id is the subdomain, which doesn't change.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry, ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir

from .const import (
    CONF_DEVICE_TYPE,
    CONF_ENTRY_TYPE,
    CONF_MIGRATED_DOMAIN,
    CONF_MIGRATED_FROM,
    DOMAIN,
    ENTRY_TYPE_ACCOUNT,
    ENTRY_TYPE_DEVICE,
    LEGACY_CLOUD_DOMAIN,
    LEGACY_NIVAS_DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

# Repair issues MDtronix Cloud may have left behind.
_LEGACY_ISSUES = ("loopback_trusted_network", "trusted_proxies_missing", "remote_access_inactive")

IMPORT_DATA = "data"
IMPORT_OPTIONS = "options"
IMPORT_TITLE = "title"
IMPORT_UNIQUE_ID = "unique_id"


def _legacy_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    return [
        *hass.config_entries.async_entries(LEGACY_CLOUD_DOMAIN),
        *hass.config_entries.async_entries(LEGACY_NIVAS_DOMAIN),
    ]


def _adopting(hass: HomeAssistant) -> set[str]:
    """Legacy entries that already have an mdtronix_link entry waiting to adopt them."""
    return {
        entry.data[CONF_MIGRATED_FROM]
        for entry in hass.config_entries.async_entries(DOMAIN)
        if CONF_MIGRATED_FROM in entry.data
    }


async def async_disable_legacy(hass: HomeAssistant) -> list[ConfigEntry]:
    """Step 1: stop the legacy entries. Returns the ones still to import."""
    legacy = _legacy_entries(hass)
    for old in legacy:
        if old.disabled_by is None:
            _LOGGER.info("Taking over %s entry %s (%s)", old.domain, old.entry_id, old.title)
            await hass.config_entries.async_set_disabled_by(old.entry_id, ConfigEntryDisabler.USER)
    waiting = _adopting(hass)
    return [old for old in legacy if old.entry_id not in waiting]


def import_payload(old: ConfigEntry) -> dict[str, Any]:
    """The import flow's input for one legacy entry."""
    data = dict(old.data)
    if old.domain == LEGACY_NIVAS_DOMAIN:
        data[CONF_ENTRY_TYPE] = ENTRY_TYPE_DEVICE
        data[CONF_DEVICE_TYPE] = "wtlc"  # Smart Nivas only ever supported the FloX
    else:
        data[CONF_ENTRY_TYPE] = ENTRY_TYPE_ACCOUNT
    data[CONF_MIGRATED_FROM] = old.entry_id
    data[CONF_MIGRATED_DOMAIN] = old.domain
    return {
        IMPORT_DATA: data,
        IMPORT_OPTIONS: dict(old.options),
        IMPORT_TITLE: old.title,
        IMPORT_UNIQUE_ID: old.unique_id,
    }


async def async_import_legacy(hass: HomeAssistant, pending: list[ConfigEntry]) -> None:
    """Step 2: one import flow per legacy entry. A legacy entry whose import is refused (an mdtronix_link
    entry for the same account or device already exists) is simply removed."""
    for old in pending:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_IMPORT}, data=import_payload(old)
        )
        if result.get("type") == "abort":
            _LOGGER.info("%s entry %s is already in MDtronix Link; removing it", old.domain, old.entry_id)
            await _async_remove_legacy(hass, old.entry_id, old.domain)


async def async_adopt(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Step 3, from the new entry's setup: move devices and entities over, then drop the legacy entry."""
    old_id = entry.data[CONF_MIGRATED_FROM]
    old_domain = entry.data.get(CONF_MIGRATED_DOMAIN, LEGACY_CLOUD_DOMAIN)
    if hass.config_entries.async_get_entry(old_id) is not None:
        # Entities first: a device leaving the old entry takes that entry's entities on it with it.
        _move_entities(hass, old_id, entry.entry_id)
        _move_devices(hass, old_id, old_domain, entry.entry_id)
        await _async_remove_legacy(hass, old_id, old_domain)
    data = {k: v for k, v in entry.data.items() if k not in (CONF_MIGRATED_FROM, CONF_MIGRATED_DOMAIN)}
    hass.config_entries.async_update_entry(entry, data=data)
    _LOGGER.info("Moved %s entry %s to MDtronix Link entry %s", old_domain, old_id, entry.entry_id)


def _new_id(value: str, old_id: str, new_id: str) -> str:
    return new_id + value[len(old_id) :] if value.startswith(old_id) else value


def _move_devices(hass: HomeAssistant, old_id: str, old_domain: str, new_id: str) -> None:
    devices = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(devices, old_id):
        identifiers = {
            (DOMAIN, _new_id(ident, old_id, new_id)) if domain == old_domain else (domain, ident)
            for domain, ident in device.identifiers
        }
        changes: dict[str, Any] = {"add_config_entry_id": new_id, "new_identifiers": identifiers}
        if device.disabled_by is dr.DeviceEntryDisabler.CONFIG_ENTRY:
            changes["disabled_by"] = None
        devices.async_update_device(device.id, **changes)
        # Separately, so the device has its new entry before it leaves the old one (else it's deleted).
        devices.async_update_device(device.id, remove_config_entry_id=old_id)


def _move_entities(hass: HomeAssistant, old_id: str, new_id: str) -> None:
    entities = er.async_get(hass)
    for registered in er.async_entries_for_config_entry(entities, old_id):
        entity_id = registered.entity_id
        # A legacy entity left from before (Home Assistant restores an "unavailable" state for entities
        # whose integration didn't load) must go before its registry entry can change integration.
        if hass.states.get(entity_id) is not None:
            hass.states.async_remove(entity_id)
        changes: dict[str, Any] = {"new_config_entry_id": new_id}
        # Only a changed unique id may be passed: the registry takes the same one as a clash with itself.
        if (unique_id := _new_id(registered.unique_id, old_id, new_id)) != registered.unique_id:
            changes["new_unique_id"] = unique_id
        try:
            entities.async_update_entity_platform(entity_id, DOMAIN, **changes)
        except ValueError as err:
            _LOGGER.warning("Could not move %s to MDtronix Link: %s", entity_id, err)
            continue
        if registered.disabled_by is er.RegistryEntryDisabler.CONFIG_ENTRY:
            entities.async_update_entity(entity_id, disabled_by=None)


async def _async_remove_legacy(hass: HomeAssistant, old_id: str, old_domain: str) -> None:
    if hass.config_entries.async_get_entry(old_id) is not None:
        await hass.config_entries.async_remove(old_id)
    # Raised by Home Assistant when the old integration's folder is already gone.
    ir.async_delete_issue(hass, "homeassistant", f"integration_not_found.{old_domain}")
    if old_domain == LEGACY_CLOUD_DOMAIN:
        for issue_id in _LEGACY_ISSUES:
            ir.async_delete_issue(hass, LEGACY_CLOUD_DOMAIN, issue_id)
