import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch
import aiohttp
import cu_duplex as engine


class PauseTests(IsolatedAsyncioTestCase):
    def test_pause_once(self):
        guard = engine.MediaPause("暂停当前音乐播放")
        click = dict(action="click", x=130, y=913, thought="Click the pause button")
        guard.record(click, guard.classify(click))
        self.assertEqual(guard.classify(click), "block")
        self.assertEqual(guard.classify(dict(action="hotkey", keys="space")), "block")
        self.assertEqual(engine.MediaPause("暂停当前音乐播放").classify(click), "toggle")
        self.assertEqual(engine.MediaPause("打开文档").classify(click), "")

    async def test_token(self):
        stream = engine.computer_use.FastScreenStream()
        stream._proc = MagicMock(returncode=None)
        stream._proc.stdin.drain = AsyncMock()
        stream.read_event = AsyncMock(side_effect=[
            dict(type="frame", data="old"), dict(type="skip"),
            dict(type="frame", requested="other", data="old"),
            dict(type="frame", requested="abc", data="new")])
        self.assertEqual((await stream.fresh_frame("abc"))["data"], "new")
        stream._proc.stdin.write.assert_called_once_with(b"FRAME abc\n")

    async def test_duplicate_from_gateway(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(engine.cu_state, "TASKS_DIR", Path(tmp)))
        rec = engine.cu_state.create_task("暂停当前音乐播放")
        for name in ("check_status", "observe_focus"):
            self.enterContext(patch.object(engine.computer_use, name, AsyncMock(return_value={})))
        execute = self.enterContext(patch.object(engine.computer_use,"execute_action",AsyncMock(return_value={"ok":True})))
        class Stream:
            started = False
            async def start(self): return True
            async def close(self): pass
            async def read_event(self,**kw):
                await asyncio.sleep(.025)
                if self.started:
                    return dict(type="skip")
                self.started = True
                return dict(type="frame",data="YQ==")
            async def fresh_frame(self,marker):
                return dict(type="frame",data="Yg==",seq=3, requested=marker)
        self.enterContext(patch.object(engine.computer_use,"FastScreenStream",return_value=Stream()))
        client = self.enterContext(patch.object(aiohttp,"ClientSession"))
        http = MagicMock()
        client.return_value.__aenter__.return_value = http
        ws = MagicMock(closed=False,send_json=AsyncMock())
        http.ws_connect.return_value.__aenter__.return_value = ws
        queue = asyncio.Queue()
        frames = []
        async def send_bytes(data):
            frames.append(data[12:])
            queue.put_nowait(dict(type="action", action=dict(action="click",x=130,y=913,reason="Click the pause button")))
            if len(frames)==2:
                queue.put_nowait(dict(type="task.done"))
        async def messages():
            while True:
                yield SimpleNamespace(type=aiohttp.WSMsgType.TEXT,data=json.dumps(await queue.get()))
        ws.__aiter__.side_effect = messages
        ws.send_bytes = send_bytes
        runner = engine.FullDuplexRunner({"http":None,"computer_use_enabled":True},{})
        result = await asyncio.wait_for(runner._run_self_hosted(rec,"ws://127.0.0.1:9999","",2,10,AsyncMock(),AsyncMock()), 4)
        self.assertEqual(result[0], "done")
        self.assertEqual(frames[:2], [b"a",b"b"])
        self.assertEqual(rec["blocked_media_repeats"], 1)
        self.assertEqual(rec["last_fresh_frame"]["seq"],3)
        execute.assert_awaited_once()
