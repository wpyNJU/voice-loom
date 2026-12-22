import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import cu_duplex as engine
from game_control import GamePad, SceneGate


class Controls(IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 100.
        self.execute = AsyncMock(return_value={"ok": True})
        self.pad = GamePad(self.execute, set(), lambda: self.now)
        self.addAsyncCleanup(self.pad.close)

    async def test_pulse_and_watchdog(self):
        await self.pad.apply(dict(action="key_down",keys="j",duration_ms=550))
        await self.pad.apply(dict(action="hotkey",keys="k"))
        self.assertEqual(self.pad.held, {"j","k"})
        self.now += .11
        await self.pad.tick()
        self.assertEqual(self.pad.held, {"j"})
        self.now += .6
        await self.pad.tick()
        self.assertFalse(self.pad.held)

    async def test_no_assumed_pairs(self):
        await self.pad.apply(dict(action="key_down",keys="a+d"))
        self.assertEqual(self.pad.held, {"a","d"})
        await self.pad.apply(dict(action="key_up",keys="a"))
        self.assertEqual(self.pad.held, {"d"})

    async def test_no_assumed_cooldown(self):
        for _ in range(3):
            await self.pad.apply(dict(action="hotkey",keys="space+z"))
            self.assertEqual(self.pad.held, {"space","z"})
            self.now += .1
            await self.pad.tick()
            self.assertFalse(self.pad.held)

    async def test_renew_only_requested(self):
        for _ in range(4):
            await self.pad.apply(dict(action="key_down",keys="w"))
        self.assertEqual(self.execute.await_count, 1)
        self.now += .5
        r = await self.pad.apply(dict(action="hotkey",keys="a"))
        self.assertEqual(r["remaining_ms"], {"w":2500,"a":80})
        await self.pad.release()
        self.assertFalse(self.pad.held)

    async def test_unsupported_combo_filtered_atomically(self):
        for keys in ("cmd+q","ctrl+z","alt+tab"):
            self.assertTrue((await self.pad.apply(dict(action="hotkey",keys=keys)))["skipped"])
        self.execute.assert_not_awaited()

    async def test_generic_game(self):
        await self.pad.apply(dict(action="key_down",keys="right"))
        await self.pad.apply(dict(action="hotkey",keys="up_arrow",duration_ms=250))
        self.now += .15
        await self.pad.tick()
        self.assertEqual(self.pad.held, {"right","up"})
        self.now += .15
        await self.pad.tick()
        self.assertEqual(self.pad.held, {"right"})

    async def test_platform_long_press_and_reverse(self):
        await self.pad.apply(dict(action="key_down", keys="arrowright"))
        self.now += 1.7
        await self.pad.tick()
        self.assertEqual(self.pad.held, {"right"})
        await self.pad.apply(dict(action="key_hold",keys="right+space",duration_ms=350))
        self.now += .36
        await self.pad.tick()
        self.assertEqual(self.pad.held, {"right"})
        await self.pad.apply(dict(action="key_up",keys="right"))
        await self.pad.apply(dict(action="key_down",keys="left"))
        self.assertEqual(self.pad.held, {"left"})
        await self.pad.apply(dict(action="key_up",keys="left"))
        self.assertFalse(self.pad.held)

    async def test_platform_renewal_has_deadline(self):
        await self.pad.apply(dict(action="key_down", keys="right"))
        self.now += 2.9
        await self.pad.apply(dict(action="key_down", keys="right",duration_ms=20000))
        self.assertEqual(self.execute.await_count,1)
        self.now += 3.01
        await self.pad.tick()
        self.assertFalse(self.pad.held)

    async def test_no_delayed_keys_on_disconnect(self):
        await self.pad.apply(dict(action="key_down", keys="f+shift"))
        await self.pad.close()
        self.assertFalse(self.pad.held)
        self.assertTrue(self.pad.worker.done())


class Transitions(TestCase):
    def setUp(self):
        self.g = SceneGate({"goal":"玩赛车游戏"})

    def test_strong(self):
        d = dict(scene="playing", confidence=.95, evidence="实时圈速和车辆运动")
        self.assertEqual(self.g.decide("office",d,0,1), "game")
        self.assertEqual(self.g.decide("game",dict(d,scene="results"),2,3),"office")

    def test_loading(self):
        d = dict(scene="loading",confidence=.99,evidence="进度条")
        self.assertIsNone(self.g.decide("game",d,0,1))
        self.assertTrue(self.g.pending_exit)
        self.assertIsNone(self.g.decide("game",dict(d,scene="playing"),2,3))
        self.assertFalse(self.g.pending_exit)

    def test_stale(self):
        d = dict(scene="playing",confidence=.99,evidence="赛道")
        self.assertEqual(self.g.decide("office",d,1,10.9), "game")
        self.assertIsNone(self.g.decide("game",dict(d,scene="menu"),11,21.1))
        self.assertTrue(self.g.rec["scene_log"][-1]["stale"])

    def test_confirm(self):
        d = dict(scene="playing",confidence=.7)
        self.assertIsNone(self.g.decide("office",d,0,1))
        self.assertEqual(self.g.decide("office",d,2,3),"game")


class StreamTest(IsolatedAsyncioTestCase):
    async def test_h20_scene_and_control(self):
        await self.run_stream(False)

    async def test_platform_wait_preserves_direction(self):
        await self.run_stream(True)

    async def run_stream(self, platform):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(engine.cu_state, "TASKS_DIR", Path(tmp)))
        rec = engine.cu_state.create_task("超级玛丽" if platform else "玩赛车游戏")
        self.enterContext(patch.object(engine.computer_use,"check_status",AsyncMock(return_value={})))
        execute = self.enterContext(patch.object(engine.computer_use,"execute_action",AsyncMock(return_value={"ok":True})))
        class Stream:
            async def start(self): return True
            async def close(self): pass
            async def read_event(self,**kw):
                await asyncio.sleep(.025)
                return dict(type="frame",data="YQ==")
        self.enterContext(patch.object(engine.computer_use, "FastScreenStream", return_value=Stream()))
        observations = iter(["menu","playing","results"])
        async def supervise(*args,**kwargs):
            return dict(scene=next(observations, "results"), confidence=.98,
                        evidence="test", decision="continue", game_controls="按画面提示操作")
        self.enterContext(patch.object(engine.cu_supervisor,"supervise_task",supervise))
        client = self.enterContext(patch.object(aiohttp,"ClientSession"))
        http = MagicMock()
        client.return_value.__aenter__.return_value = http
        ws = MagicMock(closed=False)
        http.ws_connect.return_value.__aenter__.return_value = ws
        queue = asyncio.Queue()
        modes = []
        actions = []
        async def send_json(d):
            if d["type"] == "start_task": modes.append(d["mode"])
            if d["type"] == "action_ack": actions.append(d)
        sent = False
        async def send_bytes(data):
            nonlocal sent
            if modes[-1]=="game" and not sent:
                sent = True
                if platform:
                    for act, keys in [("key_down","right"),("wait",""),("hotkey","space")]:
                        queue.put_nowait(dict(type="action",action=dict(action=act,keys=keys)))
                else:
                    for act, keys in [("key_down","w"),("wait",""),("hotkey","a")]:
                        queue.put_nowait(dict(type="action",action=dict(action=act,keys=keys)))
            if len(modes)==3:
                queue.put_nowait(dict(type="task.done"))
        async def messages():
            while True:
                yield SimpleNamespace(type=aiohttp.WSMsgType.TEXT,data=json.dumps(await queue.get()))
        ws.__aiter__.side_effect = messages
        ws.send_json, ws.send_bytes = send_json, send_bytes
        runner = engine.FullDuplexRunner({"http":None,"computer_use_enabled":True},{})
        engine.cu_inputs.begin(rec)
        result = await asyncio.wait_for(runner._run_self_hosted(rec,"ws://127.0.0.1:9999","",2,10,AsyncMock(),AsyncMock()), 5)
        await engine.cu_inputs.finish(rec)
        folder = Path(tmp) / "latest_inputs" / rec["id"]
        events = [json.loads(line) for line in (folder/"index.jsonl").read_text().splitlines()]
        self.assertEqual(len(events), sum(1 for e in events if e["source"] == "fast.h20"))
        self.assertEqual({e["mode"] for e in events}, {"office", "game"})
        self.assertEqual((folder/events[0]["file"]).read_bytes(), b"a")
        self.assertEqual(modes, ["office","game","office"])
        self.assertEqual(result[0], "done")
        if platform:
            self.assertEqual([a["held_keys"] for a in actions], [["right"],["right"],["right","space"]])
        else:
            self.assertEqual([a["held_keys"] for a in actions], [["w"],["w"],["a","w"]])
        self.assertEqual(execute.await_args.args[0]["action"], "key_up")

class Timing(TestCase):
    def test_frames(self):
        gate = SceneGate({"goal":"玩未知游戏"})
        gate.observe("older",0)
        gate.observe("latest",.25)
        self.assertEqual(gate.previous("latest",.25),"older")
        self.assertEqual(gate.previous("latest",3),"")
        self.assertTrue(gate.due("office",0))
    def test_prompt_is_task_independent(self):
        prompts = [GamePad.prompt(goal, "提示") for goal in ("赛车","超级玛丽","未知游戏")]
        self.assertEqual(len({p.split("\n")[0] for p in prompts}), 1)
        for prompt in prompts:
            for item in ("drive", "油门", "跳跃", "WASD"):
                self.assertNotIn(item,prompt)

    def test_unrecognized_goal_can_enter_visually(self):
        gate = SceneGate({"goal":"试一下这个"})
        self.assertEqual(gate.decide("office",dict(scene="playing",confidence=.96,evidence="可交互"),0,1),"game")

class LoadingTests(TestCase):
    def test_loading_does_not_extend(self):
        wait = engine.LoadingWait()
        loading = dict(scene="loading", decision="continue", wait_seconds=20)
        self.assertTrue(wait.update(loading, 1, 10))
        self.assertFalse(wait.update(loading, 1, 12))
        self.assertFalse(wait.update(loading, 1, 14))
        self.assertEqual(wait.until, 13)
        wait.update(dict(scene="menu"), 1, 15)
        self.assertTrue(wait.update(dict(decision="wait", wait_seconds=1), 1, 16))
        self.assertEqual(wait.until, 17)
        wait.update(dict(scene="playing"), 1, 16.5)
        self.assertEqual(wait.until, 0)
