"""The tunnel sends the public host name as Host, so Home Assistant builds its absolute URLs (such as OAuth discovery
for MCP clients) with the public address instead of 127.0.0.1.

tunnel.py imports nothing from Home Assistant, so this needs only aiohttp.
Run from the repo root:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

import aiohttp
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "mdtronix_link" / "remote"))

from tunnel import _forward_request_headers  # noqa: E402


class ForwardHostTest(unittest.IsolatedAsyncioTestCase):
    def test_public_host_replaces_host(self) -> None:
        out = _forward_request_headers(
            {"Host": "evil.example", "X-Forwarded-Host": "abc.mdtronix.online", "X-Forwarded-Proto": "https"}
        )
        self.assertEqual(out["host"], "abc.mdtronix.online")
        self.assertEqual(out["x-forwarded-host"], "abc.mdtronix.online")

    def test_list_value_uses_first(self) -> None:
        out = _forward_request_headers({"x-forwarded-host": ["abc.mdtronix.online", "other"]})
        self.assertEqual(out["host"], "abc.mdtronix.online")

    def test_no_forwarded_host_leaves_host_out(self) -> None:
        out = _forward_request_headers({"Host": "evil.example", "Accept": "*/*"})
        self.assertNotIn("host", out)

    async def test_aiohttp_sends_the_header_as_host(self) -> None:
        seen: list[str] = []

        async def handler(request: web.Request) -> web.Response:
            seen.append(request.headers["Host"])
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        try:
            async with aiohttp.ClientSession() as session:
                headers = _forward_request_headers({"x-forwarded-host": "abc.mdtronix.online"})
                async with session.get(f"http://127.0.0.1:{port}/", headers=headers) as resp:
                    await resp.read()
        finally:
            await runner.cleanup()
        self.assertEqual(seen, ["abc.mdtronix.online"])


if __name__ == "__main__":
    unittest.main()
