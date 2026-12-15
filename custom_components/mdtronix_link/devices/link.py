"""The MDtronix local protocol: how Home Assistant talks to any MDtronix device on the home network.

Kept free of Home Assistant imports so it can be tested on its own. Every device that speaks it can be
added with a driver (see devices/__init__.py), with nothing to change here. The FloX (wtlc firmware
1.1.12 or newer, src/network/NivasLink.cpp and src/network/LocalSocket.cpp) is the reference.

- Discovery: mDNS `_mdtronix._tcp`, TXT `sn` (serial), `type` (driver), `fw`, `hw`, `proto`.
- Identity: `GET http://<device>/api/device` returns at least `serialNumber`, plus `nivas: true` once the
  device has been set up for Home Assistant in the MDtronix app.
- Pairing: `POST http://<device>/api/nivas/pair` returns `{"key": "<32 hex>"}` while the device's pairing
  window is open (10 minutes after it joins Wi-Fi from a setup), 403 after that, 404 if not set up for HA.
- Live link: a WebSocket at `ws://<device>:81/`.
  1. The device sends `{"auth":"required"}`; the client answers `auth:<key>`.
  2. `{"auth":"failed"}` and a closed socket mean the key is wrong.
  3. The device then sends its state as one JSON object (a snapshot), about once a second. A snapshot is
     recognised by carrying `fw`. Other messages are objects with one top-level key, such as `{"usage": ...}`;
     a driver lists the ones it wants kept.
  4. The client sends `clock:<epoch>:<utc offset minutes>` once it has the first snapshot, and commands as
     plain text frames (`pump:on`, `start:30`). The device ignores one it can't accept; one it accepts
     shows in the next snapshot, sent at once.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import json
import logging
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

HTTP_PORT = 80
SOCKET_PORT = 81
CONNECT_TIMEOUT = 10.0
# A device sends its state every second; this long without any means the link is dead even if TCP hasn't noticed.
STALE_AFTER = 15.0
RETRY_DELAYS = (2, 5, 10, 30, 60)
SNAPSHOT_MARKER = "fw"


class LinkError(Exception):
    """Base error for talking to a device."""


class CannotConnect(LinkError):
    """The device didn't answer."""


class InvalidKey(LinkError):
    """The device refused the key."""


class NotPairable(LinkError):
    """The device isn't set up for Home Assistant in the MDtronix app."""


@dataclass
class DeviceData:
    """The latest snapshot, and the latest of each other kind of message the driver keeps."""

    state: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)


def apply_message(
    data: DeviceData,
    message: dict[str, Any],
    *,
    keep: Iterable[str] = (),
    volatile: Iterable[str] = (),
) -> bool:
    """Store one message from the device. True if anything an entity shows changed.

    keep: the one-key messages to store in data.extra (an empty or null value is stored as None).
    volatile: snapshot fields that change all the time without meaning anything changed (uptime, heap).
    """
    for kind in keep:
        if kind in message:
            data.extra[kind] = message[kind] or None
            return True
    if SNAPSHOT_MARKER in message and "auth" not in message:
        skip = set(volatile)
        changed = {k: v for k, v in message.items() if k not in skip} != {
            k: v for k, v in data.state.items() if k not in skip
        }
        data.state = message
        return changed
    return False


def _http_url(host: str, path: str, port: int = HTTP_PORT) -> str:
    return f"http://{host}:{port}{path}"


def _ws_url(host: str, port: int = SOCKET_PORT) -> str:
    return f"ws://{host}:{port}/"


async def fetch_device(session: aiohttp.ClientSession, host: str, *, port: int = HTTP_PORT) -> dict[str, Any]:
    """The device's GET /api/device: serial, firmware, and whether it's set up for Home Assistant."""
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            async with session.get(_http_url(host, "/api/device", port)) as resp:
                resp.raise_for_status()
                info = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise CannotConnect(str(err)) from err
    if not isinstance(info, dict) or not info.get("serialNumber"):
        raise CannotConnect("not an MDtronix device")
    return info


async def fetch_pair_key(session: aiohttp.ClientSession, host: str, *, port: int = HTTP_PORT) -> str | None:
    """The key from POST /api/nivas/pair, or None once the device's pairing window has closed."""
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            async with session.post(_http_url(host, "/api/nivas/pair", port)) as resp:
                if resp.status == 403:
                    return None
                if resp.status == 404:
                    raise NotPairable
                resp.raise_for_status()
                body = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise CannotConnect(str(err)) from err
    key = body.get("key") if isinstance(body, dict) else None
    if not isinstance(key, str) or len(key) != 32:
        raise CannotConnect("the device sent no key")
    return key


async def probe(session: aiohttp.ClientSession, host: str, key: str, *, port: int = SOCKET_PORT) -> dict[str, Any]:
    """Connect once with the key and return the first snapshot. Raises InvalidKey or CannotConnect."""
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            async with session.ws_connect(_ws_url(host, port)) as ws:
                async for msg in ws:
                    if msg.type is not aiohttp.WSMsgType.TEXT:
                        break
                    try:
                        payload = json.loads(msg.data)
                    except ValueError:
                        continue
                    if not isinstance(payload, dict):
                        continue
                    auth = payload.get("auth")
                    if auth == "required":
                        await ws.send_str(f"auth:{key}")
                    elif auth == "failed":
                        raise InvalidKey
                    elif SNAPSHOT_MARKER in payload:
                        return payload
    except (aiohttp.ClientError, TimeoutError, OSError) as err:
        raise CannotConnect(str(err)) from err
    raise CannotConnect("the device closed the connection")


class DeviceLink:
    """Keeps one device's live link open, reconnecting with backoff, and tells listeners about changes."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        key: str,
        *,
        port: int = SOCKET_PORT,
        keep: Iterable[str] = (),
        volatile: Iterable[str] = (),
        clock: Callable[[], tuple[int, int]] | None = None,
        on_invalid_key: Callable[[], None] | None = None,
    ) -> None:
        self._session = session
        self._host = host
        self._port = port
        self._key = key
        self._keep = tuple(keep)
        self._volatile = frozenset(volatile)
        self._clock = clock
        self._on_invalid_key = on_invalid_key
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._listeners: list[Callable[[], None]] = []
        self._connected = False
        self.data = DeviceData()

    @property
    def host(self) -> str:
        return self._host

    @property
    def connected(self) -> bool:
        """True while the link is up and the device has sent its state."""
        return self._connected

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call listener on every change. Returns a function that removes it."""
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    def _set_connected(self, connected: bool) -> None:
        if connected != self._connected:
            self._connected = connected
            self._notify()

    async def send(self, command: str) -> None:
        """Send one command. Raises LinkError if the link is down."""
        ws = self._ws
        if ws is None or ws.closed or not self._connected:
            raise LinkError("not connected")
        try:
            await ws.send_str(command)
        except (aiohttp.ClientError, ConnectionError) as err:
            raise LinkError(str(err)) from err

    async def run_forever(self) -> None:
        """Hold the link open until cancelled, or until the device refuses the key."""
        attempt = 0
        while True:
            try:
                if await self._run_once():
                    attempt = 0
            except InvalidKey:
                _LOGGER.warning("%s refused its key", self._host)
                self._set_connected(False)
                if self._on_invalid_key:
                    self._on_invalid_key()
                return
            except (aiohttp.ClientError, TimeoutError, OSError, LinkError) as err:
                _LOGGER.debug("link to %s dropped: %s", self._host, err)
            finally:
                self._ws = None
            self._set_connected(False)
            delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
            attempt += 1
            await asyncio.sleep(delay)

    async def _run_once(self) -> bool:
        """One connection, until it drops. True if the device sent its state at least once."""
        got_state = False
        async with asyncio.timeout(CONNECT_TIMEOUT):
            ws = await self._session.ws_connect(_ws_url(self._host, self._port), heartbeat=30)
        self._ws = ws
        try:
            while True:
                try:
                    async with asyncio.timeout(STALE_AFTER):
                        msg = await ws.receive()
                except TimeoutError as err:
                    raise LinkError(f"no state for {STALE_AFTER:g} s") from err
                if msg.type is not aiohttp.WSMsgType.TEXT:
                    return got_state
                try:
                    payload = json.loads(msg.data)
                except ValueError:
                    continue
                if not isinstance(payload, dict):
                    continue
                auth = payload.get("auth")
                if auth == "required":
                    await ws.send_str(f"auth:{self._key}")
                    continue
                if auth == "failed":
                    raise InvalidKey
                changed = apply_message(self.data, payload, keep=self._keep, volatile=self._volatile)
                if SNAPSHOT_MARKER in payload and not got_state:
                    got_state = True
                    await self._send_clock(ws)
                    self._connected = True
                    changed = True
                if changed:
                    self._notify()
        finally:
            await ws.close()

    async def _send_clock(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Give the device the time: it may have no clock of its own and no internet for NTP."""
        if self._clock is None:
            return
        epoch, offset_minutes = self._clock()
        await ws.send_str(f"clock:{epoch}:{offset_minutes}")
