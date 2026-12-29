"""Alerts to the Smart Nivas app on phones, also while it is closed.

Home Assistant only sends a phone what an automation tells it to. A family should hear about smoke or a leak
without writing one, so this watches the sensors itself. Each phone says in its own registration (Home
Assistant's mobile_app part, `app_data.alerts`) which kinds it wants. Nothing is sent until one asks.

An alert goes to the MDtronix relay (POST /v1/push), which hands it to Google for the phone.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
import logging
from time import monotonic
from typing import Any, Final

import aiohttp
from homeassistant.components import websocket_api
from homeassistant.const import ATTR_DEVICE_CLASS, ATTR_ENTITY_ID, EVENT_HOMEASSISTANT_STOP, EVENT_STATE_CHANGED
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
import voluptuous as vol

from .const import DOMAIN, RELAY_URL

_LOGGER = logging.getLogger(__name__)

PUSH_URL: Final = f"{RELAY_URL}/v1/push"
APP_ID: Final = "com.mdtronix.smartnivas"
MOBILE_APP: Final = "mobile_app"

SMOKE: Final = "smoke"
LEAK: Final = "leak"
ALARM: Final = "alarm"
TANK: Final = "tank"
DOORBELL: Final = "doorbell"
KINDS: Final = (SMOKE, LEAK, ALARM, TANK, DOORBELL)
# These ring as loud as the phone allows. The app sets the sound up under this name.
DANGERS: Final = (SMOKE, LEAK, ALARM)

# The same thing is not told again within this time. A sensor at the edge of wet goes on and off all day.
REPEAT_S: Final = 5 * 60
DOORBELL_REPEAT_S: Final = 20
# A level sensor can miss a few readings and recover.
SENSOR_FAULT_HOLD_S: Final = 120
# The internet at home can be away just when it matters.
RETRY_S: Final = (5, 20, 60, 300, 900)
TIMEOUT_S: Final = 15

_SENSORS: Final = {
    "smoke": (SMOKE, "Smoke", "{name} has found smoke."),
    "gas": (SMOKE, "Gas", "{name} has found gas."),
    "carbon_monoxide": (SMOKE, "Carbon monoxide", "{name} has found carbon monoxide."),
    "moisture": (LEAK, "Water leak", "{name} has found water."),
}
# FloX entities, by the end of their unique id (devices/wtlc.py).
_TANK: Final = {
    "_dry_run": ("Pump ran dry", "{device} stopped the pump, because no water was coming.", 0),
    "_sensor_error": ("Level sensor fault", "{device} can't read the water level.", SENSOR_FAULT_HOLD_S),
    "_sensor_blocked": ("Level sensor blocked", "Something is in front of the level sensor of {device}.", SENSOR_FAULT_HOLD_S),
}


@dataclass(frozen=True)
class Alert:
    kind: str
    title: str
    message: str
    page: str
    # The alert that this one replaces on the phone.
    tag: str
    hold: int = 0
    repeat: int = REPEAT_S


@dataclass
class _Watched:
    told: bool = False
    told_at: float | None = None
    cancel: Any = field(default=None)

    def stop_waiting(self) -> None:
        if self.cancel:
            self.cancel()
            self.cancel = None


def phones(hass: HomeAssistant, kind: str | None = None) -> list[Mapping[str, Any]]:
    """The registrations of the Smart Nivas app that can get alerts, and want this kind."""
    found = []
    for entry in hass.config_entries.async_entries(MOBILE_APP, include_disabled=False):
        app_data = entry.data.get("app_data") or {}
        if entry.data.get("app_id") != APP_ID or not isinstance(app_data.get("push_token"), str):
            continue
        wanted = app_data.get("alerts")
        if kind is None or (isinstance(wanted, list) and kind in wanted):
            found.append(entry.data)
    return found


def _name(hass: HomeAssistant, state: State) -> str:
    """The name of a sensor, with its room when the name doesn't say it."""
    entity = er.async_get(hass).async_get(state.entity_id)
    area_id = entity.area_id if entity else None
    if entity and not area_id and entity.device_id and (device := dr.async_get(hass).async_get(entity.device_id)):
        area_id = device.area_id
    area = ar.async_get(hass).async_get_area(area_id) if area_id else None
    return state.name if not area or area.name.lower() in state.name.lower() else f"{state.name} ({area.name})"


def read_alert(hass: HomeAssistant, state: State) -> Alert | None:
    """What this entity warns about while it is on. None for everything that is no alert."""
    if state.domain == "alarm_control_panel":
        return Alert(ALARM, "Alarm", f"{_name(hass, state)} has gone off.", "/security", state.entity_id)
    device_class = state.attributes.get(ATTR_DEVICE_CLASS)
    if state.domain == "event":
        if device_class != "doorbell":
            return None
        return Alert(
            DOORBELL, "Doorbell", f"Someone is at the door: {_name(hass, state)}.", "/", state.entity_id, repeat=DOORBELL_REPEAT_S
        )
    if state.domain != "binary_sensor":
        return None
    if device_class in _SENSORS:
        # A group only repeats what its members say.
        if state.attributes.get(ATTR_ENTITY_ID):
            return None
        kind, title, text = _SENSORS[device_class]
        return Alert(kind, title, text.format(name=_name(hass, state)), "/security", state.entity_id)
    if device_class != "problem":
        return None
    entity = er.async_get(hass).async_get(state.entity_id)
    if not entity or entity.platform != DOMAIN:
        return None
    for ending, (title, text, hold) in _TANK.items():
        if entity.unique_id.endswith(ending):
            device = dr.async_get(hass).async_get(entity.device_id) if entity.device_id else None
            name = (device.name_by_user or device.name) if device else None
            # The app knows a tank by its level sensor.
            level = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, entity.unique_id.removesuffix(ending) + "_level")
            page = f"/tank?id={level}" if level else "/tank"
            return Alert(TANK, title, text.format(device=name or "FloX"), page, state.entity_id, hold)
    return None


def _is_active(state: State) -> bool:
    return state.state == ("triggered" if state.domain == "alarm_control_panel" else STATE_ON)


class AlertWatcher:
    """Turns the states of the home into alerts, each told once."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._watched: dict[str, _Watched] = {}

    @callback
    def async_start(self) -> None:
        # Runs for as long as Home Assistant does, like the integration's own setup.
        self._hass.bus.async_listen(EVENT_STATE_CHANGED, self._changed, event_filter=self._is_watched)
        self._hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._stop)
        # What went wrong before this was loaded. Entities that load later come in as changes.
        for state in self._hass.states.async_all(("binary_sensor", "alarm_control_panel")):
            self._look(state)

    @callback
    def _stop(self, _event: Event) -> None:
        for watched in self._watched.values():
            watched.stop_waiting()

    @callback
    def _is_watched(self, data: EventStateChangedData) -> bool:
        return data["entity_id"].startswith(("binary_sensor.", "alarm_control_panel.", "event."))

    @callback
    def _changed(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if new is None:
            if watched := self._watched.pop(event.data["entity_id"], None):
                watched.stop_waiting()
        elif new.domain == "event":
            self._rang(old, new)
        else:
            self._look(new)

    @callback
    def _rang(self, old: State | None, new: State) -> None:
        # The state is the time of the last ring. Without an old state it is one from before a restart.
        if old is None or old.state in (new.state, STATE_UNAVAILABLE) or new.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        if not (alert := read_alert(self._hass, new)):
            return
        watched = self._watched.setdefault(new.entity_id, _Watched())
        if watched.told_at is None or monotonic() - watched.told_at >= alert.repeat:
            self._tell(watched, alert)

    @callback
    def _look(self, state: State) -> None:
        watched = self._watched.get(state.entity_id)
        if not _is_active(state):
            # A sensor that falls silent has not said that all is well.
            if watched and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                watched.told = False
                watched.stop_waiting()
            return
        if watched and (watched.told or watched.cancel):
            return
        if not (alert := read_alert(self._hass, state)):
            return
        watched = self._watched.setdefault(state.entity_id, _Watched())
        wait = float(alert.hold)
        if watched.told_at is not None:
            wait = max(wait, watched.told_at + alert.repeat - monotonic())
        if wait <= 0:
            self._tell(watched, alert)
            return

        @callback
        def look_again(_now: datetime) -> None:
            watched.cancel = None
            now = self._hass.states.get(state.entity_id)
            if now and _is_active(now) and (still := read_alert(self._hass, now)):
                self._tell(watched, still)

        watched.cancel = async_call_later(self._hass, wait, look_again)

    @callback
    def _tell(self, watched: _Watched, alert: Alert) -> None:
        watched.told = True
        watched.told_at = monotonic()
        for phone in phones(self._hass, alert.kind):
            self._hass.async_create_background_task(async_send(self._hass, phone, alert, RETRY_S), f"{DOMAIN} alert")


async def async_send(hass: HomeAssistant, phone: Mapping[str, Any], alert: Alert, retry: tuple[int, ...] = ()) -> str | None:
    """Send one alert to one phone. Returns None, or why it failed."""
    data: dict[str, Any] = {"tag": alert.tag, "clickAction": alert.page}
    if alert.kind in DANGERS:
        data["channel"] = "danger"
    # The form of Home Assistant's own mobile_app notifications. Always to the relay: the address that the
    # phone registered is not used.
    body = {
        "title": alert.title,
        "message": alert.message,
        "data": data,
        "push_token": phone["app_data"]["push_token"],
        "registration_info": {"app_id": APP_ID, "app_version": phone.get("app_version"), "webhook_id": ""},
    }
    session = async_get_clientsession(hass)
    problem = "unreachable"
    for wait in (0, *retry):
        await asyncio.sleep(wait)
        try:
            async with session.post(PUSH_URL, json=body, timeout=aiohttp.ClientTimeout(total=TIMEOUT_S)) as res:
                if res.status < 300:
                    return None
                answer = await res.json(content_type=None)
                problem = str(answer.get("error")) if isinstance(answer, dict) else str(res.status)
                # The phone is gone, or the alert can't be read: the same again changes nothing.
                if res.status < 500 and res.status != 429:
                    break
        except (aiohttp.ClientError, TimeoutError, ValueError):
            problem = "unreachable"
    _LOGGER.warning("Could not send an alert to %s: %s", phone.get("device_name"), problem)
    return problem


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/alerts/test", vol.Required("webhook_id"): str})
@websocket_api.async_response
async def ws_test(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Send a test alert to the phone that asks. An unknown command tells the app that MDtronix Link is too old."""
    for phone in phones(hass):
        if phone.get("webhook_id") == msg["webhook_id"] and phone.get("user_id") == connection.user.id:
            problem = await async_send(hass, phone, Alert("test", "Test alert", "Alerts from your home reach this phone.", "/", "test"))
            connection.send_result(msg["id"], {"sent": problem is None, "problem": problem})
            return
    connection.send_result(msg["id"], {"sent": False, "problem": "not_registered"})


@callback
def async_setup_alerts(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_test)
    AlertWatcher(hass).async_start()
