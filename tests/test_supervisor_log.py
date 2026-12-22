import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import MagicMock, patch

import cu_state
import cu_supervisor


class SupervisorTrace(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(cu_state, "TASKS_DIR", Path(tmp)))
        self.rec = cu_state.create_task("private goal")
        self.http = MagicMock()
        self.response = self.http.post.return_value.__aenter__.return_value
        self.response.status = 200

    async def request(self, **kwargs):
        return await cu_supervisor.supervise_task(
            self.http, self.rec, "private frame", "image/jpeg", "private trigger",
            aliyun_key="private key", fast_game_mode=True, **kwargs)

    def trace(self):
        log = cu_state.load_task(self.rec["id"])["supervisor_log"]
        self.assertNotIn("private", json.dumps(log))
        return log[-1]["attempts"]

    async def test_timeout_then_success(self):
        self.response.json.side_effect = [TimeoutError(), {
            "choices": [{"finish_reason": "stop", "message": {"content": '{"decision":"continue","analysis":"private"}'}}],
            "usage": {"completion_tokens": 98, "prompt_tokens": 820}}]
        result = await self.request(openai_key="private fallback")
        self.assertEqual(result["decision"], "continue")
        first, second = self.trace()
        self.assertEqual((first["status"], first["phase"], first["limit"]), ("timeout", "read_response", 420))
        self.assertIsNone(first["completion_tokens"])
        self.assertEqual((second["status"], second["completion_tokens"]), ("ok", 98))
        self.assertEqual(self.rec["supervisor_log"][-1]["timeout_ms"], 10000)
        self.assertLessEqual(self.http.post.call_args.kwargs["timeout"].total, 10)

    async def test_game_deadline_shared(self):
        self.response.status = 503
        with patch.object(cu_supervisor, "time") as clock:
            clock.time.return_value = 0
            clock.monotonic.side_effect = [0, 0, 6, 6, 6, 10, 10, 10]
            self.assertIsNone(await self.request(openai_key="fallback", dacall_key="last"))
        self.assertEqual([c.kwargs["timeout"].total for c in self.http.post.call_args_list], [10, 4])

    async def test_truncated(self):
        self.response.json.return_value = {"choices": [{"finish_reason": "length", "message": {"content": '{"scene":'}}],
                                           "usage": {"completion_tokens": 420}}
        self.assertIsNone(await self.request())
        attempt, = self.trace()
        self.assertEqual((attempt["status"], attempt["finish_reason"]), ("invalid_json", "length"))

    async def test_http_failure_and_cancellation(self):
        self.response.status = 429
        self.assertIsNone(await self.request())
        self.assertEqual(self.trace()[0]["http_status"], 429)
        self.http.post.return_value.__aenter__.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.request()
        self.assertEqual(self.trace()[0]["status"], "cancelled")
