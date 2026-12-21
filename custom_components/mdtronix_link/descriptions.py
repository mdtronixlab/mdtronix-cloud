"""What a device driver declares for each entity, in terms any MDtronix device can use.

A driver (devices/<type>.py) lists these; the platform modules (sensor.py, switch.py, ...) turn them into
entities. The functions read DeviceData (the device's latest snapshot and kept messages) and the device
entry's options (such as a FloX's tank size), so a driver needs no entity classes of its own.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntityDescription
from homeassistant.components.button import ButtonEntityDescription
from homeassistant.components.number import NumberEntityDescription
from homeassistant.components.sensor import SensorEntityDescription
from homeassistant.components.switch import SwitchEntityDescription

from .devices.link import DeviceData

type Options = Mapping[str, Any]


def _always(_options: Options) -> bool:
    return True


@dataclass(frozen=True, kw_only=True)
class LinkSensorDescription(SensorEntityDescription):
    value_fn: Callable[[DeviceData, Options], Any]
    attributes_fn: Callable[[DeviceData], dict[str, Any] | None] | None = None
    # Whether the entity exists for this entry's options (e.g. litre sensors only once a tank size is set).
    exists_fn: Callable[[Options], bool] = _always


@dataclass(frozen=True, kw_only=True)
class LinkBinarySensorDescription(BinarySensorEntityDescription):
    value_fn: Callable[[DeviceData], bool | None]
    attributes_fn: Callable[[DeviceData], dict[str, Any] | None] | None = None
    exists_fn: Callable[[Options], bool] = _always


@dataclass(frozen=True, kw_only=True)
class LinkSwitchDescription(SwitchEntityDescription):
    is_on_fn: Callable[[DeviceData], bool | None]
    on_command: str
    off_command: str
    exists_fn: Callable[[Options], bool] = _always


@dataclass(frozen=True, kw_only=True)
class LinkNumberDescription(NumberEntityDescription):
    value_fn: Callable[[DeviceData], float | None]
    command_fn: Callable[[float], str]
    # Raises ServiceValidationError when the value can't be accepted given the device's other settings.
    check_fn: Callable[[float, DeviceData], None] | None = None
    exists_fn: Callable[[Options], bool] = _always


@dataclass(frozen=True, kw_only=True)
class LinkButtonDescription(ButtonEntityDescription):
    command: str
    exists_fn: Callable[[Options], bool] = _always
