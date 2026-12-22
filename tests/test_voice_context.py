import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import cu_duplex as engine
import cu_state as state
import cu_supervisor as slow


class VoiceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(state, "TASKS_DIR", Path(tmp.name)))
        self.hud = AsyncMock()
        self.enterContext(patch.object(engine.computer_use, "ControlHud", return_value=self.hud))
        self.execute = self.enterContext(patch.object(engine.computer_use, "execute_action", AsyncMock(return_value={"ok": True})))
        self.enterContext(patch.object(engine.computer_use, "capture_screen_local", AsyncMock(return_value=("YQ==", "image/jpeg"))))
        self.runner = engine.FullDuplexRunner({"http": None, "computer_use_enabled": True}, {})
        self.events = AsyncMock()

    def test_task_boundary(self):
        r = state.create_task("网易云")
        state.append_step(r, dict(step=1, action="type", brief="江南"))
        r.update(facts=["歌词"], draft="旧稿", direction="旧指令", notes=["旧笔记"])
        state.apply_resolved_intent(r, "去B站", "打开B站", is_new_task=True)
        for prompt in [state.format_system1_context(r, True), state.format_prompt_memory(r)]:
            for word in ("网易云", "江南", "歌词", "旧稿", "旧指令", "旧笔记"):
                self.assertNotIn(word, prompt)
        self.assertEqual(len(r["history"]), 1)
        self.assertEqual(r["goal_version"], 2)

    def test_refine(self):
        r = state.create_task("打开文档")
        r.update(facts=["原文"], draft="旧稿", direction="旧方向")
        state.apply_resolved_intent(r, "标题短点", "缩短标题")
        self.assertEqual(r["facts"], ["原文"])
        self.assertFalse(r["draft"] or r["direction"])

    def test_active_stage_after_six(self):
        r = dict(goal="操作", success="已保存", expected="出现弹窗",
                 subgoals=[dict(status="done", title="历史")]*8+[dict(status="in_progress", title="保存文件")])
        ctx = state.format_system1_context(r)
        for word in ("已保存", "出现弹窗", "保存文件"):
            self.assertIn(word, ctx)

    async def test_no_text_fallback(self):
        result = await slow.resolve_voice_intent(None, "随便聊聊")
        self.assertEqual(result["intent"], "unavailable")
        self.assertEqual((await slow.resolve_voice_intent(None, "停下"))["intent"], "stop")

    async def test_vision(self):
        http = MagicMock()
        response = http.post.return_value.__aenter__.return_value
        response.status = 200
        response.json.return_value = {"choices":[{"message":{"content":json.dumps({"intent":"refine","resolved_goal":"打开左边文档"})}}]}
        intent = await slow.resolve_voice_intent(http, "点这个", frame="YQ==", openai_key="fake",
                                                 recent_dialogue=[{"raw":"左边"}])
        msgs = http.post.call_args.kwargs["json"]["messages"]
        self.assertEqual(intent["intent"], "new_task")
        self.assertIn("左边", msgs[-1]["content"][0]["text"])
        self.assertTrue(msgs[-1]["content"][1]["image_url"]["url"].endswith("YQ=="))

    async def test_pending_speech_blocks_execution(self):
        self.runner.active = True
        self.runner.steer("别点")
        result, _, _ = await self.runner._execute_local_action({"action":"click","x":5,"y":10}, "", self.hud)
        self.assertTrue(result["skipped"])
        self.execute.assert_not_called()

    async def test_switch_cancels_old_worker_before_resolve(self):
        started, drained = asyncio.Event(), asyncio.Event()
        versions = []
        async def worker(rec, *args, **kw):
            versions.append(rec["goal"])
            if len(versions) == 1:
                self.assertFalse(rec["facts"] or rec["draft"])
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    drained.set()
            return "done", "完成", 0
        async def resolve(*args, **kw):
            self.assertTrue(drained.is_set())
            self.assertEqual(kw["frame"], "YQ==")
            return {"intent":"new_task", "resolved_goal":"打开B站"}
        old = state.create_task("之前的任务")
        state.update_plan(old, facts=["旧事实"], draft="旧草稿")
        self.runner._run_self_hosted = worker
        with patch.object(slow, "resolve_voice_intent", resolve):
            self.runner.start("打开音乐", "self_hosted", self.events)
            await asyncio.wait_for(started.wait(), 1)
            self.runner.steer("去B站")
            await asyncio.wait_for(self.runner._task, 1)
        self.assertEqual(versions, ["打开音乐","打开B站"])
        self.assertFalse(self.runner.last_goal or self.runner.active)
        self.assertEqual(self.events.call_args.args[0]["goal"], "打开B站")

    async def test_wire_ack(self):
        self.enterContext(patch.object(engine.computer_use, "check_status", AsyncMock(return_value={})))
        stream = self.enterContext(patch.object(engine.computer_use, "FastScreenStream"))
        stream.return_value.start = AsyncMock(return_value=False)
        client = self.enterContext(patch.object(aiohttp,"ClientSession"))
        http = MagicMock()
        client.return_value.__aenter__.return_value = http
        ws = MagicMock(closed=False, send_json=AsyncMock(), send_bytes=AsyncMock())
        http.ws_connect.return_value.__aenter__.return_value = ws
        text = "新的文档内容"*10
        def msg(**d):
            return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(d))
        act = msg(type="action", action="type", text=text)
        ws.__aiter__.return_value = [msg(type="task.done", goal_version=0),act,act,msg(type="task.done")]
        rec = state.create_task("输入文字")
        rec["draft"] = "不相关的旧文"
        status, _, steps = await self.runner._run_self_hosted(rec,"ws://127.0.0.1:9999","",2,10,self.hud,self.events)
        self.assertEqual((status,steps),("done",1))
        self.assertEqual(self.execute.call_args.args[0]["text"],text)
        acks = [c.args[0] for c in ws.send_json.call_args_list if c.args[0]["type"]=="action_ack"]
        self.assertEqual([(a["ok"],a["effect"]) for a in acks],[(True,"pending"),(False,"skipped")])

    def test_frame_change_is_not_confirmation(self):
        for prev, curr, expected in [(None, b"a","unknown"), (b"a", b"a","unchanged"), (b"a", b"b","changed_unverified")]:
            rec = {"history":[{"effect":"pending"}]}
            self.assertEqual(state.observe_frame(rec, prev, curr), expected)
            self.assertIsNone(state.observe_frame(rec, curr, curr))
            self.assertEqual(rec["history"][0]["effect"], expected)

    async def test_session_goal_is_only_for_slow_brain(self):
        ready = asyncio.Event()
        async def worker(rec, *args, **kwargs):
            self.assertNotIn("长期背景", state.format_system1_context(rec))
            ready.set()
            await asyncio.Future()
        self.runner._run_self_hosted = worker
        with patch.object(slow, "resolve_voice_intent", AsyncMock(return_value={"intent":"stop"})) as resolve:
            self.runner.start("搜索", "self_hosted", self.events, session_goal="长期背景")
            await asyncio.wait_for(ready.wait(), 1)
            self.runner.steer("停止操作")
            await asyncio.wait_for(self.runner._task, 1)
            self.assertEqual(resolve.call_args.kwargs["session_goal"], "长期背景")
        self.assertFalse(self.runner.session_goal or self.runner.active)

    async def test_stop_before_first_frame(self):
        self.runner.start("搜索", "self_hosted", self.events)
        self.runner.stop()
        await asyncio.gather(self.runner._task, return_exceptions=True)
        self.assertFalse(self.runner.active)
        self.execute.assert_not_called()


class PreviousStateTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(state, "TASKS_DIR", Path(tmp)))
        self.r = state.create_task("最小化当前窗口")
        self.r.update(status="done", history=[dict(action="hotkey", brief="cmd+m", effect="changed_unverified")])
        self.item = state.action_state(self.r, dict(app="Safari", window="abc"),
                                       dict(app="Finder", reference_state="已最小化"))
        self.r["action_state"] = self.item
        state.save_task(self.r)

    def test_followup(self):
        goal = "恢复刚才最小化的页面"
        rec = dict(goal=goal, prior_state=state.related_state(None, goal))
        for context in (state.format_system1_context(rec), state.format_prompt_memory(rec)):
            self.assertIn("Safari", context)
            self.assertIn("cmd+m", context)
            self.assertIn("已最小化", context)
        self.assertIsNone(state.related_state(self.item, "打开网易云"))
        self.assertIsNone(state.related_state(dict(self.item, ts=0), goal))

    def test_bad_completion(self):
        for history in ([], [dict(action="click",effect="unchanged")], [dict(action="type",effect="changed_unverified")]):
            self.assertIsNone(state.action_state(dict(self.r,history=history), {}, {}))

    async def test_false_done(self):
        self.enterContext(patch.object(engine.computer_use, "check_status", AsyncMock(return_value={})))
        self.enterContext(patch.object(engine.computer_use, "observe_focus", AsyncMock(return_value={"reference_state":"已最小化"})))
        stream = self.enterContext(patch.object(engine.computer_use,"FastScreenStream"))
        stream.return_value.start = AsyncMock(return_value=False)
        client = self.enterContext(patch.object(aiohttp, "ClientSession"))
        ws = MagicMock(closed=False, send_json=AsyncMock(), send_bytes=AsyncMock())
        client.return_value.__aenter__.return_value = MagicMock()
        client.return_value.__aenter__.return_value.ws_connect.return_value.__aenter__.return_value = ws
        ws.__aiter__.return_value = [SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(x))
            for x in [dict(type="action",action="done"),dict(type="task.done")]]
        rec = state.create_task("恢复刚才的窗口")
        rec["prior_state"] = self.item
        runner = engine.FullDuplexRunner({"http":None,"computer_use_enabled":True},{})
        status, _, steps = await runner._run_self_hosted(rec,"ws://127.0.0.1:9999","",2,10,AsyncMock(),AsyncMock())
        self.assertEqual((status,steps), ("failed",0))
        prompts = [x.args[0]["goal"] for x in ws.send_json.call_args_list if x.args[0]["type"]=="start_task"]
        self.assertEqual(len(prompts), 2)
        self.assertIn("Safari", prompts[-1])

    async def test_contradictory_model_summary(self):
        item = dict(self.item, app="ChatGPT", after_app="ChatGPT")
        http = MagicMock()
        response = http.post.return_value.__aenter__.return_value
        response.status = 200
        wrong = dict(intent="new_task", resolved_goal="恢复Chrome窗口", direction="点击Chrome", success="Chrome可见")
        response.json.return_value = {"choices":[{"message":{"content":json.dumps(wrong)}}]}
        result = await slow.resolve_voice_intent(http,"我让你恢复刚才最小化的页面。",
            recent_dialogue=[dict(role="system",summary="Chrome已最小化")], prior_state=item, aliyun_key="mock")
        self.assertIn("ChatGPT", http.post.call_args.kwargs["json"]["messages"][1]["content"])
        self.assertIn("ChatGPT", result["resolved_goal"])
        self.assertNotIn("Chrome", str(result))
        self.assertEqual(result["direction"], "")
        self.assertEqual(state.ground_reference(wrong.copy(),item,"恢复Chrome窗口"), wrong)
        self.assertFalse(state.window_reference(item,"恢复窗口然后删除文件"))
