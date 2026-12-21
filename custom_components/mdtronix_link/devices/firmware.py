"""Firmware updates for MDtronix devices: the release catalog, and pushing a build to a device.

Kept free of Home Assistant imports, like link.py. The catalog is the same public Cloudflare Worker the
MDtronix app updates from (mdtronix-portal firmware-worker): `GET /firmware/<product>/releases` lists every
build with its version and whether it is signed, plus release notes by version; `GET
/firmware/<product>/<version>` is the build itself. A device installs it from `POST
http://<device>/api/firmware-update` (multipart, Basic auth `wtlc:<serial>`), checks its signature and that
it isn't older than the device accepts, then restarts on the new build. Settings, Wi-Fi and the Smart Nivas
key are kept.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp
from aiohttp.abc import AbstractStreamWriter
from aiohttp.payload import BytesPayload
from awesomeversion import AwesomeVersion, AwesomeVersionException

from .link import HTTP_PORT, LinkError

FIRMWARE_API_BASE = "https://mdtronix-firmware.mdtronix.workers.dev"
CATALOG_TIMEOUT = 20.0
DOWNLOAD_TIMEOUT = 120.0
# Sending ~600 KB over the home Wi-Fi and the device checking its signature.
INSTALL_TIMEOUT = 240.0
# Sent in pieces this size, so the progress follows what the device has taken (each write waits for room).
CHUNK = 4096


class FirmwareError(LinkError):
    """The catalog, the download or the install failed; the message says why, for the user."""


@dataclass
class Catalog:
    """The newest installable build, and the release notes by version."""

    latest: str | None
    notes: dict[str, dict[str, Any]] = field(default_factory=dict)


def _version(text: str) -> AwesomeVersion | None:
    try:
        version = AwesomeVersion(text)
        return version if version.valid else None
    except AwesomeVersionException:
        return None


def newest_signed(releases: list[dict[str, Any]]) -> str | None:
    """The newest signed build. Devices that can talk to Home Assistant (1.1.12+) install only signed ones."""
    best: tuple[AwesomeVersion, str] | None = None
    for release in releases:
        if not isinstance(release, dict) or not release.get("signed"):
            continue
        text = str(release.get("version") or "")
        version = _version(text)
        if version is not None and (best is None or version > best[0]):
            best = (version, text)
    return best[1] if best else None


def release_notes(notes: dict[str, dict[str, Any]], installed: str | None, latest: str) -> str | None:
    """Markdown for every version after the installed one, up to the latest, newest first."""
    low, high = _version(installed or ""), _version(latest)
    if high is None:
        return None
    sections = []
    for text, note in notes.items():
        version = _version(text)
        if version is None or version > high or (low is not None and version <= low):
            continue
        lines = [f"- {item}" for item in note.get("features") or []]
        lines += [f"- Fixed: {item}" for item in note.get("fixes") or []]
        if lines:
            sections.append((version, f"### {text}\n" + "\n".join(lines)))
    sections.sort(key=lambda s: s[0], reverse=True)
    return "\n\n".join(s[1] for s in sections) or None


async def fetch_catalog(session: aiohttp.ClientSession, product: str) -> Catalog:
    try:
        async with asyncio.timeout(CATALOG_TIMEOUT):
            async with session.get(f"{FIRMWARE_API_BASE}/firmware/{product}/releases") as resp:
                resp.raise_for_status()
                body = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise FirmwareError(f"couldn't reach the MDtronix firmware catalog: {err}") from err
    if not isinstance(body, dict) or not isinstance(body.get("releases"), list):
        raise FirmwareError("the MDtronix firmware catalog sent no releases")
    notes = body.get("notes") if isinstance(body.get("notes"), dict) else {}
    return Catalog(latest=newest_signed(body["releases"]), notes=notes)


async def download(session: aiohttp.ClientSession, product: str, version: str) -> bytes:
    try:
        async with asyncio.timeout(DOWNLOAD_TIMEOUT):
            async with session.get(f"{FIRMWARE_API_BASE}/firmware/{product}/{version}") as resp:
                resp.raise_for_status()
                data = await resp.read()
    except (aiohttp.ClientError, TimeoutError) as err:
        raise FirmwareError(f"couldn't download firmware {version}: {err}") from err
    if not data:
        raise FirmwareError(f"firmware {version} is empty")
    return data


class _ProgressPayload(BytesPayload):
    """The build, written in chunks, reporting the share sent after each (0.0 to 1.0)."""

    def __init__(self, image: bytes, progress: Callable[[float], None] | None) -> None:
        super().__init__(image, content_type="application/octet-stream")
        self._image = image
        self._progress = progress

    async def write(self, writer: AbstractStreamWriter) -> None:
        await self.write_with_length(writer, None)

    async def write_with_length(self, writer: AbstractStreamWriter, content_length: int | None) -> None:
        data = self._image if content_length is None else self._image[:content_length]
        total = len(data) or 1
        for start in range(0, len(data), CHUNK):
            await writer.write(data[start : start + CHUNK])
            if self._progress:
                self._progress(min(start + CHUNK, total) / total)


async def install(
    session: aiohttp.ClientSession,
    host: str,
    serial: str,
    image: bytes,
    *,
    progress: Callable[[float], None] | None = None,
    port: int = HTTP_PORT,
) -> None:
    """Send a build to the device. It restarts on it once this returns."""
    # The device's form parser (ESP8266WebServer) wants Content-Disposition first, then Content-Type.
    payload = _ProgressPayload(image, progress)
    payload.headers.popall("Content-Type", None)
    payload.set_content_disposition("form-data", name="firmware", filename="firmware.bin")
    payload.headers["Content-Type"] = "application/octet-stream"
    form = aiohttp.MultipartWriter("form-data")
    form.append_payload(payload)
    auth = base64.b64encode(f"wtlc:{serial}".encode()).decode()
    try:
        async with asyncio.timeout(INSTALL_TIMEOUT):
            async with session.post(
                f"http://{host}:{port}/api/firmware-update",
                data=form,
                headers={"Authorization": f"Basic {auth}"},
            ) as resp:
                if resp.status == 401:
                    raise FirmwareError("the device refused the update (wrong serial number)")
                if resp.status != 200:
                    try:
                        body = await resp.json(content_type=None)
                        reason = body.get("error") if isinstance(body, dict) else None
                    except ValueError:
                        reason = None
                    raise FirmwareError(f"the device couldn't install the update: {reason or f'HTTP {resp.status}'}")
    except (aiohttp.ClientError, TimeoutError) as err:
        raise FirmwareError(f"couldn't send the update to {host}: {err}") from err
