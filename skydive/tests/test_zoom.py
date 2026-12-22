import asyncio
import json
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import cu_duplex as engine
import cu_zoom as zoom


class ZoomTests(IsolatedAsyncioTestCase):
    def test_regions(self):
        self.assertEqual(zoom.region({"x":17,"y":17}), (0,0,320,300))
        self.assertEqual(zoom.region(zoom.request(dict(action="wait",reason="zoom(980,990,400,200)"))), (600,800,1000,1000))
        self.assertEqual(zoom.region(dict(x=500,y=500,w=200,h=320)), (400,340,600,660))
        for bad in (None, -1, 1001, float("nan"), True):
            with self.assertRaises(ValueError):
                zoom.region(dict(x=bad, y=1))

    async def test_zoom_no_input(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(engine.cu_state, "TASKS_DIR", Path(tmp)))
        rec = engine.cu_state.create_task("查看菜单")
        self.enterContext(patch.object(engine.computer_use,"check_status",AsyncMock(return_value={})))
        execute = self.enterContext(patch.object(engine.computer_use,"execute_action",AsyncMock()))
        stream = self.enterContext(patch.object(engine.computer_use,"FastScreenStream"))
        stream.return_value.start = AsyncMock(return_value=False)
        self.enterContext(patch.object(engine.computer_use,"capture_screen_local",AsyncMock(return_value=("YQ==","image/jpeg"))))
        crop = self.enterContext(patch.object(zoom,"capture",AsyncMock(return_value=dict(data="Yg==",w=940,h=574))))
        def message(action):
            return SimpleNamespace(type=aiohttp.WSMsgType.TEXT,data=json.dumps(action))
        def channel():
            c = MagicMock()
            c.__aenter__.return_value = MagicMock(closed=False,send_json=AsyncMock(),send_bytes=AsyncMock())
            return c
        main, obs = channel(), channel()
        ws, viewer = main.__aenter__.return_value, obs.__aenter__.return_value
        ws.__aiter__.return_value = [message(dict(type="action",action=dict(action="zoom",x=17,y=17))),
                                    message(dict(type="task.done"))]
        viewer.__aiter__.return_value = [message(dict(type="action",action=dict(action="click",x=30,y=233,reason="睡眠")))]
        client = self.enterContext(patch.object(aiohttp,"ClientSession"))
        http = MagicMock()
        http.ws_connect.side_effect = [main,obs]
        client.return_value.__aenter__.return_value = http
        runner = engine.FullDuplexRunner({"http":None,"computer_use_enabled":True},{})
        result = await asyncio.wait_for(runner._run_self_hosted(rec,"ws://127.0.0.1:9999","",2,10,AsyncMock(),AsyncMock()), 3)
        self.assertEqual(result[2], 0)
        crop.assert_awaited_once_with((0,0,320,300))
        execute.assert_not_awaited()
        self.assertEqual(viewer.send_bytes.await_args.args[0], struct.pack("!BBHHIH",1,1,940,574,1,0)+b"b")
        sent = [c.args[0] for c in ws.send_json.await_args_list]
        self.assertTrue(any(m.get("executed") is False and m.get("effect")=="observed" for m in sent))
        self.assertTrue(any("睡眠" in m.get("hint","") for m in sent))
        self.assertNotIn("Yg==", str(rec))

    async def test_repeated_zoom_after_timeout(self):
        z = zoom.Zoom()
        rec = {"id":"tmp"}
        with patch.object(zoom,"capture",AsyncMock(side_effect=TimeoutError)):
            for _ in range(13):
                frame, hint = await z.look(dict(x=5,y=6),rec,1,AsyncMock())
                self.assertIsNone(frame)
                self.assertIn("禁止猜点",hint)
        crop = dict(data="Yg==",w=940,h=574)
        with patch.object(zoom,"capture",AsyncMock(return_value=crop)), patch.object(zoom.cu_inputs,"record"):
            for _ in range(13):
                frame, _ = await z.look(dict(x=5,y=6),rec,1,AsyncMock())
                self.assertEqual(frame,crop)
        self.assertEqual(len(rec["zoom_log"]),12)
        self.assertTrue(rec["zoom_log"][-1]["ok"])

    async def test_protected_click(self):
        with patch.object(engine.computer_use, "_run_helper", AsyncMock(return_value=dict(ok=False,error="protected_system_menu"))):
            with self.assertRaisesRegex(RuntimeError, "已拦截"):
                await engine.computer_use.execute_action(dict(action="click",x=17,y=17))
