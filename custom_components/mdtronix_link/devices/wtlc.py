"""FloX water tank controller (WTLC), set up in the MDtronix app for Home Assistant (firmware 1.1.12+).

Snapshot fields and commands: wtlc firmware, src/network/LocalSocket.cpp and src/tank/TankCommands.cpp.
Limits: wtlc include/config.h. The unit ignores a command outside them, so they're checked here first to
give the user a reason.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.button import ButtonDeviceClass
from homeassistant.components.number import NumberDeviceClass, NumberMode
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.components.switch import SwitchDeviceClass
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfInformation,
    UnitOfLength,
    UnitOfTime,
    UnitOfVolume,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
import voluptuous as vol

from ..const import DOMAIN
from ..descriptions import (
    LinkBinarySensorDescription,
    LinkButtonDescription,
    LinkNumberDescription,
    LinkSensorDescription,
    LinkSwitchDescription,
)
from . import DeviceDriver, register
from .link import DeviceData

CONF_TANK_LITRES = "tank_litres"

LEVEL_MIN = 0.0
LEVEL_MAX = 100.0
DRY_RUN_INTERVAL_MIN = 1
DRY_RUN_INTERVAL_MAX = 10
MAX_RUN_TIME_MIN = 1
MAX_RUN_TIME_MAX = 1440  # the firmware allows up to 65535 minutes
# Tank calibration, in cm from the sensor. The AJ-SR04M can't measure under 20 cm and the firmware ignores
# echoes within 3 cm of that, so the full mark must be at least 23 cm away (the app's constants/sensor.ts);
# 800 cm is the sensor's range. The firmware also needs full < empty.
FULL_DISTANCE_MIN = 23
DISTANCE_MAX = 800

STARTER_TYPES = {False: "direct", True: "dol"}

# What last started or stopped the pump (PumpEvents.cpp CAUSE_NAMES), as Home Assistant enum states.
PUMP_EVENT_CAUSES = {
    "unknown": "unknown",
    "auto": "auto",
    "app": "app",
    "button": "button",
    "starter": "starter",
    "resume": "resume",
    "tankFull": "tank_full",
    "dryRun": "dry_run",
    "maxRunTime": "max_run_time",
    "quietHours": "quiet_hours",
    "sensorFault": "sensor_fault",
    "restart": "restart",
    "powerLoss": "power_loss",
    "starterSetting": "starter_setting",
    "starterFull": "starter_full",
}

# Why the running pump is expected to stop (TankController::stopEstimate()).
STOP_REASONS = {
    "auto": "stop_level",
    "tankFull": "tank_full",
    "maxRunTime": "max_run_time",
    "quietHours": "quiet_hours",
}

_EPOCH_ORDINAL = date(1970, 1, 1).toordinal()


def _usage(data: DeviceData) -> dict[str, Any] | None:
    return data.extra.get("usage")


def _last_event(data: DeviceData) -> dict[str, Any] | None:
    return data.extra.get("lastEvent")


def _today(usage: dict[str, Any] | None, key: str) -> int | None:
    """Today's figure from the usage summary's 7-day lists.

    "d" is the device-local day number of the lists' first entry, 0 until the unit has had the time. The
    unit's offset matches Home Assistant's, which gives it the time on every connect.
    """
    if not usage:
        return None
    if not usage.get("d"):
        return None
    today = dt_util.now().date().toordinal() - _EPOCH_ORDINAL
    if usage["d"] != today:
        return 0  # nothing recorded yet today: the newest entry is an earlier day
    values = usage.get(key) or []
    return values[0] if values else 0


def _day(usage: dict[str, Any] | None, key: str, days_ago: int) -> int | None:
    """A figure from the usage summary's 7-day lists (newest first), `days_ago` days before today."""
    if not usage or not usage.get("d"):
        return None
    today = dt_util.now().date().toordinal() - _EPOCH_ORDINAL
    index = days_ago - (today - usage["d"])
    values = usage.get(key) or []
    if index < 0:
        return None  # a day newer than the unit's newest entry: the clocks disagree
    return values[index] if index < len(values) else 0


def _whole_minute(moment: datetime) -> datetime:
    """Rounded to the minute, so a time worked out from a live countdown doesn't change every second."""
    return (moment + timedelta(seconds=30)).replace(second=0, microsecond=0)


def _pump_stops_at(data: DeviceData, _options: Mapping[str, Any]) -> datetime | None:
    minutes = data.state.get("etaMinutes")
    if minutes is None or not data.state.get("pump"):
        return None
    return _whole_minute(dt_util.utcnow() + timedelta(minutes=minutes))


def _last_restart(data: DeviceData, _options: Mapping[str, Any]) -> datetime | None:
    uptime = data.state.get("uptime")
    if uptime is None:
        return None
    return _whole_minute(dt_util.utcnow() - timedelta(seconds=uptime))


def _auto_paused_attributes(data: DeviceData) -> dict[str, Any] | None:
    if not (data.state.get("auto") and data.state.get("autoSuppressed")):
        return None
    return {"waiting_for_level_above_stop": bool(data.state.get("autoSuppressedWaitingAboveStop"))}


def _check_full_distance(value: float, data: DeviceData) -> None:
    empty = data.state.get("emptyDistanceCm")
    if empty is not None and value >= empty:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="full_not_nearer_than_empty",
            translation_placeholders={"empty": _format(empty)},
        )


def _check_empty_distance(value: float, data: DeviceData) -> None:
    full = data.state.get("fullDistanceCm")
    if full is not None and value <= full:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="empty_not_farther_than_full",
            translation_placeholders={"full": _format(full)},
        )


def _tank_litres(options: Mapping[str, Any]) -> int:
    return int(options.get(CONF_TANK_LITRES) or 0)


def _litres(tenths_of_percent: int | None, tank_litres: int) -> float | None:
    if tenths_of_percent is None:
        return None
    return round(tenths_of_percent / 1000 * tank_litres, 1)


def _level(data: DeviceData) -> float | None:
    return data.state.get("level") if data.state.get("levelValid") else None


def _water(data: DeviceData, options: Mapping[str, Any]) -> float | None:
    level = _level(data)
    return None if level is None else round(level / 100 * _tank_litres(options), 1)


def _last_event_time(data: DeviceData, _options: Mapping[str, Any]) -> datetime | None:
    event = _last_event(data) or {}
    return dt_util.utc_from_timestamp(event["t"]) if event.get("t") else None


def _last_event_attributes(data: DeviceData) -> dict[str, Any] | None:
    event = _last_event(data)
    if not event:
        return None
    attributes: dict[str, Any] = {"pump": "on" if event.get("on") else "off", "via": event.get("via")}
    if "level" in event:
        attributes["level"] = event["level"]
    if event.get("run"):
        attributes["run_seconds"] = event["run"]
    return attributes


def _format(value: float) -> str:
    return f"{value:g}"


def _check_start(value: float, data: DeviceData) -> None:
    stop = data.state.get("stopPumpAt")
    if stop is not None and value >= stop:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="start_not_below_stop",
            translation_placeholders={"stop": _format(stop)},
        )


def _check_stop(value: float, data: DeviceData) -> None:
    start = data.state.get("startPumpAt")
    if (start is not None and value <= start) or value <= LEVEL_MIN:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="stop_not_above_start",
            translation_placeholders={"start": _format(start or 0)},
        )


def _with_tank(options: Mapping[str, Any]) -> bool:
    return _tank_litres(options) > 0


def _without_tank(options: Mapping[str, Any]) -> bool:
    return _tank_litres(options) == 0


def _options_schema(options: Mapping[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(CONF_TANK_LITRES, default=_tank_litres(options)): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=1_000_000)
            )
        }
    )


SENSORS = (
    LinkSensorDescription(
        key="level",
        translation_key="level",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda d, _: _level(d),
    ),
    LinkSensorDescription(
        key="water",
        translation_key="water",
        device_class=SensorDeviceClass.VOLUME_STORAGE,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        exists_fn=_with_tank,
        value_fn=_water,
    ),
    LinkSensorDescription(
        key="pump_run_time",
        translation_key="pump_run_time",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        value_fn=lambda d, _: d.state.get("pumpRunMinutes") if d.state.get("pump") else 0,
    ),
    LinkSensorDescription(
        key="pump_time_today",
        translation_key="pump_time_today",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda d, _: _today(_usage(d), "s"),
    ),
    LinkSensorDescription(
        key="pump_time_total",
        translation_key="pump_time_total",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d, _: (_usage(d) or {}).get("t"),
    ),
    # Water drawn from the tank, as the level falls. Without a tank size only as a share of the tank; with
    # one in litres, which the Energy dashboard can use for water consumption.
    LinkSensorDescription(
        key="tank_used_today",
        translation_key="tank_used_today",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        exists_fn=_without_tank,
        value_fn=lambda d, _: None if (v := _today(_usage(d), "su")) is None else v / 10,
    ),
    LinkSensorDescription(
        key="water_used_today",
        translation_key="water_used_today",
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=0,
        exists_fn=_with_tank,
        value_fn=lambda d, o: _litres(_today(_usage(d), "su"), _tank_litres(o)),
    ),
    LinkSensorDescription(
        key="water_used_total",
        translation_key="water_used_total",
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=0,
        exists_fn=_with_tank,
        value_fn=lambda d, o: _litres((_usage(d) or {}).get("u"), _tank_litres(o)),
    ),
    LinkSensorDescription(
        key="last_pump_event",
        translation_key="last_pump_event",
        device_class=SensorDeviceClass.ENUM,
        options=sorted(set(PUMP_EVENT_CAUSES.values())),
        value_fn=lambda d, _: PUMP_EVENT_CAUSES.get((_last_event(d) or {}).get("cause", "")),
        attributes_fn=_last_event_attributes,
    ),
    LinkSensorDescription(
        key="last_pump_event_time",
        translation_key="last_pump_event_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_last_event_time,
    ),
    LinkSensorDescription(
        key="distance",
        translation_key="distance",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.CENTIMETERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d, _: d.state.get("distanceCm"),
    ),
    LinkSensorDescription(
        key="status",
        translation_key="status",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d, _: d.state.get("status") or None,
    ),
    LinkSensorDescription(
        key="pump_time_yesterday",
        translation_key="pump_time_yesterday",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.MINUTES,
        value_fn=lambda d, _: _day(_usage(d), "s", 1),
    ),
    LinkSensorDescription(
        key="tank_used_yesterday",
        translation_key="tank_used_yesterday",
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        exists_fn=_without_tank,
        value_fn=lambda d, _: None if (v := _day(_usage(d), "su", 1)) is None else v / 10,
    ),
    LinkSensorDescription(
        key="water_used_yesterday",
        translation_key="water_used_yesterday",
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        suggested_display_precision=0,
        exists_fn=_with_tank,
        value_fn=lambda d, o: _litres(_day(_usage(d), "su", 1), _tank_litres(o)),
    ),
    # While the pump runs: when the unit expects it to stop, and why (the stop level, the tank full cut-off,
    # the maximum run time or quiet hours), from how fast the level is rising.
    LinkSensorDescription(
        key="pump_stops_at",
        translation_key="pump_stops_at",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_pump_stops_at,
    ),
    LinkSensorDescription(
        key="pump_stop_reason",
        translation_key="pump_stop_reason",
        device_class=SensorDeviceClass.ENUM,
        options=sorted(STOP_REASONS.values()),
        value_fn=lambda d, _: STOP_REASONS.get(d.state.get("etaCause", "")) if d.state.get("pump") else None,
    ),
    LinkSensorDescription(
        key="fill_rate",
        translation_key="fill_rate",
        native_unit_of_measurement="%/min",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda d, _: d.state.get("fillRate") if d.state.get("pump") else None,
    ),
    LinkSensorDescription(
        key="starter_type",
        translation_key="starter_type",
        device_class=SensorDeviceClass.ENUM,
        options=sorted(STARTER_TYPES.values()),
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d, _: None
        if (dol := d.state.get("dolStarterMode")) is None
        else STARTER_TYPES[bool(dol)],
    ),
    LinkSensorDescription(
        key="tank_height",
        translation_key="tank_height",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.CENTIMETERS,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d, _: d.state.get("tankHeightCm"),
    ),
    LinkSensorDescription(
        key="filtered_distance",
        translation_key="filtered_distance",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.CENTIMETERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d, _: d.state.get("filteredCm"),
    ),
    LinkSensorDescription(
        key="last_restart",
        translation_key="last_restart",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_last_restart,
    ),
    LinkSensorDescription(
        key="restart_reason",
        translation_key="restart_reason",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d, _: d.state.get("resetReason") or None,
    ),
    # Only refreshed when something else on the unit changes (it's a volatile field).
    LinkSensorDescription(
        key="free_memory",
        translation_key="free_memory",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d, _: d.state.get("heap"),
    ),
)

BINARY_SENSORS = (
    LinkBinarySensorDescription(
        key="pump",
        translation_key="pump",
        device_class=BinarySensorDeviceClass.RUNNING,
        value_fn=lambda d: d.state.get("pump"),
    ),
    LinkBinarySensorDescription(
        key="sensor_error",
        translation_key="sensor_error",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda d: d.state.get("sensorError"),
    ),
    LinkBinarySensorDescription(
        key="dry_run",
        translation_key="dry_run",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda d: d.state.get("dryRunActive"),
    ),
    # Auto is on, but won't start the pump on its own until the level has been back above the stop level
    # (a manual stop or a dry-run trip).
    LinkBinarySensorDescription(
        key="auto_paused",
        translation_key="auto_paused",
        value_fn=lambda d: bool(d.state.get("auto")) and bool(d.state.get("autoSuppressed")),
        attributes_fn=_auto_paused_attributes,
    ),
    LinkBinarySensorDescription(
        key="quiet_hours",
        translation_key="quiet_hours",
        value_fn=lambda d: d.state.get("quietHours"),
    ),
    # The level is low enough to start, but quiet hours mode is holding the pump until they end.
    LinkBinarySensorDescription(
        key="waiting_for_quiet_hours",
        translation_key="waiting_for_quiet_hours",
        value_fn=lambda d: d.state.get("safetyModePending"),
    ),
    # Something sits on or right in front of the sensor (a droplet, a spider web), so it can't see the water.
    LinkBinarySensorDescription(
        key="sensor_blocked",
        translation_key="sensor_blocked",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda d: d.state.get("sensorBlocked"),
    ),
)

SWITCHES = (
    LinkSwitchDescription(
        key="pump",
        translation_key="pump",
        device_class=SwitchDeviceClass.SWITCH,
        is_on_fn=lambda d: d.state.get("pump"),
        on_command="pump:on",
        off_command="pump:off",
    ),
    LinkSwitchDescription(
        key="auto",
        translation_key="auto",
        is_on_fn=lambda d: d.state.get("auto"),
        on_command="mode:auto",
        off_command="mode:manual",
    ),
    LinkSwitchDescription(
        key="dry_run_protection",
        translation_key="dry_run_protection",
        entity_category=EntityCategory.CONFIG,
        is_on_fn=lambda d: d.state.get("dryRunProtection"),
        on_command="dryrun:on",
        off_command="dryrun:off",
    ),
    # The unit's Safety Mode: the pump never starts during quiet hours.
    LinkSwitchDescription(
        key="quiet_hours_mode",
        translation_key="quiet_hours_mode",
        entity_category=EntityCategory.CONFIG,
        is_on_fn=lambda d: d.state.get("safetyMode"),
        on_command="safety:on",
        off_command="safety:off",
    ),
)

NUMBERS = (
    LinkNumberDescription(
        key="start_level",
        translation_key="start_level",
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=LEVEL_MIN,
        native_max_value=LEVEL_MAX - 1,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda d: d.state.get("startPumpAt"),
        command_fn=lambda v: f"start:{_format(v)}",
        check_fn=_check_start,
    ),
    LinkNumberDescription(
        key="stop_level",
        translation_key="stop_level",
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=LEVEL_MIN + 1,
        native_max_value=LEVEL_MAX,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda d: d.state.get("stopPumpAt"),
        command_fn=lambda v: f"stop:{_format(v)}",
        check_fn=_check_stop,
    ),
    LinkNumberDescription(
        key="max_run_time",
        translation_key="max_run_time",
        entity_category=EntityCategory.CONFIG,
        device_class=NumberDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        native_min_value=MAX_RUN_TIME_MIN,
        native_max_value=MAX_RUN_TIME_MAX,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda d: d.state.get("maxPumpRunTime"),
        command_fn=lambda v: f"maxruntime:{int(v)}",
    ),
    LinkNumberDescription(
        key="dry_run_interval",
        translation_key="dry_run_interval",
        entity_category=EntityCategory.CONFIG,
        device_class=NumberDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        native_min_value=DRY_RUN_INTERVAL_MIN,
        native_max_value=DRY_RUN_INTERVAL_MAX,
        native_step=1,
        value_fn=lambda d: d.state.get("dryRunInterval"),
        command_fn=lambda v: f"dryruninterval:{int(v)}",
    ),
    # Calibration: how far the water is from the sensor when the tank is full, and when it's empty (0%).
    LinkNumberDescription(
        key="full_distance",
        translation_key="full_distance",
        entity_category=EntityCategory.CONFIG,
        device_class=NumberDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.CENTIMETERS,
        native_min_value=FULL_DISTANCE_MIN,
        native_max_value=DISTANCE_MAX - 1,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda d: d.state.get("fullDistanceCm"),
        command_fn=lambda v: f"fulldistance:{int(v)}",
        check_fn=_check_full_distance,
    ),
    LinkNumberDescription(
        key="empty_distance",
        translation_key="empty_distance",
        entity_category=EntityCategory.CONFIG,
        device_class=NumberDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.CENTIMETERS,
        native_min_value=FULL_DISTANCE_MIN + 1,
        native_max_value=DISTANCE_MAX,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda d: d.state.get("emptyDistanceCm"),
        command_fn=lambda v: f"emptydistance:{int(v)}",
        check_fn=_check_empty_distance,
    ),
)

BUTTONS = (
    # After a dry-run trip the pump stays off until someone has checked the water supply and cleared it;
    # Auto then decides whether to restart.
    LinkButtonDescription(key="clear_dry_run", translation_key="clear_dry_run", command="dryrun:clear"),
    LinkButtonDescription(
        key="restart",
        device_class=ButtonDeviceClass.RESTART,
        entity_category=EntityCategory.CONFIG,
        command="restart",
    ),
    # Off by default: both are rarely wanted. Clearing the history zeroes the pump time and water use
    # totals; setting up Wi-Fi again drops the unit off this network until it's set up from the app.
    LinkButtonDescription(
        key="reset_usage",
        translation_key="reset_usage",
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        command="usage:reset",
    ),
    LinkButtonDescription(
        key="setup_wifi_again",
        translation_key="setup_wifi_again",
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        command="wifi:reprovision",
    ),
)

WTLC = register(
    DeviceDriver(
        type="wtlc",
        model="FloX water tank controller",
        name_prefix="FloX",
        keep_messages=("usage", "lastEvent"),
        volatile_fields=("uptime", "heap"),
        sensors=SENSORS,
        binary_sensors=BINARY_SENSORS,
        switches=SWITCHES,
        numbers=NUMBERS,
        buttons=BUTTONS,
        options_schema=_options_schema,
        # Every FloX sold so far (the app's services/api/firmwareApi.ts uses the same code).
        firmware_product="MDT-WTLC-PRO",
    )
)
