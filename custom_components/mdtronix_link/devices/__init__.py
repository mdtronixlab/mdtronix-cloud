"""Device drivers: one per kind of MDtronix device.

To add a new device to Home Assistant:

1. Make its firmware speak the MDtronix local protocol (devices/link.py): announce `_mdtronix._tcp` with
   TXT `type=<your type>`, serve /api/device and /api/nivas/pair, and the WebSocket on port 81.
2. Add devices/<your type>.py with a DeviceDriver listing its entities (see devices/wtlc.py), and import
   it below.
3. Add the entities' names to strings.json (and translations/en.json), and icons to icons.json.

Discovery, pairing, the live link, reconnects, the device page and the entities' platforms all come
from the shared code. Nothing else changes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from homeassistant.const import Platform
import voluptuous as vol

from ..descriptions import (
    LinkBinarySensorDescription,
    LinkButtonDescription,
    LinkNumberDescription,
    LinkSensorDescription,
    LinkSwitchDescription,
)


@dataclass(frozen=True, kw_only=True)
class DeviceDriver:
    """Everything Home Assistant needs to know about one kind of MDtronix device."""

    # The device's TXT `type`, also stored in its config entry.
    type: str
    model: str
    # Devices are named "<name_prefix> <last 6 of serial>", e.g. "FloX 1A2B3C".
    name_prefix: str
    # One-key messages to keep besides the snapshot, e.g. ("usage", "lastEvent").
    keep_messages: tuple[str, ...] = ()
    # Snapshot fields that change all the time without meaning anything changed.
    volatile_fields: tuple[str, ...] = ()
    sensors: tuple[LinkSensorDescription, ...] = ()
    binary_sensors: tuple[LinkBinarySensorDescription, ...] = ()
    switches: tuple[LinkSwitchDescription, ...] = ()
    numbers: tuple[LinkNumberDescription, ...] = ()
    buttons: tuple[LinkButtonDescription, ...] = ()
    # The device's options form (Configure), given the current options. None: no options.
    options_schema: Callable[[Mapping[str, Any]], vol.Schema] | None = None
    # The device's product code in the MDtronix firmware catalog (devices/firmware.py), for an update entity.
    # None: no firmware updates from Home Assistant.
    firmware_product: str | None = None
    # Whether the device gives Home Assistant the time on connect (it has no clock of its own).
    wants_clock: bool = True
    platforms: tuple[Platform, ...] = field(init=False)

    def __post_init__(self) -> None:
        used = []
        for platform, descriptions in (
            (Platform.BINARY_SENSOR, self.binary_sensors),
            (Platform.BUTTON, self.buttons),
            (Platform.NUMBER, self.numbers),
            (Platform.SENSOR, self.sensors),
            (Platform.SWITCH, self.switches),
        ):
            if descriptions:
                used.append(platform)
        if self.firmware_product:
            used.append(Platform.UPDATE)
        object.__setattr__(self, "platforms", tuple(used))

    def device_name(self, serial: str) -> str:
        return f"{self.name_prefix} {serial[-6:]}"


DRIVERS: dict[str, DeviceDriver] = {}


def register(driver: DeviceDriver) -> DeviceDriver:
    if driver.type in DRIVERS:
        raise ValueError(f"two drivers for {driver.type}")
    DRIVERS[driver.type] = driver
    return driver


def get_driver(device_type: str | None) -> DeviceDriver | None:
    return DRIVERS.get(device_type or "")


# Each driver registers itself on import.
from . import wtlc  # noqa: E402,F401
