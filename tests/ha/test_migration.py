"""Taking over MDtronix Cloud and MDtronix Smart Nivas entries on first start (migrate.py)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mdtronix_link.const import (
    CONF_DEVICE_TYPE,
    CONF_ENTRY_TYPE,
    CONF_KEY,
    CONF_MIGRATED_FROM,
    CONF_SERIAL,
    CONF_SUBDOMAIN,
    CONF_TUNNEL_TOKEN,
    CONF_TUNNEL_URL,
    CONF_REMOTE_URL,
    CONF_VOICE_PIN,
    CONF_EXPOSED_GOOGLE,
    DOMAIN,
    ENTRY_TYPE_ACCOUNT,
    ENTRY_TYPE_DEVICE,
)
from custom_components.mdtronix_link.devices.wtlc import CONF_TANK_LITRES

from .fake_unit import KEY, SERIAL
from .test_flox_entities import FakeClient

CLOUD_DATA = {
    "email": "owner@example.com",
    CONF_TUNNEL_TOKEN: "token",
    CONF_TUNNEL_URL: "wss://relay.invalid/v1/tunnel",
    CONF_SUBDOMAIN: "home",
    CONF_REMOTE_URL: "https://home.invalid",
}
CLOUD_OPTIONS = {CONF_VOICE_PIN: "1234", CONF_EXPOSED_GOOGLE: ["light.kitchen"]}
NIVAS_DATA = {"host": "192.168.1.50", CONF_SERIAL: SERIAL, CONF_KEY: KEY}


@pytest.fixture
def no_network():
    tunnel = MagicMock(run=AsyncMock(), close=AsyncMock())
    with (
        patch("custom_components.mdtronix_link.account.TunnelClient", return_value=tunnel) as tunnel_cls,
        patch("custom_components.mdtronix_link.remote.voice_config.AlexaVoiceConfig.set_authorized", AsyncMock()),
        patch(
            "custom_components.mdtronix_link.remote.voice_config.AlexaVoiceConfig.async_disable_proactive_mode",
            AsyncMock(),
        ),
        patch("custom_components.mdtronix_link.remote.voice_config.GoogleVoiceConfig.async_schedule_google_sync_all"),
        patch("custom_components.mdtronix_link.device.DeviceLink", FakeClient),
    ):
        yield tunnel_cls


def _legacy_cloud(hass: HomeAssistant) -> MockConfigEntry:
    old = MockConfigEntry(
        domain="mdtronix_cloud", data=CLOUD_DATA, options=CLOUD_OPTIONS, unique_id="home", title="https://home.invalid"
    )
    old.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=old.entry_id, identifiers={("mdtronix_cloud", old.entry_id)}, name=old.title
    )
    er.async_get(hass).async_get_or_create(
        "binary_sensor",
        "mdtronix_cloud",
        f"{old.entry_id}_remote_access",
        config_entry=old,
        device_id=device.id,
        suggested_object_id="home_remote_access",
    )
    # A repair the old integration left behind.
    ir.async_create_issue(
        hass, "mdtronix_cloud", "trusted_proxies_missing", is_fixable=False, severity=ir.IssueSeverity.WARNING,
        translation_key="trusted_proxies_missing",
    )
    return old


def _legacy_nivas(hass: HomeAssistant) -> MockConfigEntry:
    old = MockConfigEntry(
        domain="mdtronix_nivas", data=NIVAS_DATA, options={CONF_TANK_LITRES: 1000}, unique_id=SERIAL, title="FloX 7AF23C"
    )
    old.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=old.entry_id, identifiers={("mdtronix_nivas", SERIAL)}, name="FloX 7AF23C"
    )
    kitchen = ar.async_get(hass).async_create("Terrace")
    registered = er.async_get(hass).async_get_or_create(
        "sensor", "mdtronix_nivas", f"{SERIAL}_level", config_entry=old, device_id=device.id,
        suggested_object_id="overhead_tank_level",
    )
    er.async_get(hass).async_update_entity(registered.entity_id, area_id=kitchen.id, name="Overhead tank")
    return old


async def test_takes_over_cloud_and_nivas_entries(hass: HomeAssistant, no_network):
    cloud = _legacy_cloud(hass)
    nivas = _legacy_nivas(hass)

    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()

    # The legacy entries are gone, with their repair issues.
    assert hass.config_entries.async_get_entry(cloud.entry_id) is None
    assert hass.config_entries.async_get_entry(nivas.entry_id) is None
    assert ir.async_get(hass).async_get_issue("mdtronix_cloud", "trusted_proxies_missing") is None
    assert ir.async_get(hass).async_get_issue("homeassistant", "integration_not_found.mdtronix_cloud") is None

    entries = {e.data[CONF_ENTRY_TYPE]: e for e in hass.config_entries.async_entries(DOMAIN)}
    account, flox = entries[ENTRY_TYPE_ACCOUNT], entries[ENTRY_TYPE_DEVICE]
    assert account.state is ConfigEntryState.LOADED and flox.state is ConfigEntryState.LOADED

    # Same token and options: same public address, no sign-in, voice settings kept.
    assert account.data[CONF_TUNNEL_TOKEN] == "token"
    assert account.unique_id == "home" and account.title == "https://home.invalid"
    assert account.options == CLOUD_OPTIONS
    assert CONF_MIGRATED_FROM not in account.data
    assert no_network.call_args.kwargs["token"] == "token"

    assert flox.data[CONF_DEVICE_TYPE] == "wtlc" and flox.data[CONF_KEY] == KEY
    assert flox.options == {CONF_TANK_LITRES: 1000}
    assert CONF_MIGRATED_FROM not in flox.data

    entities = er.async_get(hass)
    devices = dr.async_get(hass)
    # The account's entity keeps its entity id, under the new integration and entry.
    remote = entities.async_get("binary_sensor.home_remote_access")
    assert remote.platform == DOMAIN and remote.config_entry_id == account.entry_id
    assert remote.unique_id == f"{account.entry_id}_remote_access"
    assert hass.states.get("binary_sensor.home_remote_access") is not None
    assert devices.async_get(remote.device_id).identifiers == {(DOMAIN, account.entry_id)}

    # The FloX's entity keeps its custom entity id, name and area.
    level = entities.async_get("sensor.overhead_tank_level")
    assert level.platform == DOMAIN and level.config_entry_id == flox.entry_id
    assert level.name == "Overhead tank" and level.area_id is not None
    assert hass.states.get("sensor.overhead_tank_level") is not None
    (device,) = dr.async_entries_for_config_entry(devices, flox.entry_id)
    assert device.identifiers == {(DOMAIN, SERIAL)}
    # No second copies.
    assert len(er.async_entries_for_config_entry(entities, flox.entry_id)) == len(
        {e.entity_id for e in er.async_entries_for_config_entry(entities, flox.entry_id)}
    )
    assert not [e for e in entities.entities.values() if e.platform in ("mdtronix_cloud", "mdtronix_nivas")]


async def test_a_second_start_changes_nothing(hass: HomeAssistant, no_network):
    _legacy_cloud(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    (account,) = hass.config_entries.async_entries(DOMAIN)
    assert await hass.config_entries.async_reload(account.entry_id)
    await hass.async_block_till_done()
    assert hass.config_entries.async_entries(DOMAIN) == [account]
    assert account.state is ConfigEntryState.LOADED


async def test_cloud_entry_when_link_already_has_the_account(hass: HomeAssistant, no_network):
    """MDtronix Link was set up by hand and the old entry is still there: the old one is just removed."""
    existing = MockConfigEntry(
        domain=DOMAIN, data={**CLOUD_DATA, CONF_ENTRY_TYPE: ENTRY_TYPE_ACCOUNT}, unique_id="home", title="https://home.invalid"
    )
    existing.add_to_hass(hass)
    cloud = _legacy_cloud(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    assert hass.config_entries.async_get_entry(cloud.entry_id) is None
    assert hass.config_entries.async_entries(DOMAIN) == [existing]


async def test_entry_without_a_type_is_an_account(hass: HomeAssistant, no_network):
    """An entry copied by hand from MDtronix Cloud (no entry_type) still runs the tunnel."""
    entry = MockConfigEntry(domain=DOMAIN, data=CLOUD_DATA, unique_id="home")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("binary_sensor.home_invalid_remote_access") is not None or any(
        s.entity_id.endswith("_remote_access") for s in hass.states.async_all("binary_sensor")
    )
