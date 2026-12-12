"""Tunnel client. Keeps Home Assistant connected to the MDtronix relay and forwards requests to HA's local HTTP server.

Protocol: docs/remote-access/PROTOCOL.md, section 2. This module imports nothing from Home Assistant,
so it can be tested without an HA install.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import struct
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
OP_TEXT = 0x01
OP_BINARY = 0x02
MAX_STREAMS = 64
# The relay pings every 30 seconds. Going longer than this without a ping means the link is dead.
PING_TIMEOUT_S = 90
RESPONSE_CHUNK = 64 * 1024
BACKOFF_MIN_S = 1.0
BACKOFF_MAX_S = 60.0
STABLE_AFTER_S = 300.0
# Voice fulfillment (PROTOCOL.md section 2.5). Replies larger than this are refused by the relay too.
MAX_VOICE_REPLY_BYTES = 256 * 1024
CAP_VOICE = "voice"
# Stated by the relay in "ready": it can pass on a body Home Assistant compressed without compressing it again.
CAP_CONTENT_ENCODING = "content_encoding"

# Cloudflare closes a WebSocket with 1009 when it receives a message over 32 MiB, and that can't be raised. One
# proxied message crosses the tunnel as one binary frame, so a frame over this would drop the whole tunnel and every
# stream on it, not just the stream that sent it. aiohttp's own default of 4 MiB is far too small for Home Assistant.
CF_MAX_MESSAGE_BYTES = 32 * 1024 * 1024
# The 4-byte stream id and the opcode byte in front of a proxied message.
WS_FRAME_OVERHEAD = 5
# The largest message Home Assistant may send through the tunnel, however high the relay sets its limit.
MAX_WS_MESSAGE_CEILING = CF_MAX_MESSAGE_BYTES - WS_FRAME_OVERHEAD
# Used when the relay doesn't state its limit in "ready". The relay's MAX_WS_MESSAGE_BYTES sets the real value.
DEFAULT_WS_MESSAGE_BYTES = 24 * 1024 * 1024
# Frames from the relay: the most a browser can send through Cloudflare, plus the overhead. aiohttp refuses a message
# of exactly max_msg_size, hence the extra byte.
MAX_TUNNEL_FRAME_BYTES = CF_MAX_MESSAGE_BYTES + WS_FRAME_OVERHEAD + 1

# A voice handler takes (platform, JSON body) and returns (HTTP-style status, JSON body).
VoiceHandler = Callable[[str, str], Awaitable[tuple[int, str]]]

# Close codes the relay sends. 4001 means the token was revoked or replaced, so reconnecting would
# only fight whichever connection replaced this one.
CLOSE_REVOKED = 4001

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
}
# Headers aiohttp sets itself, or that only apply to the tunnel's own WebSocket.
REQUEST_DROP = HOP_BY_HOP | {
    "host",
    "content-length",
    # The browser's value never reaches Home Assistant. _proxy_request picks the encoding itself.
    "accept-encoding",
    "sec-websocket-key",
    "sec-websocket-version",
    "sec-websocket-extensions",
}
# Response headers that no longer describe the body once it has been decoded.
RESPONSE_DROP = HOP_BY_HOP | {"content-encoding", "content-length"}
# The same for a body passed on as Home Assistant compressed it. The relay streams it, so the length still goes.
RESPONSE_DROP_ENCODED = HOP_BY_HOP | {"content-length"}


class TunnelRevoked(Exception):
    """The relay rejected or closed this token for good. Stop reconnecting."""


@dataclass
class _Stream:
    queue: asyncio.Queue[bytes | None] | None = None
    ws: aiohttp.ClientWebSocketResponse | None = None
    task: asyncio.Task[None] | None = None
    handled: set[asyncio.Task[None]] = field(default_factory=set)
    # Largest WebSocket message sent to Home Assistant, reported if it answers with 1009.
    largest_sent: int = 0


def encode_data(stream_id: int, payload: bytes) -> bytes:
    return struct.pack(">I", stream_id) + payload


def decode_data(frame: bytes) -> tuple[int, bytes]:
    (stream_id,) = struct.unpack(">I", frame[:4])
    return stream_id, frame[4:]


def _ws_message_limit(advertised: Any) -> int:
    """The relay's limit for one proxied message, never past what Cloudflare accepts. Older relays don't state one."""
    if isinstance(advertised, int) and advertised > 0:
        return min(advertised, MAX_WS_MESSAGE_CEILING)
    return DEFAULT_WS_MESSAGE_BYTES


def _wire_close_code(code: int) -> int:
    """A close code that can be sent. 1005, 1006 and 1015 describe a close with no frame, so none can be put in one."""
    if code == 1005:
        return 1000
    return 1011 if code in (1004, 1006, 1015) or not 1000 <= code <= 4999 else code


def _forward_request_headers(headers: dict[str, Any]) -> dict[str, str | list[str]]:
    out: dict[str, str | list[str]] = {}
    for name, value in headers.items():
        key = name.lower()
        if key in REQUEST_DROP:
            continue
        out[key] = value
    # Home Assistant builds absolute URLs, such as its OAuth discovery for MCP clients, from the raw Host header.
    # The relay names the public host in X-Forwarded-Host, so send that as Host, or those URLs point at 127.0.0.1.
    forwarded_host = out.get("x-forwarded-host")
    if isinstance(forwarded_host, list):
        forwarded_host = forwarded_host[0] if forwarded_host else None
    if forwarded_host:
        out["host"] = forwarded_host
    return out


def _accepts_gzip(headers: dict[str, Any]) -> bool:
    return "gzip" in str(headers.get("accept-encoding", "")).lower()


def _response_headers(headers: Any, *, encoded: bool = False) -> dict[str, str | list[str]]:
    drop = RESPONSE_DROP_ENCODED if encoded else RESPONSE_DROP
    out: dict[str, str | list[str]] = {}
    for name in headers.keys():
        key = name.lower()
        if key in drop:
            continue
        values = headers.getall(name)
        out[key] = values[0] if len(values) == 1 else list(values)
    return out


class TunnelClient:
    """One outbound tunnel to the relay, reconnected with backoff for as long as it runs."""

    def __init__(
        self,
        *,
        tunnel_url: str,
        token: str,
        local_base: str,
        session: aiohttp.ClientSession,
        ha_version: str = "",
        client_version: str = "0.1.0",
        on_revoked: Callable[[], Awaitable[None]] | None = None,
        on_inactive: Callable[[], Awaitable[None]] | None = None,
        on_state_change: Callable[[bool], None] | None = None,
        on_voice: VoiceHandler | None = None,
    ) -> None:
        self._tunnel_url = tunnel_url
        self._token = token
        self._local_base = local_base.rstrip("/")
        self._session = session
        self._ha_version = ha_version
        self._client_version = client_version
        self._on_revoked = on_revoked
        self._on_inactive = on_inactive
        self._on_state_change = on_state_change
        self._on_voice = on_voice
        self._ha: aiohttp.ClientWebSocketResponse | None = None
        self._streams: dict[int, _Stream] = {}
        self._voice_tasks: set[asyncio.Task[None]] = set()
        self._ws_message_limit = DEFAULT_WS_MESSAGE_BYTES
        self._relay_passes_encoding = False
        self._closing = False
        self._connected = asyncio.Event()

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    def _set_connected(self, value: bool) -> None:
        if value:
            self._connected.set()
        else:
            self._connected.clear()
        if self._on_state_change:
            self._on_state_change(value)

    async def run(self) -> None:
        """Keeps the tunnel up until close() is called or the token is revoked."""
        backoff = BACKOFF_MIN_S
        loop = asyncio.get_running_loop()
        while not self._closing:
            started = loop.time()
            try:
                await self._serve()
            except TunnelRevoked:
                _LOGGER.warning("MDtronix Cloud tunnel token was revoked; re-link to reconnect")
                if self._on_revoked:
                    await self._on_revoked()
                return
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
                _LOGGER.debug("tunnel dropped: %s", err)
            finally:
                self._set_connected(False)
            if self._closing:
                return
            if loop.time() - started > STABLE_AFTER_S:
                backoff = BACKOFF_MIN_S
            delay = backoff * random.uniform(0.8, 1.2)
            backoff = min(backoff * 2, BACKOFF_MAX_S)
            await asyncio.sleep(delay)

    async def close(self) -> None:
        self._closing = True
        if self._ha is not None:
            await self._ha.close()
        for stream in list(self._streams.values()):
            if stream.task:
                stream.task.cancel()
        self._streams.clear()
        for task in list(self._voice_tasks):
            task.cancel()

    # Connection ------------------------------------------------------------

    async def _serve(self) -> None:
        try:
            ws = await self._session.ws_connect(
                self._tunnel_url,
                headers={"Authorization": f"Bearer {self._token}", "X-MDT-Protocol": str(PROTOCOL_VERSION)},
                heartbeat=None,
                autoclose=False,
                max_msg_size=MAX_TUNNEL_FRAME_BYTES,
            )
        except aiohttp.WSServerHandshakeError as err:
            if err.status == 401:
                raise TunnelRevoked from err
            if err.status == 403 and self._on_inactive:
                # Subscription inactive. Keep retrying with backoff, so the tunnel comes back when access does.
                await self._on_inactive()
            raise

        self._ha = ws
        try:
            await ws.send_str(
                json.dumps(
                    {
                        "t": "hello",
                        "v": PROTOCOL_VERSION,
                        "ha_version": self._ha_version,
                        "client_version": self._client_version,
                        # Tells the relay which optional features this client answers.
                        "caps": [CAP_VOICE] if self._on_voice else [],
                    }
                )
            )
            self._set_connected(True)
            await self._receive_loop(ws)
        finally:
            self._ha = None
            await self._reset_streams("tunnel closed")
            if not ws.closed:
                await ws.close()
            if ws.close_code == CLOSE_REVOKED:
                raise TunnelRevoked

    async def _receive_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while True:
            msg = await asyncio.wait_for(ws.receive(), timeout=PING_TIMEOUT_S)
            if msg.type == aiohttp.WSMsgType.TEXT:
                await self._on_control(json.loads(msg.data))
            elif msg.type == aiohttp.WSMsgType.BINARY:
                self._on_data(msg.data)
            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                if msg.type == aiohttp.WSMsgType.CLOSE and msg.data == aiohttp.WSCloseCode.MESSAGE_TOO_BIG:
                    _LOGGER.warning(
                        "Tunnel closed with 1009 (hop: tunnel client to relay, limit %s bytes): %s",
                        CF_MAX_MESSAGE_BYTES,
                        msg.extra or "no reason given",
                    )
                return
            elif msg.type == aiohttp.WSMsgType.ERROR:
                if ws.close_code == aiohttp.WSCloseCode.MESSAGE_TOO_BIG:
                    _LOGGER.warning("Tunnel closed with 1009 (hop: relay to tunnel client): %s", msg.data)
                # msg.data, not ws.exception(): aiohttp leaves that empty for a protocol error like this one.
                raise aiohttp.ClientError(str(msg.data))

    async def _send_text(self, obj: dict[str, Any]) -> None:
        if self._ha is not None and not self._ha.closed:
            await self._ha.send_str(json.dumps(obj))

    async def _send_bytes(self, data: bytes) -> None:
        if self._ha is not None and not self._ha.closed:
            await self._ha.send_bytes(data)

    # Control and data ------------------------------------------------------

    async def _on_control(self, msg: dict[str, Any]) -> None:
        kind = msg.get("t")
        if kind == "ready":
            self._ws_message_limit = _ws_message_limit(msg.get("max_ws_message_bytes"))
            self._relay_passes_encoding = CAP_CONTENT_ENCODING in (msg.get("caps") or [])
            _LOGGER.debug(
                "tunnel ready, max streams %s, max message %s bytes", msg.get("max_streams"), self._ws_message_limit
            )
        elif kind == "ping":
            await self._send_text({"t": "pong"})
        elif kind == "pong":
            return
        elif kind == "req":
            await self._start_request(msg)
        elif kind == "ws_open":
            await self._start_websocket(msg)
        elif kind == "voice":
            self._start_voice(msg)
        elif kind == "end":
            stream = self._streams.get(msg["id"])
            if stream and stream.queue is not None:
                await stream.queue.put(None)
        elif kind == "ws_close":
            stream = self._streams.pop(msg["id"], None)
            if stream and stream.ws is not None and not stream.ws.closed:
                await stream.ws.close(
                    code=_wire_close_code(msg.get("code", 1000)), message=msg.get("reason", "").encode()
                )
        elif kind == "reset":
            stream = self._streams.pop(msg["id"], None)
            if stream and stream.task:
                stream.task.cancel()
            if stream and stream.ws is not None and not stream.ws.closed:
                await stream.ws.close(code=1011)

    def _on_data(self, frame: bytes) -> None:
        stream_id, payload = decode_data(frame)
        stream = self._streams.get(stream_id)
        if stream is None:
            return
        if stream.queue is not None:
            stream.queue.put_nowait(payload)
            return
        if stream.ws is not None and payload:
            opcode, data = payload[0], payload[1:]
            stream.largest_sent = max(stream.largest_sent, len(data))
            if opcode == OP_TEXT:
                asyncio.ensure_future(stream.ws.send_str(data.decode("utf-8", "replace")))
            elif opcode == OP_BINARY:
                asyncio.ensure_future(stream.ws.send_bytes(data))

    async def _reset_streams(self, reason: str) -> None:
        for stream_id, stream in list(self._streams.items()):
            if stream.task:
                stream.task.cancel()
            if stream.ws is not None and not stream.ws.closed:
                await stream.ws.close(code=1011, message=reason.encode())
            self._streams.pop(stream_id, None)

    # HTTP ------------------------------------------------------------------

    async def _start_request(self, msg: dict[str, Any]) -> None:
        stream_id = msg["id"]
        if len(self._streams) >= MAX_STREAMS:
            await self._send_text({"t": "reset", "id": stream_id, "reason": "too many streams"})
            return
        stream = _Stream(queue=asyncio.Queue())
        self._streams[stream_id] = stream
        stream.task = asyncio.create_task(self._proxy_request(stream_id, stream, msg))

    async def _proxy_request(self, stream_id: int, stream: _Stream, msg: dict[str, Any]) -> None:
        assert stream.queue is not None
        try:
            # Wait for the first body chunk, or the end marker. That decides whether the request has a body.
            first = await stream.queue.get()
            body = None if first is None else _body_from(first, stream.queue)
            query = msg.get("query") or ""
            url = f"{self._local_base}{msg['path']}" + (f"?{query}" if query else "")
            headers = _forward_request_headers(msg.get("headers", {}))
            # Home Assistant keeps its frontend gzipped. Passing those bytes on unchanged means the home's upload,
            # usually the slowest link, carries about a quarter of the data. Only gzip, the one encoding every client
            # takes, and Cloudflare converts it for any client that can't. Otherwise aiohttp's default applies and
            # the body is decoded here, as it must be for a relay that doesn't state the capability.
            keep_encoding = self._relay_passes_encoding and _accepts_gzip(msg.get("headers", {}))
            if keep_encoding:
                headers["accept-encoding"] = "gzip"
            async with self._session.request(
                msg["method"],
                url,
                headers=headers,
                data=body,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=None, sock_read=300),
                auto_decompress=not keep_encoding,
            ) as resp:
                await self._send_text(
                    {
                        "t": "res",
                        "id": stream_id,
                        "status": resp.status,
                        "headers": _response_headers(resp.headers, encoded=keep_encoding),
                    }
                )
                async for chunk in resp.content.iter_chunked(RESPONSE_CHUNK):
                    await self._send_bytes(encode_data(stream_id, chunk))
                await self._send_text({"t": "end", "id": stream_id})
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
            _LOGGER.debug("request %s to home assistant failed: %s", stream_id, err)
            await self._send_text({"t": "reset", "id": stream_id, "reason": "local request failed"})
        finally:
            self._streams.pop(stream_id, None)

    # Voice -----------------------------------------------------------------

    def _start_voice(self, msg: dict[str, Any]) -> None:
        if self._on_voice is None:
            # The relay only sends voice requests to clients that announced the capability, so this is a fault.
            _LOGGER.warning("voice request received but voice is not enabled")
            return
        # Its own task, so a slow answer doesn't hold up the tunnel's other traffic.
        task = asyncio.create_task(self._answer_voice(msg))
        self._voice_tasks.add(task)
        task.add_done_callback(self._voice_tasks.discard)

    async def _answer_voice(self, msg: dict[str, Any]) -> None:
        assert self._on_voice is not None
        voice_id = msg["id"]
        try:
            status, body = await self._on_voice(msg["platform"], msg["body"])
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - one failed request must not take the tunnel down
            _LOGGER.exception("voice request %s failed", voice_id)
            status, body = 500, json.dumps({"error": "home_error"})
        if len(body.encode("utf-8")) > MAX_VOICE_REPLY_BYTES:
            status, body = 500, json.dumps({"error": "reply_too_large"})
        await self._send_text({"t": "voice_res", "id": voice_id, "status": status, "body": body})

    # WebSocket -------------------------------------------------------------

    async def _start_websocket(self, msg: dict[str, Any]) -> None:
        stream_id = msg["id"]
        if len(self._streams) >= MAX_STREAMS:
            await self._send_text({"t": "reset", "id": stream_id, "reason": "too many streams"})
            return
        stream = _Stream()
        self._streams[stream_id] = stream
        stream.task = asyncio.create_task(self._proxy_websocket(stream_id, stream, msg))

    async def _proxy_websocket(self, stream_id: int, stream: _Stream, msg: dict[str, Any]) -> None:
        ws_base = self._local_base.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
        query = msg.get("query") or ""
        url = f"{ws_base}{msg['path']}" + (f"?{query}" if query else "")
        try:
            local = await self._session.ws_connect(
                url,
                headers=_forward_request_headers(msg.get("headers", {})),
                heartbeat=None,
                autoclose=False,
                max_msg_size=self._ws_message_limit,
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            await self._send_text({"t": "reset", "id": stream_id, "reason": "local websocket failed"})
            self._streams.pop(stream_id, None)
            return

        stream.ws = local
        await self._send_text({"t": "ws_accept", "id": stream_id, "protocol": local.protocol or ""})
        try:
            while True:
                item = await local.receive()
                if item.type == aiohttp.WSMsgType.TEXT:
                    await self._send_bytes(encode_data(stream_id, bytes([OP_TEXT]) + item.data.encode("utf-8")))
                elif item.type == aiohttp.WSMsgType.BINARY:
                    await self._send_bytes(encode_data(stream_id, bytes([OP_BINARY]) + item.data))
                else:
                    break
            code, reason = self._local_close_details(stream_id, stream, local, item)
            if item.type == aiohttp.WSMsgType.CLOSE:
                # autoclose is off, so Home Assistant is still waiting for this reply.
                await local.close()
            await self._send_text({"t": "ws_close", "id": stream_id, "code": code, "reason": reason})
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, OSError) as err:
            _LOGGER.debug("websocket %s failed: %s", stream_id, err)
            await self._send_text({"t": "ws_close", "id": stream_id, "code": 1011, "reason": "local websocket failed"})
        finally:
            self._streams.pop(stream_id, None)

    def _local_close_details(
        self, stream_id: int, stream: _Stream, local: aiohttp.ClientWebSocketResponse, item: aiohttp.WSMessage
    ) -> tuple[int, str]:
        """The close code and reason to pass on when the socket to Home Assistant ends. Logs a 1009 with its hop."""
        if item.type == aiohttp.WSMsgType.ERROR:
            code = local.close_code or 1011
            if code == aiohttp.WSCloseCode.MESSAGE_TOO_BIG:
                # aiohttp's text holds the message's size and the limit, so the browser gets them as well as the log.
                _LOGGER.warning(
                    "WebSocket stream %s closed with 1009 (hop: Home Assistant to tunnel client, limit %s bytes): %s",
                    stream_id,
                    self._ws_message_limit,
                    item.data,
                )
            return code, f"tunnel: {item.data}"[:120]
        if item.type == aiohttp.WSMsgType.CLOSE:
            if item.data == aiohttp.WSCloseCode.MESSAGE_TOO_BIG:
                _LOGGER.warning(
                    "WebSocket stream %s closed with 1009 (hop: tunnel client to Home Assistant, "
                    "largest message sent %s bytes): %s",
                    stream_id,
                    stream.largest_sent,
                    item.extra or "no reason given",
                )
            return item.data or 1000, item.extra or ""
        return local.close_code or 1000, ""


async def _body_from(first: bytes, queue: asyncio.Queue[bytes | None]) -> AsyncIterator[bytes]:
    yield first
    while True:
        chunk = await queue.get()
        if chunk is None:
            return
        yield chunk
