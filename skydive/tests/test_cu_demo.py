from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from aiohttp import web, WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

import cu_demo
import cu_state


class DemoRoutes(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name)
        self.enterContext(patch.object(cu_state, "TASKS_DIR", state))
        app = web.Application()
        with patch.dict("os.environ", {"COMPUTER_USE_ENABLED": "0"}):
            cu_demo.register(app, None, lambda: "", state)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_page(self):
        response = await self.client.get("/cu-demo")
        self.assertIn('id="duplex-mode"', await response.text())
        legacy = await self.client.get("/web/cu-demo.html")
        self.assertEqual(await legacy.text(), await response.text())
        tasks = await self.client.get("/local/cu-demo/tasks")
        self.assertEqual(await tasks.json(), {"tasks": []})

    async def test_disabled(self):
        status = await self.client.get("/local/desktop/computer-use")
        self.assertFalse((await status.json())["enabled"])
        origin = str(self.client.make_url("/").origin())
        ws = await self.client.ws_connect("/local/cu-demo/ws", origin=origin)
        for kind in ("start", "start_duplex", "asr_start"):
            await ws.send_json({"type": kind, "goal": "test"})
            self.assertIn("COMPUTER_USE_ENABLED", (await ws.receive_json(timeout=2))["error"])
        await ws.close()

    async def test_reject_external_origins(self):
        for origin in (None, "https://example.org"):
            with self.assertRaises(WSServerHandshakeError) as error:
                await self.client.ws_connect("/local/cu-demo/ws", origin=origin)
            self.assertEqual(error.exception.status, 403)
