"""Linking the MDtronix account: the menu, the relay login, one account per Home Assistant, and reauth."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mdtronix_link.const import (
    CONF_ENTRY_TYPE,
    CONF_SUBDOMAIN,
    CONF_TUNNEL_TOKEN,
    DOMAIN,
    ENTRY_TYPE_ACCOUNT,
    RELAY_URL,
)

LOGIN = f"{RELAY_URL}/v1/ha/login"
OK = {
    "tunnel_token": "new-token",
    "tunnel_url": "wss://relay.invalid/v1/tunnel",
    "subdomain": "home",
    "remote_url": "https://home.invalid",
}
USER = {CONF_EMAIL: "owner@example.com", CONF_PASSWORD: "secret"}


@pytest.fixture(autouse=True)
def no_setup():
    with patch("custom_components.mdtronix_link.async_setup_entry", return_value=True):
        yield


async def _account_form(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["account", "device"]
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "account"})


async def test_sign_in(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.post(LOGIN, json=OK)
    result = await _account_form(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "account"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "https://home.invalid"
    assert result["data"][CONF_ENTRY_TYPE] == ENTRY_TYPE_ACCOUNT
    assert result["data"][CONF_TUNNEL_TOKEN] == "new-token"
    assert CONF_PASSWORD not in result["data"]
    assert result["result"].unique_id == "home"


async def test_wrong_password_and_conflict(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.post(LOGIN, status=401, json={"error": "invalid_credentials"})
    result = await _account_form(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
    assert result["errors"] == {"base": "invalid_credentials"}

    aioclient_mock.clear_requests()
    aioclient_mock.post(LOGIN, status=409, json={"error": "instance_already_linked"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
    assert result["errors"] == {"base": "instance_already_linked"}
    assert "replace" in result["data_schema"].schema


async def test_not_approved_aborts(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.post(LOGIN, status=403, json={"error": "not_approved"})
    result = await _account_form(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "not_approved"


async def test_only_one_account(hass: HomeAssistant):
    MockConfigEntry(domain=DOMAIN, data={CONF_ENTRY_TYPE: ENTRY_TYPE_ACCOUNT, CONF_SUBDOMAIN: "home"}).add_to_hass(hass)
    result = await _account_form(hass)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "account_already_configured"


async def test_reauth_replaces_the_token(hass: HomeAssistant, aioclient_mock):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="home",
        data={CONF_ENTRY_TYPE: ENTRY_TYPE_ACCOUNT, CONF_SUBDOMAIN: "home", CONF_TUNNEL_TOKEN: "old", CONF_EMAIL: "owner@example.com"},
    )
    entry.add_to_hass(hass)
    aioclient_mock.post(LOGIN, json=OK)
    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    assert entry.data[CONF_TUNNEL_TOKEN] == "new-token"
    assert aioclient_mock.mock_calls[0][2]["replace"] is True
