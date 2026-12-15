"""Constants for MDtronix Link."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "mdtronix_link"
MANUFACTURER: Final = "MDtronix"

# The integrations MDtronix Link replaces. Their config entries are taken over on first start (migrate.py).
LEGACY_CLOUD_DOMAIN: Final = "mdtronix_cloud"
LEGACY_NIVAS_DOMAIN: Final = "mdtronix_nivas"

# Every config entry says what it is. An entry without it is an account: the only kind before devices came in.
CONF_ENTRY_TYPE: Final = "entry_type"
ENTRY_TYPE_ACCOUNT: Final = "account"
ENTRY_TYPE_DEVICE: Final = "device"
# Set on an entry made from a legacy one until its devices and entities have been moved over.
CONF_MIGRATED_FROM: Final = "migrated_from"
CONF_MIGRATED_DOMAIN: Final = "migrated_domain"

# ---- MDtronix account: remote access and voice ----

# Relay origin. HA's own login (POST /v1/ha/login) and the tunnel live here.
RELAY_URL: Final = "https://relay.mdtronix.online"

# Alexa Event Gateway for proactive state reporting (ChangeReport), matching the skill's Europe/India
# Smart Home endpoint region. The relay hands out the access token; see remote/voice_config.py.
ALEXA_EVENT_GATEWAY: Final = "https://api.eu.amazonalexa.com/v3/events"

CONF_TUNNEL_TOKEN: Final = "tunnel_token"
CONF_TUNNEL_URL: Final = "tunnel_url"
CONF_SUBDOMAIN: Final = "subdomain"
CONF_REMOTE_URL: Final = "remote_url"

# Used when HA's own port can't be read from the running instance.
DEFAULT_LOCAL_PORT: Final = 8123

# Options: the devices Google Home and Alexa may control, chosen separately for each platform.
# Nothing is exposed until the owner picks some.
CONF_EXPOSED_GOOGLE: Final = "exposed_google"
CONF_EXPOSED_ALEXA: Final = "exposed_alexa"
# Before the per-platform choice, one list applied to both platforms. It is still read, so existing homes keep it.
CONF_EXPOSED_ENTITIES: Final = "exposed_entities"
# Options: the 4-8 digit PIN that unlocks locks and disarms alarms by voice. Empty means those are refused.
CONF_VOICE_PIN: Final = "voice_pin"

# ---- MDtronix devices on the home network ----

CONF_DEVICE_TYPE: Final = "device_type"
CONF_KEY: Final = "key"
CONF_SERIAL: Final = "serial"

# Every MDtronix device announces itself over mDNS as _mdtronix._tcp with these TXT keys.
TXT_SERIAL: Final = "sn"
TXT_TYPE: Final = "type"
TXT_FIRMWARE: Final = "fw"
TXT_HARDWARE: Final = "hw"
TXT_PROTOCOL: Final = "proto"
