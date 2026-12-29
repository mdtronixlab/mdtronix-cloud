"""Alerts to the Smart Nivas app, inside a real Home Assistant with a stand-in relay."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import aiohttp
import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.mdtronix_link.alerts import APP_ID, KINDS, PUSH_URL
from custom_components.mdtronix_link.const import DOMAIN

LEAK = "binary_sensor.sink"


def phone(hass: HomeAssistant, name: str, alerts=KINDS, app_id=APP_ID, user_id="u", **app_data) -> None:
    data = {"push_token": f"token-{name}", "push_url": "https://elsewhere.example/x", "alerts": list(alerts), **app_data}
    MockConfigEntry(
        domain="mobile_app",
        data={"app_id": app_id, "app_version": "1", "device_name": name, "webhook_id": f"hook-{name}", "user_id": user_id, "app_data": data},
    ).add_to_hass(hass)


@pytest.fixture
def clock():
    """Moves the clock that tells how long ago an alert was."""
    now = [1000.0]
    with patch("custom_components.mdtronix_link.alerts.monotonic", lambda: now[0]):
        yield now


@pytest.fixture
async def relay(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, clock):
    aioclient_mock.post(PUSH_URL, status=201, json={"sent": True})
    return aioclient_mock


async def start(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done(wait_background_tasks=True)


async def put(hass: HomeAssistant, entity_id: str, state: str, device_class: str | None = "moisture", **attributes) -> None:
    hass.states.async_set(entity_id, state, {"device_class": device_class, **attributes})
    await hass.async_block_till_done(wait_background_tasks=True)


async def pass_time(hass: HomeAssistant, clock, seconds: float) -> None:
    clock[0] += seconds
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds + 1))
    await hass.async_block_till_done(wait_background_tasks=True)


def sent(relay) -> list[dict]:
    return [call[2] for call in relay.mock_calls]


async def test_leak_goes_to_the_phones_that_want_it(hass, relay):
    phone(hass, "a")
    phone(hass, "b", alerts=["smoke"])
    phone(hass, "other-app", app_id="io.homeassistant.companion.android")
    phone(hass, "no-token", push_token=None)
    await start(hass)
    await put(hass, LEAK, "off", friendly_name="Sink")
    assert sent(relay) == []
    await put(hass, LEAK, "on", friendly_name="Sink")
    (body,) = sent(relay)
    assert body["push_token"] == "token-a"
    assert (body["title"], body["message"]) == ("Water leak", "Sink has found water.")
    assert body["data"] == {"tag": LEAK, "clickAction": "/security", "channel": "danger"}
    assert "hook-a" not in str(body)


async def test_told_once_until_it_is_over(hass, relay, clock):
    phone(hass, "a")
    await start(hass)
    await put(hass, LEAK, "on")
    await put(hass, LEAK, "on", battery=5)
    await put(hass, LEAK, "unavailable")
    await put(hass, LEAK, "on")
    assert len(sent(relay)) == 1
    clock[0] += 3600
    await put(hass, LEAK, "off")
    await put(hass, LEAK, "on")
    assert len(sent(relay)) == 2


async def test_flapping_sensor_waits_and_still_tells(hass, relay, clock):
    phone(hass, "a")
    await start(hass)
    for _ in range(5):
        await put(hass, LEAK, "on")
        await put(hass, LEAK, "off")
    assert len(sent(relay)) == 1
    await put(hass, LEAK, "on")
    assert len(sent(relay)) == 1
    await pass_time(hass, clock, 301)
    assert len(sent(relay)) == 2


async def test_danger_from_before_the_start_is_told(hass, relay):
    phone(hass, "a")
    hass.states.async_set("binary_sensor.kitchen", "on", {"device_class": "smoke"})
    await start(hass)
    assert [b["title"] for b in sent(relay)] == ["Smoke"]


async def test_groups_and_other_sensors_are_left_out(hass, relay):
    phone(hass, "a")
    await start(hass)
    hass.states.async_set("binary_sensor.all_leaks", "on", {"device_class": "moisture", "entity_id": [LEAK]})
    await put(hass, "binary_sensor.door", "on", "door")
    await put(hass, "binary_sensor.printer", "on", "problem")
    await put(hass, "binary_sensor.plain", "on", None)
    assert sent(relay) == []


async def test_alarm(hass, relay):
    phone(hass, "a")
    await start(hass)
    await put(hass, "alarm_control_panel.home", "armed_away", None, friendly_name="Home alarm")
    await put(hass, "alarm_control_panel.home", "triggered", None, friendly_name="Home alarm")
    assert [b["message"] for b in sent(relay)] == ["Home alarm has gone off."]


async def test_doorbell(hass, relay, clock):
    phone(hass, "a")
    await start(hass)
    bell = "event.front_door"
    await put(hass, bell, "2026-12-28T10:00:00.000+00:00", "doorbell")
    assert sent(relay) == []  # from before a restart
    await put(hass, bell, "2026-12-29T10:00:00.000+00:00", "doorbell")
    assert len(sent(relay)) == 1
    assert "channel" not in sent(relay)[0]["data"]
    await put(hass, bell, "2026-12-29T10:00:03.000+00:00", "doorbell")
    assert len(sent(relay)) == 1
    clock[0] += 60
    await put(hass, bell, "unavailable", "doorbell")
    await put(hass, bell, "2026-12-29T10:00:03.000+00:00", "doorbell")
    assert len(sent(relay)) == 1
    await put(hass, bell, "2026-12-29T10:01:03.000+00:00", "doorbell")
    assert len(sent(relay)) == 2


async def test_tank(hass, relay, clock):
    phone(hass, "a")
    await start(hass)
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, "S1")}, name="Roof tank")
    ids = {
        key: er.async_get(hass).async_get_or_create("binary_sensor", DOMAIN, f"S1_{key}", device_id=device.id).entity_id
        for key in ("dry_run", "sensor_error", "sensor_blocked", "pump")
    }
    level = er.async_get(hass).async_get_or_create("sensor", DOMAIN, "S1_level", device_id=device.id).entity_id
    await put(hass, ids["pump"], "on", "running")
    assert sent(relay) == []
    await put(hass, ids["dry_run"], "on", "problem")
    assert sent(relay)[0]["message"] == "Roof tank stopped the pump, because no water was coming."
    assert sent(relay)[0]["data"] == {"tag": ids["dry_run"], "clickAction": f"/tank?id={level}"}
    # A short hiccup of the level sensor is not told, a lasting one is.
    await put(hass, ids["sensor_error"], "on", "problem")
    await put(hass, ids["sensor_error"], "off", "problem")
    await pass_time(hass, clock, 130)
    assert len(sent(relay)) == 1
    await put(hass, ids["sensor_error"], "on", "problem")
    assert len(sent(relay)) == 1
    await pass_time(hass, clock, 130)
    assert [b["title"] for b in sent(relay)] == ["Pump ran dry", "Level sensor fault"]


async def test_room_is_said_when_the_name_leaves_it_out(hass, relay):
    phone(hass, "a")
    await start(hass)
    area = ar.async_get(hass).async_create("Kitchen")
    entity = er.async_get(hass).async_get_or_create("binary_sensor", "zha", "1")
    er.async_get(hass).async_update_entity(entity.entity_id, area_id=area.id)
    await put(hass, entity.entity_id, "on", friendly_name="Sink")
    assert sent(relay)[0]["message"] == "Sink (Kitchen) has found water."


async def test_tries_again_without_internet(hass, aioclient_mock, clock):
    phone(hass, "a")
    aioclient_mock.post(PUSH_URL, exc=aiohttp.ClientError())
    with patch("custom_components.mdtronix_link.alerts.RETRY_S", (0, 0)):
        await start(hass)
        await put(hass, LEAK, "on")
    assert aioclient_mock.call_count == 3


async def test_does_not_try_again_when_the_phone_is_gone(hass, aioclient_mock, clock):
    phone(hass, "a")
    aioclient_mock.post(PUSH_URL, status=410, json={"error": "unregistered"})
    with patch("custom_components.mdtronix_link.alerts.RETRY_S", (0, 0)):
        await start(hass)
        await put(hass, LEAK, "on")
    assert aioclient_mock.call_count == 1


async def test_test_alert_only_to_the_own_phone(hass, relay, hass_ws_client, hass_admin_user):
    phone(hass, "mine", alerts=[], user_id=hass_admin_user.id)
    phone(hass, "theirs", user_id="someone-else")
    await start(hass)
    client = await hass_ws_client(hass)

    async def ask(webhook_id: str) -> dict:
        await client.send_json_auto_id({"type": f"{DOMAIN}/alerts/test", "webhook_id": webhook_id})
        return (await client.receive_json())["result"]

    assert await ask("hook-theirs") == {"sent": False, "problem": "not_registered"}
    assert sent(relay) == []
    assert await ask("hook-mine") == {"sent": True, "problem": None}
    assert sent(relay)[0]["push_token"] == "token-mine"
