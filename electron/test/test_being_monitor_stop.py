import asyncio
import json
import sqlite3
import sys
import unittest
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from being_monitor import BeingMonitor  # noqa: E402


class _FakeResp:
    def __init__(self, status: int, body=None):
        self.status = status
        self._body = body

    async def text(self):
        if self._body is None:
            return ""
        if isinstance(self._body, str):
            return self._body
        return json.dumps(self._body)

    async def json(self, content_type=None):
        if isinstance(self._body, dict):
            return self._body
        return json.loads(self._body or "{}")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeHttp:
    def __init__(
        self,
        *,
        status: int = 200,
        body=None,
        exc: Exception | None = None,
        get_status: int = 204,
        get_body=None,
        get_exc: Exception | None = None,
    ):
        self.status = status
        self.body = body if body is not None else {"ok": True, "stopped": True}
        self.exc = exc
        self.get_status = get_status
        self.get_body = get_body
        self.get_exc = get_exc
        self.calls = []

    def get(self, url, **kwargs):
        if self.get_exc is not None:
            raise self.get_exc
        return _FakeResp(self.get_status, self.get_body)

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.exc is not None:
            raise self.exc
        return _FakeResp(self.status, self.body)


def _make_monitor(http, token="secret-token-xyz"):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    app = {"db": db, "http": http}
    return BeingMonitor(app, base_url="http://127.0.0.1:9999", token_getter=lambda: token)


class TestBeingMonitorStop(unittest.IsolatedAsyncioTestCase):
    async def test_stop_being_cancels_query_and_chat_tasks_on_200(self):
        http = _FakeHttp(status=200, body={"ok": True, "stopped": True})
        monitor = _make_monitor(http)
        cancelled = []

        async def fake_stream(name):
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(name)
                raise

        q_task = asyncio.create_task(fake_stream("query"))
        c_task = asyncio.create_task(fake_stream("chat"))
        monitor._query_tasks.add(q_task)
        monitor._chat_tasks.add(c_task)
        monitor.active_state.update(active=True, stream_id="stream-1", status="streaming", partial_text="你好")
        await asyncio.sleep(0)

        res = await monitor.stop_being()
        self.assertTrue(res["ok"])
        self.assertTrue(res["stopped"])
        self.assertEqual(res["local_cancelled"], 2)
        self.assertEqual(res["local_still_running"], 0)
        self.assertEqual(http.calls[-1][1].get("json"), {"stream_id": "stream-1"})
        self.assertEqual(sorted(cancelled), ["chat", "query"])
        self.assertFalse(monitor.active_state["active"])
        self.assertEqual(monitor.active_state["status"], "idle")
        self.assertEqual(monitor.last_error, "")
        self.assertNotIn("secret-token-xyz", repr(res))

    async def test_stop_being_preserves_error_and_does_not_fake_idle_on_http_500(self):
        http = _FakeHttp(status=500, body={"error": "server error"})
        monitor = _make_monitor(http)
        monitor.active_state.update(active=True, stream_id="stream-2", status="streaming", partial_text="进行中")

        res = await monitor.stop_being()
        self.assertFalse(res["ok"])
        self.assertFalse(res["stopped"])
        self.assertFalse(res["upstream_stopped"])
        self.assertEqual(res["upstream_status"], 500)
        self.assertIn("500", monitor.last_error)
        self.assertTrue(monitor.active_state["active"])
        self.assertEqual(monitor.active_state["status"], "streaming")
        self.assertNotIn("secret-token-xyz", repr(res))
        self.assertNotIn("secret-token-xyz", monitor.last_error)

    async def test_stop_being_checks_json_semantics_even_on_http_200(self):
        http = _FakeHttp(status=200, body={"ok": False, "stopped": False, "error": "stream still running"})
        monitor = _make_monitor(http)
        monitor.active_state.update(active=True, stream_id="stream-json-fail", status="streaming")

        res = await monitor.stop_being()
        self.assertFalse(res["ok"])
        self.assertFalse(res["stopped"])
        self.assertFalse(res["upstream_stopped"])
        self.assertEqual(res["upstream_status"], 200)
        self.assertTrue(monitor.active_state["active"])
        self.assertIn("stream still running", monitor.last_error)

    async def test_stop_being_distinguishes_probe_error_from_probe_none_when_no_stream_id(self):
        # 1. Probe error -> must NOT report stopped=True or fake idle
        http_err = _FakeHttp(get_exc=aiohttp.ClientError("probe failed token=secret-token-xyz"))
        mon_err = _make_monitor(http_err)

        async def sleeper():
            await asyncio.sleep(30)

        t = asyncio.create_task(sleeper())
        mon_err._chat_tasks.add(t)
        mon_err.active_state.update(active=True, stream_id="", status="thinking")
        await asyncio.sleep(0)

        res_err = await mon_err.stop_being()
        self.assertFalse(res_err["ok"])
        self.assertFalse(res_err["stopped"])
        self.assertEqual(res_err["upstream_probe"], "error")
        self.assertTrue(mon_err.active_state["active"])
        self.assertNotIn("secret-token-xyz", mon_err.last_error)
        self.assertIn("[REDACTED]", mon_err.last_error)

        # 2. Probe explicitly confirms no active upstream stream (204) -> safe stopped=True
        http_none = _FakeHttp(get_status=204)
        mon_none = _make_monitor(http_none)
        t2 = asyncio.create_task(sleeper())
        mon_none._chat_tasks.add(t2)
        mon_none.active_state.update(active=True, stream_id="", status="thinking")
        await asyncio.sleep(0)

        res_none = await mon_none.stop_being()
        self.assertTrue(res_none["ok"])
        self.assertTrue(res_none["stopped"])
        self.assertEqual(res_none["upstream_probe"], "none")
        self.assertFalse(mon_none.active_state["active"])

    async def test_stop_being_redacts_token_and_preserves_error_on_exception(self):
        err = aiohttp.ClientError("POST http://x/api/stop?token=secret-token-xyz failed")
        http = _FakeHttp(exc=err)
        monitor = _make_monitor(http)
        monitor.active_state.update(active=True, stream_id="stream-3", status="thinking", detail="思考中")

        res = await monitor.stop_being()
        self.assertFalse(res["ok"])
        self.assertFalse(res["upstream_stopped"])
        self.assertTrue(monitor.active_state["active"])
        self.assertEqual(monitor.active_state["status"], "thinking")
        self.assertNotIn("secret-token-xyz", monitor.last_error)
        self.assertNotIn("secret-token-xyz", repr(res))
        self.assertIn("[REDACTED]", monitor.last_error)


if __name__ == "__main__":
    unittest.main()
