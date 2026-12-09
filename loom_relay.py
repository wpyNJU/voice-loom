"""Loom Desktop 内置 Being WSS 中继客户端（无需依赖独立 heart-portal）。

主动向外连接 wss://<hearth-host>/_relay，遵循 Hearth Portal Relay 协议
（JSON 握手、text-v1 15s 心跳、指数退避重连），通过 MCP JSON-RPC 2.0
直接向云端 Being 暴露本地任务系统工具：
  - loom_task_get: 查询任务最新要求、revision 与 next_seq
  - loom_task_report: 回填任务进度（running）与最终结果（completed/failed/cancelled）
  - loom_task_list: 列出近期本地任务
"""
import asyncio
import json
import random
import time
from typing import Callable
from urllib.parse import urlparse

import aiohttp

END_STATES = {"completed", "failed", "cancelled"}
VALID_REPORT_STATES = END_STATES | {"running"}
HEARTBEAT_INTERVAL = 15.0
HEARTBEAT_TIMEOUT = 90.0
BACKOFF_MIN = 2.0
BACKOFF_MAX = 30.0
HEALTHY_SESSION_SECS = 60.0
PORTAL_VERSION = "1.0.0"


def derive_relay_url(base_url: str) -> tuple[str, str]:
    """从 https://<hearth-host>/<being_id> 推导出 (wss://<hearth-host>/_relay, <being_id>)。"""
    parsed = urlparse(base_url.strip())
    host = parsed.netloc
    scheme = "ws" if parsed.hostname in ("localhost", "127.0.0.1", "::1") else "wss"
    being_id = next((seg for seg in parsed.path.split("/") if seg), "your-being")
    return f"{scheme}://{host}/_relay", being_id


class LoomRelay:
    def __init__(
        self,
        app,
        *,
        base_url: str,
        token_getter: Callable[[], str],
        portal_name: str = "loom-desktop",
    ):
        self.app = app
        self.base_url = base_url
        self.relay_url, self.being_id = derive_relay_url(base_url)
        self.token_getter = token_getter
        self.portal_name = portal_name

        self.state = "idle"
        self.last_error = ""
        self.connected_since = 0.0
        self.calls_handled = 0
        self.last_call_at = 0.0

        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._stop = False
        self._active_ws: aiohttp.ClientWebSocketResponse | None = None

    def status(self) -> dict:
        return {
            "state": self.state,
            "relay_url": self.relay_url,
            "being_id": self.being_id,
            "portal_name": self.portal_name,
            "has_token": bool(self.token_getter()),
            "connected_since": self.connected_since,
            "calls_handled": self.calls_handled,
            "last_call_at": self.last_call_at,
            "last_error": self.last_error,
        }

    def trigger_reconnect(self) -> None:
        """配置更新（如新填了 Being Token）时立即唤醒重连。"""
        ws = self._active_ws
        if ws and not ws.closed:
            asyncio.create_task(ws.close())
        self._wake.set()

    async def lifecycle(self, app):
        self._stop = False
        self._task = asyncio.create_task(self._run_loop())
        yield
        self._stop = True
        self._wake.set()
        if self._active_ws and not self._active_ws.closed:
            await self._active_ws.close()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    # -------------------- 本地任务工具实现 --------------------

    def tool_definitions(self) -> list[dict]:
        return [
            {
                "name": "loom_task_get",
                "description": (
                    "获取 Loom 本地任务系统的最新任务详情、修订版本 revision、指令变更历史 commands 和下一个回填序号 next_seq。"
                    "当收到 409 冲突或需要确认用户是否补充/取消任务时调用。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "任务 UUID"},
                    },
                    "required": ["task_id"],
                },
            },
            {
                "name": "loom_task_report",
                "description": (
                    "向 Loom 本地任务系统回填后台任务的执行进度或最终结果。"
                    "接单后先回填 running，关键进展可多次回填 running，全部完成后回填 completed/failed/cancelled。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "任务 UUID"},
                        "revision": {"type": "integer", "description": "当前任务版本号（与委托或 loom_task_get 返回一致）"},
                        "seq": {"type": "integer", "description": "严格递增的事件序号（首次为 1，或取 loom_task_get 的 next_seq）"},
                        "status": {
                            "type": "string",
                            "enum": ["running", "completed", "failed", "cancelled"],
                            "description": "任务状态",
                        },
                        "detail": {"type": "string", "description": "给用户的真实进度或完整结论（1~16000 字）"},
                    },
                    "required": ["task_id", "revision", "seq", "status", "detail"],
                },
            },
            {
                "name": "loom_task_list",
                "description": "列出 Loom 本地任务系统近期的任务列表与当前状态。",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                },
            },
        ]

    def _exec_tool(self, name: str, args: dict) -> tuple[dict, bool]:
        db = self.app["db"]
        tasks = self.app["live"].tasks

        if name == "loom_task_list":
            return {"tasks": tasks.recent()}, False

        if name == "loom_task_get":
            tid = str(args.get("task_id") or "").strip()
            if not tid:
                return {"error": "缺少 task_id"}, True
            try:
                info = tasks.one(tid)
            except ValueError as exc:
                return {"error": str(exc)}, True
            changes = [
                dict(r)
                for r in db.execute(
                    "SELECT revision,kind,body FROM live_commands WHERE task=? ORDER BY revision",
                    (tid,),
                )
            ]
            return {**info, "commands": changes, "next_seq": info["seq"] + 1}, False

        if name == "loom_task_report":
            tid = str(args.get("task_id") or "").strip()
            status = str(args.get("status") or "").strip()
            detail = str(args.get("detail") or "").strip()
            try:
                rev = int(args.get("revision"))
                seq = int(args.get("seq"))
            except (TypeError, ValueError):
                return {"error": "revision 和 seq 必须是整数"}, True

            if not tid or status not in VALID_REPORT_STATES or not 1 <= len(detail) <= 16000:
                return {"error": "参数无效：请检查 task_id、status 和 detail（1~16000字）"}, True

            try:
                current = tasks.one(tid)
            except ValueError as exc:
                return {"error": str(exc)}, True

            # 幂等去重
            old = db.execute(
                "SELECT revision,status,detail FROM live_events WHERE task=? AND seq=?",
                (tid, seq),
            ).fetchone()
            if old and tuple(old) == (rev, status, detail):
                return {"accepted": True, "duplicate": True, "task_id": tid, "seq": seq}, False

            if old or seq != current["seq"] + 1 or rev != current["revision"] or current["status"] in END_STATES:
                return {
                    "error": "conflict_409",
                    "message": "任务版本或序号冲突，请先调用 loom_task_get 读取最新 revision 与 next_seq",
                    "current_revision": current["revision"],
                    "current_status": current["status"],
                    "next_seq": current["seq"] + 1,
                }, True

            new_status = (
                "cancel_requested"
                if current["status"] == "cancel_requested" and status == "running"
                else status
            )
            with db:
                db.execute(
                    "INSERT INTO live_events(task,seq,revision,status,detail) VALUES(?,?,?,?,?)",
                    (tid, seq, rev, status, detail),
                )
                db.execute(
                    "UPDATE live_tasks SET status=?,detail=?,seq=?,updated=? WHERE id=?",
                    (new_status, detail, seq, time.time(), tid),
                )
                if status in END_STATES:
                    db.execute("UPDATE live_tasks SET credential=? WHERE id=?", (b"", tid))

            return {
                "accepted": True,
                "task_id": tid,
                "revision": rev,
                "seq": seq,
                "status": new_status,
            }, False

        return {"error": f"未知工具: {name}"}, True

    # -------------------- MCP JSON-RPC 2.0 处理 --------------------

    def handle_jsonrpc(self, raw_text: str) -> str | None:
        try:
            req = json.loads(raw_text)
        except ValueError:
            return None
        if not isinstance(req, dict) or "method" not in req:
            return None

        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        # Notification（无 id）无需回复
        if req_id is None:
            return None

        def ok(result: dict) -> str:
            return json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}, ensure_ascii=False)

        def err(code: int, message: str) -> str:
            return json.dumps(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
                ensure_ascii=False,
            )

        if method == "initialize":
            return ok(
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": {
                        "name": f"heart-portal-{self.portal_name}",
                        "version": PORTAL_VERSION,
                    },
                }
            )

        if method == "ping":
            return ok({})

        if method == "tools/list":
            return ok({"tools": self.tool_definitions()})

        if method == "tools/call":
            name = str(params.get("name") or "")
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                args = {}
            self.calls_handled += 1
            self.last_call_at = time.time()
            payload, is_err = self._exec_tool(name, args)
            return ok(
                {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                    "isError": is_err,
                }
            )

        return err(-32601, f"Method not found: {method}")

    # -------------------- WSS 中继连接主循环 --------------------

    async def _run_loop(self):
        backoff = BACKOFF_MIN
        while not self._stop:
            token = self.token_getter().strip()
            if not token:
                self.state = "no_token"
                self.last_error = "尚未配置 Being Token"
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=10.0)
                except asyncio.TimeoutError:
                    pass
                continue

            self.state = "connecting"
            self.last_error = ""
            started = time.monotonic()
            try:
                await self._run_one_session(token)
                backoff = BACKOFF_MIN
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = str(exc)
                if time.monotonic() - started > HEALTHY_SESSION_SECS:
                    backoff = BACKOFF_MIN
                self.state = "retrying"
            finally:
                self._active_ws = None
                self.connected_since = 0.0

            if self._stop:
                break
            sleep_s = max(1.0, backoff * (1.0 + random.uniform(-0.3, 0.3)))
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=sleep_s)
            except asyncio.TimeoutError:
                pass
            backoff = min(BACKOFF_MAX, backoff * 2.0)

    async def _run_one_session(self, token: str):
        http: aiohttp.ClientSession = self.app["http"]
        async with http.ws_connect(
            self.relay_url,
            max_msg_size=16 * 1024 * 1024,
            autoping=True,
            timeout=15,
        ) as ws:
            self._active_ws = ws
            # 1. 发送 Hearth Relay 握手
            handshake = {
                "being_id": self.being_id,
                "loom_token": token,
                "portal_name": self.portal_name,
            }
            await ws.send_json(handshake)

            # 2. 等待握手回执
            msg = await asyncio.wait_for(ws.receive(), timeout=10)
            if msg.type != aiohttp.WSMsgType.TEXT:
                raise RuntimeError(f"中继握手异常响应类型: {msg.type}")
            ack = json.loads(msg.data)
            if not ack.get("ok"):
                raise RuntimeError("Being 中继拒绝握手（请检查 Being Token 是否正确）")

            supports_text_keepalive = ack.get("relay_keepalive") == "text-v1"
            self.state = "connected"
            self.connected_since = time.time()
            self.last_error = ""
            last_seen = time.monotonic()
            write_lock = asyncio.Lock()

            async def heartbeat():
                while True:
                    await asyncio.sleep(HEARTBEAT_INTERVAL)
                    if time.monotonic() - last_seen > HEARTBEAT_TIMEOUT:
                        raise RuntimeError("中继心跳超时")
                    async with write_lock:
                        if supports_text_keepalive:
                            await ws.send_str('{"type":"keepalive"}')
                        else:
                            await ws.ping(b"hp")

            async def reader():
                nonlocal last_seen
                async for frame in ws:
                    last_seen = time.monotonic()
                    if frame.type == aiohttp.WSMsgType.TEXT:
                        text = frame.data
                        if text.startswith('{"type":"keepalive_ack"'):
                            continue
                        reply = self.handle_jsonrpc(text)
                        if reply:
                            async with write_lock:
                                await ws.send_str(reply)
                    elif frame.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                        break

            tasks = [asyncio.create_task(heartbeat()), asyncio.create_task(reader())]
            try:
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for p in pending:
                    p.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for d in done:
                    d.result()
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
