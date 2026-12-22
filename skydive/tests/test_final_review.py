import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import cu_duplex as engine
import cu_state
import cu_supervisor


class FinalReview(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(cu_state, "TASKS_DIR", tmp))
        self.enterContext(patch.object(engine.computer_use, "ControlHud",return_value=AsyncMock()))
        self.enterContext(patch.object(engine.computer_use, "check_status",AsyncMock(return_value={})))
        self.capture = self.enterContext(patch.object(engine.computer_use,"capture_screen_local",
            AsyncMock(return_value=("YQ==","image/jpeg"))))
        self.http = MagicMock()
        self.runner = engine.FullDuplexRunner({"http":self.http,"computer_use_enabled":True}, {})
        self.events = AsyncMock()
        self.approve = dict(decision="done", evidence="文档标题、正文和已保存状态可见", user_message="已验收")
        self.reject = dict(decision="replan", directive="打开Word写入并保存调研结果")

    async def run_task(self, manual=True):
        self.runner.start("调研项目并写Word文档","self_hosted",self.events,
                          server_url="ws://127.0.0.1:9999",require_review=manual,aliyun_key="test")
        await asyncio.wait_for(self.runner._task, 4)
        return cu_state.load_task(self.events.call_args_list[0].args[0]["task_id"])

    async def test_reject_then_approve_wire(self):
        starts,closed=[],[]
        def connect(**kw):
            session, http, ws = MagicMock(),MagicMock(),MagicMock(closed=False)
            session.__aenter__.return_value = http
            http.ws_connect.return_value.__aenter__.return_value = ws
            async def send(msg):
                if msg["type"]=="start_task":
                    starts.append(msg)
                elif msg["type"]=="stop_task":
                    closed.append(True)
            async def messages():
                data = dict(type="action",action=dict(action="done",summary="已保存")) if len(starts)==1 else dict(type="task.done",summary="好了")
                yield SimpleNamespace(type=aiohttp.WSMsgType.TEXT,data=json.dumps(data))
            ws.send_json, ws.__aiter__.side_effect=send,messages
            return session
        async def check(**kwargs):
            self.assertEqual(len(closed), len(starts))
            return ("YQ==" if len(starts)==1 else "Yg==","image/jpeg")
        self.capture.side_effect = check
        response=self.http.post.return_value.__aenter__.return_value
        response.status=200
        response.json.side_effect=[{"choices":[{"message":{"content":json.dumps(v)}}]} for v in [self.reject,self.approve]]
        with patch.object(aiohttp,"ClientSession",side_effect=connect), patch.object(engine.computer_use,"ModeScreenStream",return_value=AsyncMock(fps=6)):
            r=await self.run_task()
        self.assertEqual(r["status"],"done",r["summary"])
        self.assertEqual(r["summary"],"已验收")
        self.assertEqual([x["decision"] for x in r["review_log"]],["replan","done"])
        self.assertEqual([x["goal_version"] for x in starts],[1,2])
        self.assertIn(self.reject["directive"],starts[1]["goal"])
        self.assertEqual([c.args[0]["phase"] for c in self.events.call_args_list].count("done"),1)
        for call,frame in zip(self.http.post.call_args_list,["YQ==","Yg=="]):
            msgs=call.kwargs["json"]["messages"]
            self.assertIn("独立验收",msgs[0]["content"])
            self.assertTrue(msgs[1]["content"][-1]["image_url"]["url"].endswith(frame))

    async def test_voice_unchanged(self):
        self.runner._run_self_hosted=AsyncMock(return_value=("done","语音完成",0))
        rec=await self.run_task(False)
        self.assertEqual(rec["summary"],"语音完成")
        self.capture.assert_not_awaited()

    async def test_no_frame(self):
        self.runner._run_self_hosted=AsyncMock(return_value=("done","已完成",0))
        self.capture.return_value=("", "image/jpeg")
        rec=await self.run_task()
        self.assertEqual(rec["status"],"failed")
        self.http.post.assert_not_called()

    async def test_invalid_review(self):
        for v in [None,{},{"decision":"done"},{"decision":"done","evidence":" "},{"decision":"batch"}]:
            self.assertFalse(cu_supervisor.valid_review(v))

    async def test_bounded_rejections(self):
        self.runner._run_self_hosted=AsyncMock(return_value=("done","完成",0))
        with patch.object(cu_supervisor,"review_completion",AsyncMock(return_value=self.reject)):
            r=await self.run_task()
        self.assertEqual(r["status"],"failed")
        self.assertEqual(len(r["review_log"]),3)

    async def test_stop_during_review(self):
        self.runner._run_self_hosted=AsyncMock(return_value=("done","完成",0))
        pending=asyncio.Event()
        async def review(*a,**kw):
            pending.set()
            await asyncio.Future()
        with patch.object(cu_supervisor,"review_completion",review):
            task=asyncio.create_task(self.run_task())
            await asyncio.wait_for(pending.wait(),2)
            self.runner.stop("ESC")
            r=await task
        self.assertEqual(r["status"],"stopped")
        self.assertEqual(r["review_log"][-1]["decision"],"cancelled")
