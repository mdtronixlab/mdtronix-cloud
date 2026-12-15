"""Config flow for MDtronix Link.

Adding the integration by hand offers a choice:

- MDtronix account: email and password, POSTed straight to the relay's POST /v1/ha/login, which answers
  with the tunnel token in one round trip. The customer creates the account and waits for staff
  approval on the website first. Home Assistant never stores the password, only the email (for display
  and to pre-fill reauth) and the tunnel token. One account per Home Assistant.
- MDtronix device by IP address. Devices on the same network are normally found on their own (mDNS
  `_mdtronix._tcp`) and only need confirming.

Pairing a device tries its pairing route first, which hands out the key for 10 minutes after the device
joins Wi-Fi from a setup in the MDtronix app. After that the user types in the key the app shows.
"""

from __future__ import annotations

from collections.abc import Mapping
import logging
import re
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_EMAIL, CONF_HOST, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

try:  # Home Assistant 2025.1+
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
except ImportError:  # pragma: no cover
    from homeassistant.components.zeroconf import ZeroconfServiceInfo

from .const import (
    CONF_DEVICE_TYPE,
    CONF_ENTRY_TYPE,
    CONF_KEY,
    CONF_REMOTE_URL,
    CONF_SERIAL,
    CONF_SUBDOMAIN,
    CONF_TUNNEL_TOKEN,
    CONF_TUNNEL_URL,
    CONF_VOICE_PIN,
    DOMAIN,
    ENTRY_TYPE_ACCOUNT,
    ENTRY_TYPE_DEVICE,
    RELAY_URL,
    TXT_SERIAL,
    TXT_TYPE,
)
from .devices import get_driver
from .devices.link import CannotConnect, InvalidKey, NotPairable, fetch_device, fetch_pair_key, probe
from .helpers import entry_type, is_device_entry
from .migrate import IMPORT_DATA, IMPORT_OPTIONS, IMPORT_TITLE, IMPORT_UNIQUE_ID

_LOGGER = logging.getLogger(__name__)

CONF_REPLACE = "replace"

# Errors from POST /v1/ha/login (PROTOCOL.md 1.1) that stop the flow outright, because nothing on
# this form can fix them: the customer has to act outside Home Assistant and come back.
_ABORT_REASONS = {
    "not_approved": "not_approved",
    "account_suspended": "account_suspended",
}

# 32 hex digits; the app may show it in groups, so spaces and dashes are dropped.
_KEY_SEPARATORS = re.compile(r"[\s-]")
_KEY_FORMAT = re.compile(r"^[0-9a-f]{32}$")


def normalize_key(raw: str) -> str | None:
    key = _KEY_SEPARATORS.sub("", raw).lower()
    return key if _KEY_FORMAT.match(key) else None


def _device_title(device_type: str, serial: str) -> str:
    driver = get_driver(device_type)
    return driver.device_name(serial) if driver else f"MDtronix {serial[-6:]}"


class MDtronixLinkConfigFlow(ConfigFlow, domain=DOMAIN):
    """Links this Home Assistant to an MDtronix account, or adds an MDtronix device."""

    VERSION = 1

    def __init__(self) -> None:
        self._relink_entry_id: str | None = None
        self._offer_replace = False
        self._host: str | None = None
        self._serial: str | None = None
        self._device_type: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        if is_device_entry(config_entry):
            return DeviceOptionsFlow()
        return AccountOptionsFlow()

    @classmethod
    @callback
    def async_supports_options(cls, config_entry: ConfigEntry) -> bool:
        if is_device_entry(config_entry):
            driver = get_driver(config_entry.data.get(CONF_DEVICE_TYPE))
            return driver is not None and driver.options_schema is not None
        return True

    # ---- Choosing what to add ----

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["account", "device"])

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """An MDtronix Cloud or Smart Nivas entry being taken over (migrate.py)."""
        if import_data.get(IMPORT_UNIQUE_ID):
            await self.async_set_unique_id(import_data[IMPORT_UNIQUE_ID])
            self._abort_if_unique_id_configured()
        data = import_data[IMPORT_DATA]
        if data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_ACCOUNT and self._account_entries():
            return self.async_abort(reason="already_configured")
        return self.async_create_entry(
            title=import_data[IMPORT_TITLE], data=data, options=import_data.get(IMPORT_OPTIONS) or {}
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        if entry_type(entry) == ENTRY_TYPE_DEVICE:
            return await self._async_device_reauth(entry_data)
        # The relay revoked this home's token, so sign in again and replace it.
        self._relink_entry_id = entry.entry_id
        return await self.async_step_reauth_confirm()

    # ---- MDtronix account ----

    def _account_entries(self) -> list[ConfigEntry]:
        return [e for e in self._async_current_entries(include_ignore=False) if entry_type(e) == ENTRY_TYPE_ACCOUNT]

    async def async_step_account(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._account_entries():
            return self.async_abort(reason="account_already_configured")
        return await self._login_step(user_input, step_id="account")

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self.hass.config_entries.async_get_entry(self._relink_entry_id) if self._relink_entry_id else None
        prefill = {CONF_EMAIL: entry.data.get(CONF_EMAIL, "")} if entry else None
        return await self._login_step(user_input, step_id="reauth_confirm", prefill=prefill)

    async def _login_step(
        self,
        user_input: dict[str, Any] | None,
        *,
        step_id: str,
        prefill: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Shared by setup and reauth: one email+password form, one POST to the relay."""
        is_reauth = self._relink_entry_id is not None
        errors: dict[str, str] = {}

        if user_input is not None:
            replace = is_reauth or bool(user_input.get(CONF_REPLACE))
            try:
                session = async_get_clientsession(self.hass)
                async with session.post(
                    f"{RELAY_URL}/v1/ha/login",
                    json={"email": user_input[CONF_EMAIL], "password": user_input[CONF_PASSWORD], "replace": replace},
                ) as resp:
                    status = resp.status
                    # A Cloudflare error page (a brief outage, not the relay's own code) is not valid JSON:
                    # ValueError catches that the same way as a connection failure.
                    body: dict[str, Any] = await resp.json(content_type=None)
            except (aiohttp.ClientError, TimeoutError, ValueError):
                errors["base"] = "cannot_connect"
            else:
                if status == 200:
                    return await self._finish_account(user_input[CONF_EMAIL], body)
                error = body.get("error", "unknown")
                if error in _ABORT_REASONS:
                    return self.async_abort(reason=_ABORT_REASONS[error])
                if error == "invalid_credentials":
                    errors["base"] = "invalid_credentials"
                elif error == "instance_already_linked":
                    errors["base"] = "instance_already_linked"
                    self._offer_replace = True
                elif error == "rate_limited":
                    errors["base"] = "rate_limited"
                else:
                    errors["base"] = "cannot_connect"
            prefill = user_input

        schema: dict[Any, Any] = {
            vol.Required(CONF_EMAIL, default=(prefill or {}).get(CONF_EMAIL, "")): str,
            vol.Required(CONF_PASSWORD): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        }
        # Only offered after a conflict, and never on reauth: reauth already implies replacing this
        # home's own token, with nothing for the owner to choose.
        if self._offer_replace and not is_reauth:
            schema[vol.Optional(CONF_REPLACE, default=False)] = bool

        return self.async_show_form(step_id=step_id, data_schema=vol.Schema(schema), errors=errors)

    async def _finish_account(self, email: str, body: dict[str, Any]) -> ConfigFlowResult:
        data = {
            CONF_ENTRY_TYPE: ENTRY_TYPE_ACCOUNT,
            CONF_EMAIL: email,
            CONF_TUNNEL_TOKEN: body["tunnel_token"],
            CONF_TUNNEL_URL: body["tunnel_url"],
            CONF_SUBDOMAIN: body["subdomain"],
            CONF_REMOTE_URL: body["remote_url"],
        }

        if self._relink_entry_id is not None:
            entry = self.hass.config_entries.async_get_entry(self._relink_entry_id)
            if entry is None:
                return self.async_abort(reason="reauth_failed")
            self.hass.config_entries.async_update_entry(entry, data=data)
            await self.hass.config_entries.async_reload(entry.entry_id)
            return self.async_abort(reason="reauth_successful")

        await self.async_set_unique_id(body["subdomain"])
        # Save a freshly issued token into an existing entry for this subdomain before aborting, so it
        # doesn't keep the token the relay just revoked.
        self._abort_if_unique_id_configured(updates=data)
        return self.async_create_entry(title=body["remote_url"], data=data)

    # ---- MDtronix devices ----

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        """A device announced itself on the network."""
        properties = discovery_info.properties
        serial = properties.get(TXT_SERIAL)
        device_type = str(properties.get(TXT_TYPE) or "").lower()
        if not serial:
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(serial)
        # A known device that moved to a new address: follow it.
        self._abort_if_unique_id_configured(updates={CONF_HOST: discovery_info.host})
        if get_driver(device_type) is None:
            return self.async_abort(reason="not_supported")
        self._host = discovery_info.host
        self._serial = serial
        self._device_type = device_type
        self.context["title_placeholders"] = {"name": _device_title(device_type, serial)}
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask before pairing with a device found on the network."""
        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                description_placeholders={
                    "name": _device_title(self._device_type or "", self._serial or ""),
                    "host": self._host or "",
                },
            )
        return await self._async_pair()

    async def async_step_device(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A device added by hand, by IP address or host name."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            try:
                info = await fetch_device(async_get_clientsession(self.hass), host)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            else:
                # The FloX's /api/device says "WTLC"; its mDNS record says "wtlc".
                device_type = str(info.get("type") or "wtlc").lower()
                if get_driver(device_type) is None:
                    return self.async_abort(reason="not_supported")
                if not info.get("nivas"):
                    return self.async_abort(reason="not_nivas")
                self._host = host
                self._serial = info["serialNumber"]
                self._device_type = device_type
                await self.async_set_unique_id(self._serial)
                self._abort_if_unique_id_configured(updates={CONF_HOST: host})
                return await self._async_pair()
        return self.async_show_form(
            step_id="device",
            data_schema=vol.Schema({vol.Required(CONF_HOST): str}),
            errors=errors,
        )

    def _device_data(self, key: str) -> dict[str, Any]:
        return {
            CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
            CONF_DEVICE_TYPE: self._device_type,
            CONF_HOST: self._host,
            CONF_SERIAL: self._serial,
            CONF_KEY: key,
        }

    async def _async_pair(self) -> ConfigFlowResult:
        """Get the key from the device if it still offers it, else ask for it."""
        assert self._host and self._serial and self._device_type
        try:
            key = await fetch_pair_key(async_get_clientsession(self.hass), self._host)
        except NotPairable:
            return self.async_abort(reason="not_nivas")
        except CannotConnect:
            return self.async_abort(reason="cannot_connect")
        if key is None:
            return await self.async_step_key()
        return self.async_create_entry(
            title=_device_title(self._device_type, self._serial), data=self._device_data(key)
        )

    async def async_step_key(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The pairing window has closed: the user enters the key from the app."""
        errors: dict[str, str] = {}
        name = _device_title(self._device_type or "", self._serial or "")
        if user_input is not None:
            key = normalize_key(user_input[CONF_KEY])
            if key is None:
                errors[CONF_KEY] = "invalid_key_format"
            else:
                try:
                    await probe(async_get_clientsession(self.hass), self._host or "", key)
                except InvalidKey:
                    errors[CONF_KEY] = "invalid_key"
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                else:
                    if self.source == "reauth":
                        return self.async_update_reload_and_abort(
                            self._get_reauth_entry(), data_updates={CONF_KEY: key}
                        )
                    return self.async_create_entry(title=name, data=self._device_data(key))
        return self.async_show_form(
            step_id="key",
            data_schema=vol.Schema({vol.Required(CONF_KEY): str}),
            errors=errors,
            description_placeholders={"name": name},
        )

    async def _async_device_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """The device refused its key: it was set up again in the app, or factory reset."""
        self._host = entry_data[CONF_HOST]
        self._serial = entry_data[CONF_SERIAL]
        self._device_type = entry_data.get(CONF_DEVICE_TYPE)
        try:
            key = await fetch_pair_key(async_get_clientsession(self.hass), self._host)
        except (CannotConnect, NotPairable):
            key = None
        if key is not None:
            return self.async_update_reload_and_abort(self._get_reauth_entry(), data_updates={CONF_KEY: key})
        return await self.async_step_key()


class AccountOptionsFlow(OptionsFlow):
    """Sets the PIN for locks and alarms. The devices are chosen on the MDtronix Voice page (remote/voice_panel.py)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self.config_entry
        if user_input is not None:
            pin = user_input.get(CONF_VOICE_PIN)
            if pin is None:
                # The field was left out of the form, so keep the PIN that is already set.
                pin = entry.options.get(CONF_VOICE_PIN, "")
            pin = pin.strip()
            if pin and not (pin.isdigit() and 4 <= len(pin) <= 8):
                errors[CONF_VOICE_PIN] = "invalid_pin"
            else:
                # Saved options replace the old ones, so carry over the device lists.
                return self.async_create_entry(data={**entry.options, CONF_VOICE_PIN: pin})

        schema = vol.Schema(
            {vol.Optional(CONF_VOICE_PIN): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))}
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)


class DeviceOptionsFlow(OptionsFlow):
    """The device's own options, as its driver lists them (a FloX's tank size)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        driver = get_driver(self.config_entry.data.get(CONF_DEVICE_TYPE))
        if driver is None or driver.options_schema is None:
            return self.async_abort(reason="no_options")
        if user_input is not None:
            return self.async_create_entry(data={**self.config_entry.options, **user_input})
        return self.async_show_form(
            step_id="device_options",
            data_schema=driver.options_schema(self.config_entry.options),
            description_placeholders={"model": driver.model},
        )

    async def async_step_device_options(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_init(user_input)
