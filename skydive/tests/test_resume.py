import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import cu_duplex as engine


class ResumeTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(engine.cu_state, "TASKS_DIR", self.folder))
        self.runner = engine.FullDuplexRunner({"computer_use_enabled":True,"http":None}, {})
        self.hud = AsyncMock()
        self.enterContext(patch.object(engine.computer_use, "ControlHud", return_value=self.hud))
        self.enterContext(patch.object(engine.computer_use, "check_status", AsyncMock(return_value={})))
        self.enterContext(patch.object(engine.computer_use, "observe_focus", AsyncMock(return_value={})))
        self.execute = self.enterContext(patch.object(engine.computer_use, "execute_action",AsyncMock(return_value={"ok":True})))
        self.enterContext(patch.object(engine.cu_supervisor,"supervise_task",AsyncMock(return_value=None)))
        self.paused = asyncio.Event()
        self.phases = []
        self.starts = []
        self.frames = []
        self.closed = asyncio.Event()
        self.client = self.enterContext(patch.object(aiohttp, "ClientSession"))
        self.client.side_effect = self.connect
        self.enterContext(patch.object(engine.computer_use, "ModeScreenStream", side_effect=self.capture))

    def capture(self, *args):
        async def read():
            await asyncio.sleep(.01)
            return {"type":"frame", "data":"YQ==" if len(self.starts)==1 else "Yg=="}
        return SimpleNamespace(read_event=read, fps=6, close=AsyncMock())

    def connect(self, **kw):
        session = MagicMock()
        session.__aenter__.return_value = MagicMock()
        ws = MagicMock(closed=False)
        session.__aenter__.return_value.ws_connect.return_value.__aenter__.return_value = ws
        sent = asyncio.Event()
        async def send(msg):
            if msg["type"] == "start_task":
                self.starts.append(msg)
            elif msg["type"] == "stop_task":
                self.closed.set()
        async def binary(data):
            self.frames.append(data[12:])
            sent.set()
        async def messages():
            await sent.wait()
            def msg(**kw):
                return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(kw))
            if len(self.starts)==1:
                yield msg(type="action",action="need_human",summary="请登录")
                await asyncio.Future()
            else:
                yield msg(type="action",action="wait",goal_version=2)
                self.assertNotIn("human_resumed", self.phases)
                yield msg(type="action",action="click",goal_version=1,x=5,y=10)
                yield msg(type="action",action="click",goal_version=2,x=55,y=60)
                yield msg(type="task.done",summary="完成")
        ws.send_json,ws.send_bytes,ws.__aiter__.side_effect=send,binary,messages
        return session

    async def event(self, data):
        self.phases.append(data["phase"])
        if data["phase"]=="need_human":
            self.paused.set()

    async def pause(self):
        self.runner.start("整理文档", "self_hosted", self.event,server_url="ws://127.0.0.1:9999")
        await asyncio.wait_for(self.paused.wait(),2)
        await asyncio.wait_for(self.closed.wait(),2)
        self.assertNotIn("human_resumed",self.phases)

    async def test_resume_new_socket(self):
        await self.pause()
        self.assertTrue(self.runner.resume())
        self.assertFalse(self.runner.resume())
        await asyncio.wait_for(self.runner._task,2)
        self.assertEqual(self.phases[-1],"done")
        self.assertEqual(self.frames[:2],[b"a",b"b"])
        self.assertEqual([s["goal_version"] for s in self.starts],[1,2])
        self.assertEqual(self.starts[0]["task_id"],self.starts[1]["task_id"])
        self.assertIn("恢复执行",self.starts[1]["goal"])
        self.assertLess(self.phases.index("human_resuming"),self.phases.index("human_resumed"))
        self.execute.assert_awaited_once()
        self.assertEqual(self.execute.await_args.args[0]["x"],55)
        rec=engine.cu_state.load_task(self.starts[0]["task_id"])
        self.assertEqual([e["event"] for e in rec["handoff_log"]],
                         ["need_human","resume_requested","fresh_frame_sent","first_reply"])

    async def test_stop_while_paused(self):
        await self.pause()
        self.runner.stop("ESC")
        await asyncio.gather(self.runner._task,return_exceptions=True)
        self.assertFalse(self.runner.resume())
        self.assertEqual(len(self.starts),1)
        self.execute.assert_not_awaited()
