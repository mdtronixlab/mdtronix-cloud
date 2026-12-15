"""Small helpers shared by the account and device code."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry

from .const import CONF_ENTRY_TYPE, DOMAIN, ENTRY_TYPE_ACCOUNT, ENTRY_TYPE_DEVICE


def entry_type(entry: ConfigEntry) -> str:
    """An entry without a type is an account: MDtronix Cloud only had those."""
    return entry.data.get(CONF_ENTRY_TYPE, ENTRY_TYPE_ACCOUNT)


def is_device_entry(entry: ConfigEntry) -> bool:
    return entry_type(entry) == ENTRY_TYPE_DEVICE


def state_signal(entry_id: str) -> str:
    """Dispatcher signal that announces the tunnel's connected state for one account entry."""
    return f"{DOMAIN}_state_{entry_id}"
