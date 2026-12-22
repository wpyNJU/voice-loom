import asyncio
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import cu_duplex
import cu_state
import cu_supervisor


class CheckpointTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(cu_state, "TASKS_DIR", folder))
        self.enterContext(patch.object(cu_duplex.computer_use, "ControlHud", return_value=AsyncMock()))
        self.url = "wss://gateway.example/ws/cua"
        self.scope = hashlib.sha256(self.url.encode()).hexdigest()
        self.goal = "查询渲染器3.2并写文档"
        self.rec = cu_state.create_task(self.goal, mode="self_hosted")
        self.rec.update(status="stopped", step=36, facts=["资料"], draft="草稿", gateway_scope=self.scope,
                        direction="打开登录页", expected="登录页", summary="已停止")
        cu_state.save_task(self.rec)

    def test_no_cross_task(self):
        for goal in ("重新开始"+self.goal, "查询渲染器32并写文档", "另起文档", "打开浏览器"):
            self.assertIsNone(cu_state.checkpoint_candidate(goal,self.scope)[0])
        self.assertIsNone(cu_state.checkpoint_candidate(self.goal,"another")[0])
        self.assertIsNone(cu_state.checkpoint_candidate(self.goal,self.scope,self.rec["updated_at"]+86401)[0])
        self.rec.update(status="done")
        cu_state.save_task(self.rec)
        self.assertIsNone(cu_state.checkpoint_candidate(self.goal,self.scope)[0])

    async def test_match(self):
        runner = cu_duplex.FullDuplexRunner({"computer_use_enabled":True, "http":None}, {})
        runner._run_self_hosted = AsyncMock(return_value=("done","完成",37))
        runner.start(self.goal+"。","self_hosted",AsyncMock(),server_url=self.url,max_steps=4)
        await asyncio.wait_for(runner._task,2)
        call = runner._run_self_hosted.await_args
        saved = call.args[0]
        self.assertEqual(saved["id"],self.rec["id"])
        self.assertEqual(call.args[4],40)
        self.assertEqual(saved["draft"],"草稿")
        self.assertEqual(saved["facts"],["资料"])
        self.assertFalse(saved["direction"] or saved["expected"])
        self.assertTrue(call.kwargs["resume_note"])

    async def test_cued_continuation(self):
        http = MagicMock()
        response = http.post.return_value.__aenter__.return_value
        response.status = 200
        goal = "接着写上次的渲染器文档"
        candidate, exact = cu_state.checkpoint_candidate(goal,self.scope)
        self.assertFalse(exact)
        self.assertEqual(candidate["id"],self.rec["id"])
        for content, expected in [('{"resume":true}',True), ('{"resume":"true"}',False), ('{}',False)]:
            response.json.return_value={"choices":[{"message":{"content":content}}]}
            result = await cu_supervisor.confirms_continuation(http, goal, candidate["goal"], aliyun_key="test")
            self.assertEqual(result,expected)
            self.assertNotIn("草稿", str(http.post.call_args.kwargs["json"]))
