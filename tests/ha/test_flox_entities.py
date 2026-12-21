"""The entities a FloX gets through its driver, driven by a stand-in link inside a real Home Assistant."""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from homeassistant.const import CONF_HOST, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mdtronix_link.devices.link import DeviceData, LinkError
from custom_components.mdtronix_link.const import (
    CONF_DEVICE_TYPE,
    CONF_ENTRY_TYPE,
    CONF_KEY,
    CONF_SERIAL,
    DOMAIN,
    ENTRY_TYPE_DEVICE,
)
from custom_components.mdtronix_link.devices.firmware import Catalog, FirmwareError, newest_signed, release_notes
from custom_components.mdtronix_link.devices.wtlc import CONF_TANK_LITRES

from .fake_unit import KEY, SERIAL, snapshot

@pytest.fixture(autouse=True)
def no_firmware_catalog():
    """The update entity reads the catalog on the internet; tests get a fixed one."""
    with patch(
        "custom_components.mdtronix_link.update.fetch_catalog",
        return_value=Catalog(latest="1.1.14", notes={"1.1.14": {"features": ["Sensor Blocked warning"], "fixes": ["Pump ripple"]}}),
    ) as catalog:
        yield catalog


# Home Assistant's test zone; the usage lists are dated in device-local days.
TODAY = (datetime.now(ZoneInfo("US/Pacific")).date().toordinal() - datetime(1970, 1, 1).date().toordinal())


class FakeClient:
    def __init__(self, session, host, key, **kwargs):
        self.host = host
        self.connected = True
        self.sent: list[str] = []
        self.fail_sends = False
        self.data = DeviceData(
            state=snapshot(),
            extra={
                "usage": {"t": 5400, "u": 1234, "p": 1500, "d": TODAY, "s": [600, 0], "su": [180, 90], "sp": [200, 0]},
                "lastEvent": {"on": False, "cause": "tankFull", "via": "local", "t": 1762700000, "run": 840, "level": 95.5},
            },
        )
        self._listeners = []
        FakeClient.last = self

    def add_listener(self, listener):
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def push(self, **changes):
        self.data.state = {**self.data.state, **changes}
        for listener in list(self._listeners):
            listener()

    async def send(self, command):
        if self.fail_sends:
            raise LinkError("down")
        self.sent.append(command)

    async def run_forever(self):
        await asyncio.Event().wait()


async def _setup(hass: HomeAssistant, options=None) -> FakeClient:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SERIAL,
        title="FloX 7AF23C",
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
            CONF_DEVICE_TYPE: "wtlc",
            CONF_HOST: "192.168.1.50",
            CONF_SERIAL: SERIAL,
            CONF_KEY: KEY,
        },
        options=options or {},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.mdtronix_link.device.DeviceLink", FakeClient):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    client = FakeClient.last
    client.push()  # as the first snapshot arrives
    await hass.async_block_till_done()
    return client


async def test_readings(hass: HomeAssistant):
    await _setup(hass)
    assert hass.states.get("sensor.flox_7af23c_level").state == "62.5"
    assert hass.states.get("sensor.flox_7af23c_tank_used_today").state == "18.0"
    assert hass.states.get("sensor.flox_7af23c_pump_time_today").state == "10.0"  # 600 s, shown in minutes
    assert hass.states.get("sensor.flox_7af23c_last_pump_change").state == "tank_full"
    assert hass.states.get("sensor.flox_7af23c_last_pump_change").attributes["level"] == 95.5
    assert hass.states.get("binary_sensor.flox_7af23c_pump").state == "off"
    assert hass.states.get("switch.flox_7af23c_auto").state == "on"
    assert hass.states.get("number.flox_7af23c_start_level").state == "30"
    # Litres only once the tank size is known.
    assert hass.states.get("sensor.flox_7af23c_water_used_today") is None

    entry = hass.config_entries.async_entries(DOMAIN)[0]
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.identifiers == {(DOMAIN, SERIAL)}
    assert device.manufacturer == "MDtronix" and device.serial_number == SERIAL
    assert device.sw_version == "1.1.12"


async def test_litres_with_a_tank_size(hass: HomeAssistant):
    await _setup(hass, {CONF_TANK_LITRES: 1000})
    assert hass.states.get("sensor.flox_7af23c_water_in_tank").state == "625.0"
    assert hass.states.get("sensor.flox_7af23c_water_used_today").state == "180.0"
    assert hass.states.get("sensor.flox_7af23c_water_used").state == "1234.0"
    assert hass.states.get("sensor.flox_7af23c_tank_used_today") is None


async def test_controls_send_commands(hass: HomeAssistant):
    client = await _setup(hass)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.flox_7af23c_pump"}, blocking=True)
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.flox_7af23c_auto"}, blocking=True)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.flox_7af23c_start_level", "value": 25}, blocking=True
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.flox_7af23c_maximum_run_time", "value": 90}, blocking=True
    )
    await hass.services.async_call("button", "press", {"entity_id": "button.flox_7af23c_clear_dry_run"}, blocking=True)
    assert client.sent == ["pump:on", "mode:manual", "start:25", "maxruntime:90", "dryrun:clear"]

    client.push(pump=True, pumpRunMinutes=3)
    await hass.async_block_till_done()
    assert hass.states.get("switch.flox_7af23c_pump").state == "on"
    assert hass.states.get("sensor.flox_7af23c_current_run").state == "3"


async def test_levels_are_checked_before_sending(hass: HomeAssistant):
    client = await _setup(hass)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": "number.flox_7af23c_start_level", "value": 95}, blocking=True
        )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": "number.flox_7af23c_stop_level", "value": 30}, blocking=True
        )
    assert client.sent == []


async def test_more_readings(hass: HomeAssistant):
    client = await _setup(hass)
    assert hass.states.get("sensor.flox_7af23c_pump_time_yesterday").state == "0.0"
    assert hass.states.get("sensor.flox_7af23c_tank_used_yesterday").state == "9.0"
    assert hass.states.get("sensor.flox_7af23c_starter_type").state == "direct"
    assert hass.states.get("sensor.flox_7af23c_tank_height").state == "200"
    assert hass.states.get("sensor.flox_7af23c_restart_reason").state == "Power On"
    assert hass.states.get("sensor.flox_7af23c_last_restart").state not in (None, "unknown")
    assert hass.states.get("binary_sensor.flox_7af23c_level_sensor_blocked").state == "off"
    assert hass.states.get("binary_sensor.flox_7af23c_waiting_for_quiet_hours_to_end").state == "off"
    assert hass.states.get("number.flox_7af23c_full_tank_distance").state == "25"
    assert hass.states.get("number.flox_7af23c_empty_tank_distance").state == "180"
    # Nothing to estimate while the pump is off.
    assert hass.states.get("sensor.flox_7af23c_pump_expected_to_stop").state == "unknown"
    assert hass.states.get("sensor.flox_7af23c_pump_will_stop_for").state == "unknown"
    # Off by default.
    assert hass.states.get("sensor.flox_7af23c_filtered_sensor_distance") is None
    assert hass.states.get("sensor.flox_7af23c_free_memory") is None
    assert hass.states.get("button.flox_7af23c_clear_pump_history") is None
    assert hass.states.get("button.flox_7af23c_set_up_wi_fi_again") is None

    client.push(
        pump=True,
        etaMinutes=12.4,
        etaCause="auto",
        fillRate=1.25,
        sensorBlocked=True,
        safetyModePending=True,
        autoSuppressed=True,
        autoSuppressedWaitingAboveStop=True,
        dolStarterMode=True,
    )
    await hass.async_block_till_done()
    stops = datetime.fromisoformat(hass.states.get("sensor.flox_7af23c_pump_expected_to_stop").state)
    assert stops.second == 0
    assert 11 <= (stops - datetime.now(stops.tzinfo)).total_seconds() / 60 <= 13
    assert hass.states.get("sensor.flox_7af23c_pump_will_stop_for").state == "stop_level"
    assert hass.states.get("sensor.flox_7af23c_fill_rate").state == "1.25"
    assert hass.states.get("binary_sensor.flox_7af23c_level_sensor_blocked").state == "on"
    assert hass.states.get("binary_sensor.flox_7af23c_waiting_for_quiet_hours_to_end").state == "on"
    paused = hass.states.get("binary_sensor.flox_7af23c_auto_paused")
    assert paused.state == "on" and paused.attributes["waiting_for_level_above_stop"] is True
    assert hass.states.get("sensor.flox_7af23c_starter_type").state == "dol"


async def test_calibration(hass: HomeAssistant):
    client = await _setup(hass)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.flox_7af23c_full_tank_distance", "value": 30}, blocking=True
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.flox_7af23c_empty_tank_distance", "value": 150}, blocking=True
    )
    assert client.sent == ["fulldistance:30", "emptydistance:150"]
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": "number.flox_7af23c_full_tank_distance", "value": 180}, blocking=True
        )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": "number.flox_7af23c_empty_tank_distance", "value": 25}, blocking=True
        )
    # Under the sensor's 23 cm minimum: refused by Home Assistant's own range check.
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": "number.flox_7af23c_full_tank_distance", "value": 15}, blocking=True
        )
    assert client.sent == ["fulldistance:30", "emptydistance:150"]


async def test_firmware_update(hass: HomeAssistant):
    client = await _setup(hass)
    await hass.async_block_till_done()
    update = hass.states.get("update.flox_7af23c_firmware")
    assert update.state == "on"
    assert update.attributes["installed_version"] == "1.1.12"
    assert update.attributes["latest_version"] == "1.1.14"
    assert "Sensor Blocked warning" in update.attributes["release_summary"]

    sent = []

    percentages = []

    async def fake_install(session, host, serial, image, progress=None):
        sent.append((host, serial, image))
        for fraction in (0.25, 0.5, 1.0):
            progress(fraction)
            percentages.append(hass.states.get("update.flox_7af23c_firmware").attributes["update_percentage"])
        # The unit restarts on the new build and reports it.
        hass.loop.call_later(0.05, lambda: client.push(fw="1.1.14"))

    with (
        patch("custom_components.mdtronix_link.update.download", return_value=b"image") as download,
        patch("custom_components.mdtronix_link.update.install", side_effect=fake_install),
    ):
        await hass.services.async_call("update", "install", {"entity_id": "update.flox_7af23c_firmware"}, blocking=True)
    download.assert_called_once()
    assert download.call_args.args[1:] == ("MDT-WTLC-PRO", "1.1.14")
    assert sent == [("192.168.1.50", SERIAL, b"image")]
    assert percentages == [25, 50, 100]
    await hass.async_block_till_done()
    update = hass.states.get("update.flox_7af23c_firmware")
    assert update.state == "off" and update.attributes["in_progress"] is False


async def test_firmware_update_refused(hass: HomeAssistant):
    await _setup(hass)
    await hass.async_block_till_done()
    with (
        patch("custom_components.mdtronix_link.update.download", return_value=b"image"),
        patch("custom_components.mdtronix_link.update.install", side_effect=FirmwareError("the device couldn't install the update: bad signature")),
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call("update", "install", {"entity_id": "update.flox_7af23c_firmware"}, blocking=True)
    assert hass.states.get("update.flox_7af23c_firmware").attributes["in_progress"] is False


def test_catalog_helpers():
    releases = [
        {"version": "1.1.15", "signed": False},
        {"version": "1.1.14", "signed": True},
        {"version": "1.1.9", "signed": True},
        {"version": "junk", "signed": True},
    ]
    assert newest_signed(releases) == "1.1.14"
    notes = {"1.1.12": {"features": ["old"]}, "1.1.13": {"fixes": ["a"]}, "1.1.14": {"features": ["b"]}}
    text = release_notes(notes, "1.1.12", "1.1.14")
    assert text.index("1.1.14") < text.index("1.1.13") and "old" not in text and "- Fixed: a" in text


async def test_unavailable_while_the_link_is_down(hass: HomeAssistant):
    client = await _setup(hass)
    client.connected = False
    client.push()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.flox_7af23c_level").state == STATE_UNAVAILABLE

    client.connected = True
    client.fail_sends = True
    client.push()
    await hass.async_block_till_done()
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.flox_7af23c_pump"}, blocking=True)


async def test_unload(hass: HomeAssistant):
    await _setup(hass)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.flox_7af23c_level").state == STATE_UNAVAILABLE
