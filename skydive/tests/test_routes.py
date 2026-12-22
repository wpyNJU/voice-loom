"""Run the Skydive voice protocol without a real microphone or network."""
import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aiohttp import web
import cu_demo as routes
import cu_state


def frame(**data):
    return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(data))


class VoiceRoutes(IsolatedAsyncioTestCase):
    def test_assets(self):
        root = Path(routes.__file__).resolve().parent
        self.assertEqual(cu_state.TASKS_DIR, root.parent / "state" / "cu_tasks")
        page = (routes.WEB_DIR / "cu-demo.html").read_text()
        for marker in ("btn-voice-steer", "asr_start", "/live-pcm.js", "/local/cu-demo/ws"):
            self.assertIn(marker, page)
        for src in (routes.computer_use.CAP_SRC, routes.computer_use.HUD_SRC,
                    routes.computer_use.SWIFT_SRC, root / "native/loom_mic.swift"):
            self.assertTrue(src.is_file(), src)

    async def test_voice_stream(self):
        client, upstream = MagicMock(closed=False), MagicMock(closed=False)
        for ws in (client, upstream):
            ws.send_json = AsyncMock()
            ws.close = AsyncMock()
        client.prepare = AsyncMock()
        got_text = asyncio.Event()
        async def notify(event):
            if event.get("type") == "asr_test_result":
                got_text.set()
        client.send_json.side_effect = notify
        async def inputs():
            yield frame(type="asr_start", browser_mic=True, test_only=True)
            yield frame(type="audio", data="AQA=")
            await asyncio.wait_for(got_text.wait(), 1)
            yield frame(type="asr_stop")
        async def transcript():
            yield frame(type="conversation.item.input_audio_transcription.completed", transcript="测试")
            await asyncio.Event().wait()
        client.__aiter__.side_effect = inputs
        upstream.__aiter__.side_effect = transcript
        app = web.Application()
        app["http"] = SimpleNamespace(ws_connect=AsyncMock(return_value=upstream))
        routes.register(app, None, lambda: "test", Path("."))
        app["computer_use_enabled"] = True
        handler = next(r.handler for r in app.router.routes()
                       if r.method == "GET" and r.resource.canonical == "/local/cu-demo/ws")
        cascade = SimpleNamespace(DOUBAO_URL="mock", _doubao_session_cfg=lambda _: {},
                                  _wait_session_created=AsyncMock())
        with patch.dict(sys.modules, {"cascade_peer": cascade}), \
             patch.object(web, "WebSocketResponse", return_value=client):
            await handler(SimpleNamespace(remote="127.0.0.1", url=SimpleNamespace(host="localhost"),
                                          headers={"Origin":"http://localhost"}, scheme="http", host="localhost"))
        upstream.send_json.assert_any_await({"type":"input_audio_buffer.append","audio":"AQA="})
        events = [call.args[0] for call in client.send_json.await_args_list]
        self.assertEqual([e["type"] for e in events], ["asr_ready","asr_level","asr_test_result","asr_stopped"])
        self.assertEqual(events[2]["text"], "测试")
        upstream.close.assert_awaited_once()
