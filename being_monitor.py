"""Being 全场景输出监视器（取代重型本地任务表与中继回调）。

职责：
1. 后台持续增量拉取 Being 全场景历史（GET /api/history），维护本地统一时间线；
2. 后台探测 Being 实时活跃流（GET /api/stream/active），实时感知思考、调工具、吐字和子代理回调；
3. 提供 submit_query(query) 直接调用 POST /api/chat/stream 并全程消费原生 SSE 事件流，
   自动判定完成/报错，绝不遗留僵尸 running 任务；
4. 提供 stop_being() 调用 POST /api/stop；
5. 向已连接的语音会话和桌面前端广播结构化事件（直接查询结论主动提醒，他场景动态静默同步）。
"""
import asyncio
import hashlib
import json
import time
from datetime import datetime
from typing import Callable

import aiohttp


def _safe_error_text(exc: Exception) -> str:
    msg = f"{type(exc).__name__}: {exc}"
    if "token=" in msg:
        import re
        msg = re.sub(r"token=[^&\s'\"]+", "token=[REDACTED]", msg)
    return msg[:200]


def _parse_ts(value) -> float:
    if isinstance(value, (int, float)):
        return value / 1000.0 if value > 100_000_000_000 else float(value)
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return time.time()


def _msg_key(msg: dict) -> str:
    if msg.get("seq") is not None:
        return f"seq:{msg['seq']}"
    if msg.get("id"):
        return f"id:{msg['id']}"
    raw = json.dumps(
        [msg.get("role"), msg.get("scene_id"), msg.get("at"), str(msg.get("content", ""))[:120]],
        ensure_ascii=False,
    )
    return "h:" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def _scene_label(msg: dict) -> str:
    meta = msg.get("scene_meta")
    if isinstance(meta, dict) and meta.get("scene_label"):
        return str(meta["scene_label"])
    sid = str(msg.get("scene_id") or "").strip()
    if not sid:
        return "主会话"
    if sid.startswith("loom-desktop"):
        return "桌面端语音"
    if sid.startswith("loom-gemini-sync-"):
        return "对话同步"
    if sid.startswith("loom-export-"):
        return "上下文导出"
    if sid.startswith("loom-task-"):
        return "历史任务"
    return sid[:28]


class BeingMonitor:
    def __init__(self, app, *, base_url: str, token_getter: Callable[[], str]):
        self.app = app
        self.db = app["db"]
        self.base_url = base_url.rstrip("/")
        self.token_getter = token_getter

        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS being_feed(
                k TEXT PRIMARY KEY,
                seq INTEGER,
                at REAL NOT NULL,
                scene_id TEXT NOT NULL DEFAULT '',
                scene_label TEXT NOT NULL DEFAULT '主会话',
                role TEXT NOT NULL DEFAULT '',
                sender TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS being_feed_at ON being_feed(at DESC);
            CREATE INDEX IF NOT EXISTS being_feed_scene ON being_feed(scene_id, at DESC);
            """
        )

        self.subscribers: set[asyncio.Queue] = set()
        self.active_state: dict = {
            "active": False,
            "stream_id": "",
            "scene_id": "",
            "status": "idle",  # idle | thinking | tool | streaming
            "detail": "",
            "partial_text": "",
            "query": "",
            "started_at": 0.0,
            "updated_at": 0.0,
        }
        self.last_poll_at = 0.0
        self.last_error = ""
        self._poll_task: asyncio.Task | None = None
        self._query_task: asyncio.Task | None = None
        self._query_tasks: set[asyncio.Task] = set()
        self._chat_tasks: set[asyncio.Task] = set()
        self._stopping = False
        self._stop = False
        self._seen_keys: set[str] = {
            r[0] for r in self.db.execute("SELECT k FROM being_feed ORDER BY at DESC LIMIT 400")
        }
        self._active_stream_cursor: int = 0
        self._active_stream_id: str = ""
        self._active_accumulated: str = ""
        self._active_pushed_len: int = 0
        self.last_interrupt: dict | None = None

    def _emit_stream_delta(self, full_text: str, *, scene_id: str = "", force: bool = False) -> None:
        """将 Being 正在实时输出的新增正文增量广播给语音模型，保证语音模型实时“看得见”。"""
        if len(full_text) <= self._active_pushed_len:
            return
        delta = full_text[self._active_pushed_len :]
        if not force and len(delta) < 120 and ("\n" not in delta or len(delta) < 40):
            return
        self._active_pushed_len = len(full_text)
        self._broadcast(
            {
                "type": "being_stream_chunk",
                "scene_id": scene_id,
                "chunk": delta[:1500],
            }
        )

    # -------------------- 订阅与广播 --------------------

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=120)
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)

    def _broadcast(self, event: dict) -> None:
        for q in list(self.subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass

    def register_chat_task(self, task: asyncio.Task | None) -> None:
        if task is not None:
            self._chat_tasks.add(task)
            task.add_done_callback(self._chat_tasks.discard)

    def unregister_chat_task(self, task: asyncio.Task | None) -> None:
        if task is not None:
            self._chat_tasks.discard(task)

    def _has_local_active_task(self) -> bool:
        return any(not t.done() for t in self._query_tasks) or any(not t.done() for t in self._chat_tasks)

    def broadcast_status(self) -> None:
        self._broadcast({"type": "being_status", "status": self.status()})

    # -------------------- 生命周期 --------------------

    async def lifecycle(self, app):
        self._stop = False
        self._poll_task = asyncio.create_task(self._poll_loop())
        yield
        self._stop = True
        tasks = [t for t in (self._poll_task, *self._query_tasks, *self._chat_tasks) if t and not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # -------------------- 读取接口 --------------------

    def status(self) -> dict:
        return {
            "has_token": bool(self.token_getter()),
            "active": self.active_state["active"],
            "stream_status": self.active_state["status"],
            "detail": self.active_state["detail"],
            "partial_text": self.active_state["partial_text"][-600:],
            "query": self.active_state["query"],
            "scene_id": self.active_state["scene_id"],
            "updated_at": self.active_state["updated_at"],
            "last_poll_at": self.last_poll_at,
            "last_error": self.last_error,
            "last_interrupt": self.last_interrupt,
        }

    def feed(self, *, scene: str = "", limit: int = 80) -> dict:
        if scene:
            rows = self.db.execute(
                "SELECT k,seq,at,scene_id,scene_label,role,sender,content FROM being_feed WHERE scene_id=? ORDER BY at DESC, seq DESC LIMIT ?",
                (scene, limit),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT k,seq,at,scene_id,scene_label,role,sender,content FROM being_feed ORDER BY at DESC, seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
        scenes = [
            {"scene_id": r[0], "scene_label": r[1], "count": r[2]}
            for r in self.db.execute(
                "SELECT scene_id, MAX(scene_label), COUNT(*) FROM being_feed GROUP BY scene_id ORDER BY MAX(at) DESC LIMIT 40"
            ).fetchall()
        ]
        return {
            "items": [dict(r) for r in rows],
            "scenes": scenes,
            "status": self.status(),
        }

    def recent_all_scenes_summary(self, limit: int = 30) -> list[dict]:
        rows = self.db.execute(
            "SELECT scene_id,scene_label,role,sender,content,at FROM being_feed ORDER BY at DESC, seq DESC LIMIT ?",
            (limit,),
        ).fetchall()
        out = []
        for r in reversed(rows):
            content = str(r["content"] or "")
            if "/being-callback/" in content or '"export_id"' in content:
                continue
            out.append(
                {
                    "scene": r["scene_label"] or r["scene_id"] or "主会话",
                    "role": r["role"],
                    "from": r["sender"],
                    "content": content[:500],
                }
            )
        return out

    # -------------------- 存储与增量同步 --------------------

    def _upsert_messages(self, messages: list[dict], *, emit_ambient: bool = True) -> list[dict]:
        newly_added: list[dict] = []
        with self.db:
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                content = msg.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                # 过滤内部回调/导出协议噪音
                sid = str(msg.get("scene_id") or "")
                if sid.startswith("loom-export-") or "/being-callback/" in content:
                    continue
                if content.startswith("[Loom Gemini 同步 "):
                    continue
                k = _msg_key(msg)
                ts = _parse_ts(msg.get("at") or msg.get("created_at") or msg.get("timestamp"))
                seq = msg.get("seq") if isinstance(msg.get("seq"), int) else None
                role = str(msg.get("role") or "")
                sender = str(msg.get("from") or "")
                label = _scene_label(msg)
                is_new = k not in self._seen_keys
                self.db.execute(
                    """INSERT INTO being_feed(k,seq,at,scene_id,scene_label,role,sender,content)
                       VALUES(?,?,?,?,?,?,?,?)
                       ON CONFLICT(k) DO UPDATE SET content=excluded.content, at=MAX(being_feed.at, excluded.at)""",
                    (k, seq, ts, sid, label, role, sender, content[:12000]),
                )
                if is_new:
                    self._seen_keys.add(k)
                    item = {
                        "k": k,
                        "seq": seq,
                        "at": ts,
                        "scene_id": sid,
                        "scene_label": label,
                        "role": role,
                        "sender": sender,
                        "content": content[:2000],
                    }
                    newly_added.append(item)

        if emit_ambient and newly_added:
            # 只把新出现的 Being 回复/他场景消息作为 ambient 上下文广播给语音模型
            interesting = [m for m in newly_added if m["role"] in ("assistant", "being", "user")]
            if interesting:
                self._broadcast({"type": "being_ambient", "items": interesting[-6:]})
        return newly_added

    async def _poll_loop(self):
        first_poll = True
        while not self._stop:
            token = self.token_getter().strip()
            if not token:
                self.last_error = ""
                await asyncio.sleep(3.0)
                continue

            try:
                http: aiohttp.ClientSession = self.app["http"]
                # 1. 拉取 Being 全场景最新历史
                async with http.get(
                    f"{self.base_url}/api/history",
                    params={"token": token, "limit": 80},
                    timeout=aiohttp.ClientTimeout(total=12),
                ) as res:
                    if res.status == 200:
                        data = await res.json(content_type=None)
                        msgs = data.get("messages") if isinstance(data, dict) else []
                        if isinstance(msgs, list):
                            self._upsert_messages(msgs, emit_ambient=not first_poll)
                        self.last_poll_at = time.time()
                        self.last_error = ""
                        first_poll = False
                    elif res.status in (401, 403):
                        self.last_error = "Being Token 无效（HTTP 403）"

                # 2. 如果当前不是本地直接发起的 SSE 查询，则探测 Being /api/stream/active（捕获其他场景或子代理回调流）
                if not self._has_local_active_task():
                    async with http.get(
                        f"{self.base_url}/api/stream/active",
                        params={"token": token, "after": self._active_stream_cursor},
                        timeout=aiohttp.ClientTimeout(total=8),
                    ) as res:
                        if res.status in (204, 404):
                            if self.active_state["active"]:
                                prev_text = self._active_accumulated.strip()
                                prev_scene = self.active_state["scene_id"]
                                if prev_text:
                                    self._emit_stream_delta(prev_text, scene_id=prev_scene, force=True)
                                    # 轮询到的其他平台流结束：只静默同步背景上下文，不触发语音模型主动开口复述
                                    self._broadcast(
                                        {
                                            "type": "being_ambient",
                                            "items": [
                                                {
                                                    "scene_id": prev_scene,
                                                    "scene_label": _scene_label(prev_scene),
                                                    "role": "assistant",
                                                    "content": prev_text,
                                                }
                                            ],
                                        }
                                    )
                                self.active_state.update(active=False, status="idle", detail="", partial_text="", updated_at=time.time())
                                self._active_stream_id = ""
                                self._active_stream_cursor = 0
                                self._active_accumulated = ""
                                self._active_pushed_len = 0
                                self._broadcast({"type": "being_status", "status": self.status()})
                        elif res.status == 200:
                            active = await res.json(content_type=None)
                            if isinstance(active, dict) and active:
                                sid = str(active.get("stream_id") or "")
                                scene_id = str(active.get("scene_id") or "")
                                if sid != self._active_stream_id:
                                    self._active_stream_id = sid
                                    self._active_stream_cursor = 0
                                    self._active_accumulated = ""
                                    self._active_pushed_len = 0
                                events = active.get("events") or []
                                pieces = []
                                for ev in events:
                                    seq = ev.get("seq", 0)
                                    if isinstance(seq, int) and seq > self._active_stream_cursor:
                                        self._active_stream_cursor = seq
                                    et = ev.get("event")
                                    ed = ev.get("data") or {}
                                    if et == "content_block_delta":
                                        txt = (ed.get("delta") or {}).get("text", "")
                                        if txt:
                                            pieces.append(txt)
                                            self.active_state["status"] = "streaming"
                                    elif et in ("thinking", "reasoning"):
                                        self.active_state["status"] = "thinking"
                                        self.active_state["detail"] = "Being 正在深度思考…"
                                    elif et == "tool_use":
                                        tname = ed.get("name") or (ed.get("tool") or {}).get("name") or ""
                                        self.active_state["detail"] = f"调用工具 {tname}".strip()
                                        self.active_state["status"] = "tool"
                                        self._broadcast({"type": "being_progress", "detail": f"Being 正在调用 {tname or '工具'}"})
                                    elif et == "tool_result":
                                        self.active_state["status"] = "thinking"
                                        self.active_state["detail"] = "工具返回结果，Being 正在整理…"
                                if pieces:
                                    self._active_accumulated += "".join(pieces)
                                    self._emit_stream_delta(self._active_accumulated, scene_id=scene_id, force=False)
                                finished = bool(active.get("finished"))
                                self.active_state.update(
                                    active=not finished,
                                    stream_id=sid,
                                    scene_id=scene_id,
                                    status="idle" if finished else (self.active_state["status"] if self.active_state["status"] != "idle" else "streaming"),
                                    partial_text=self._active_accumulated[-2000:] if not finished else "",
                                    updated_at=time.time(),
                                )
                                self._broadcast({"type": "being_status", "status": self.status()})
                                if finished:
                                    full_text = self._active_accumulated.strip()
                                    if full_text:
                                        self._emit_stream_delta(full_text, scene_id=scene_id, force=True)
                                        # 轮询到的其他平台流结束：只静默同步背景上下文，不触发语音模型主动开口复述
                                        self._broadcast(
                                            {
                                                "type": "being_ambient",
                                                "items": [
                                                    {
                                                        "scene_id": scene_id,
                                                        "scene_label": _scene_label(scene_id),
                                                        "role": "assistant",
                                                        "content": full_text,
                                                    }
                                                ],
                                            }
                                        )
                                    self._active_stream_id = ""
                                    self._active_stream_cursor = 0
                                    self._active_accumulated = ""
                                    self._active_pushed_len = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = _safe_error_text(exc)

            await asyncio.sleep(2.0)

    # -------------------- 提交查询并消费原生 SSE 流 --------------------

    async def submit_query(self, query: str, *, scene_id: str = "loom-desktop", source: str = "voice") -> dict:
        token = self.token_getter().strip()
        if not token:
            raise ValueError("尚未配置 Being Token，无法提交后台查询")
        q = (query or "").strip()
        if not q:
            raise ValueError("查询内容不能为空")

        if self._query_task and not self._query_task.done():
            # 允许插话/排队：等待极短时间或直接并发提交到 Being
            pass

        self._active_accumulated = ""
        self._active_pushed_len = 0
        self.active_state.update(
            active=True,
            stream_id="",
            scene_id=scene_id,
            status="thinking",
            detail="已提交给后台 Being，正在思考…",
            partial_text="",
            query=q[:300],
            started_at=time.time(),
            updated_at=time.time(),
        )
        self._broadcast({"type": "being_status", "status": self.status()})

        task = asyncio.create_task(self._run_sse_query(token, q, scene_id=scene_id, source=source))
        self._query_task = task
        self._query_tasks.add(task)
        task.add_done_callback(self._query_tasks.discard)
        return {"accepted": True, "query": q, "scene_id": scene_id}

    async def _run_sse_query(self, token: str, query: str, *, scene_id: str, source: str) -> None:
        http: aiohttp.ClientSession = self.app["http"]
        pieces: list[str] = []
        body = {
            "message": query,
            "scene_id": scene_id,
            "scene_meta": {
                "client": f"loom-desktop/{source}",
                "scene_label": "桌面端语音" if source == "voice" else "桌面端直连",
            },
        }
        try:
            async with http.post(
                f"{self.base_url}/api/chat/stream",
                params={"token": token},
                json=body,
                headers={"Accept": "text/event-stream", "Content-Type": "application/json"},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=240),
            ) as res:
                if res.status == 202:
                    self.active_state.update(status="thinking", detail="Being 已受理，排队处理中…", updated_at=time.time())
                    self._broadcast({"type": "being_status", "status": self.status()})
                    return
                if res.status != 200 or "text/event-stream" not in (res.content_type or ""):
                    err_txt = (await res.text())[:300]
                    raise RuntimeError(f"Being 返回 HTTP {res.status}: {err_txt}")

                ev_name = ""
                data_lines: list[str] = []

                async def flush_event():
                    nonlocal ev_name, data_lines
                    if not data_lines:
                        ev_name = ""
                        return
                    raw = "\n".join(data_lines)
                    etype = ev_name or "message"
                    ev_name = ""
                    data_lines = []
                    try:
                        payload = json.loads(raw)
                    except ValueError:
                        return
                    if not isinstance(payload, dict):
                        return

                    if etype == "meta" and payload.get("stream_id"):
                        self.active_state["stream_id"] = str(payload["stream_id"])
                    elif etype in ("thinking", "reasoning"):
                        self.active_state.update(status="thinking", detail="Being 正在深度思考…", updated_at=time.time())
                        self._broadcast({"type": "being_status", "status": self.status()})
                    elif etype == "tool_use":
                        tname = payload.get("name") or (payload.get("tool") or {}).get("name") or "工具"
                        self.active_state.update(status="tool", detail=f"Being 正在调用 {tname}…", updated_at=time.time())
                        self._broadcast({"type": "being_status", "status": self.status()})
                        self._broadcast({"type": "being_progress", "query": query, "detail": f"正在调用 {tname}"})
                    elif etype == "tool_result":
                        self.active_state.update(status="thinking", detail="工具返回结果，Being 正在整理…", updated_at=time.time())
                        self._broadcast({"type": "being_status", "status": self.status()})
                    elif etype == "content_block_delta":
                        delta = payload.get("delta") or {}
                        txt = delta.get("text") if isinstance(delta, dict) else None
                        if isinstance(txt, str) and txt:
                            pieces.append(txt)
                            full = "".join(pieces)
                            self.active_state.update(
                                status="streaming",
                                detail="Being 正在生成回复…",
                                partial_text=full[-2000:],
                                updated_at=time.time(),
                            )
                            self._emit_stream_delta(full, scene_id=scene_id, force=False)
                            self._broadcast({"type": "being_status", "status": self.status()})
                    elif etype == "error":
                        err = payload.get("error") or payload
                        msg = err.get("message") if isinstance(err, dict) else str(err)
                        raise RuntimeError(msg or "Being 执行流返回错误")

                async for raw_line in res.content:
                    line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                    if not line:
                        await flush_event()
                    elif line.startswith("event:"):
                        ev_name = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip(" "))
                await flush_event()

            final_text = "".join(pieces).strip()
            self.active_state.update(
                active=False,
                status="idle",
                detail="",
                partial_text="",
                updated_at=time.time(),
            )
            self._broadcast({"type": "being_status", "status": self.status()})
            if final_text:
                # 立即写入本地全场景 feed，避免等下次轮询
                self._upsert_messages(
                    [
                        {
                            "id": f"local-reply-{int(time.time() * 1000)}",
                            "at": time.time(),
                            "scene_id": scene_id,
                            "scene_meta": {"scene_label": "桌面端语音" if source == "voice" else "桌面端直连"},
                            "role": "assistant",
                            "content": final_text,
                        }
                    ],
                    emit_ambient=False,
                )
                self._broadcast(
                    {
                        "type": "being_reply",
                        "origin": "direct_query",
                        "scene_id": scene_id,
                        "query": query,
                        "text": final_text,
                    }
                )
        except asyncio.CancelledError:
            if not self._stopping:
                self.active_state.update(active=False, status="idle", detail="已停止", partial_text="", updated_at=time.time())
                self._broadcast({"type": "being_status", "status": self.status()})
            raise
        except Exception as exc:
            self.active_state.update(active=False, status="idle", detail="", partial_text="", updated_at=time.time())
            self._broadcast({"type": "being_status", "status": self.status()})
            self._broadcast({"type": "being_error", "query": query, "error": str(exc)})

    async def stop_being(self) -> dict:
        token = self.token_getter().strip()
        was_active = bool(self.active_state.get("active"))
        stream_id = str(self.active_state.get("stream_id") or self._active_stream_id or "").strip()
        local_tasks = [t for t in (*self._query_tasks, *self._chat_tasks) if t and not t.done()]
        self._stopping = True
        try:
            for t in local_tasks:
                t.cancel()
            if local_tasks:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*local_tasks, return_exceptions=True),
                        timeout=2.0,
                    )
                except asyncio.TimeoutError:
                    pass
            local_still_running = sum(1 for t in local_tasks if not t.done())
            self._active_stream_id = ""
            self._active_stream_cursor = 0
            self._active_accumulated = ""
            self._active_pushed_len = 0

            if not token:
                receipt = {
                    "at": time.time(),
                    "ok": local_still_running == 0,
                    "stopped": False,
                    "local_cancelled": len(local_tasks),
                    "local_still_running": local_still_running,
                    "upstream_stopped": False,
                    "upstream_status": None,
                    "note": "未配置 Being Token",
                }
                self.last_interrupt = receipt
                if local_tasks and local_still_running == 0:
                    self.active_state.update(active=False, status="idle", detail="", partial_text="", updated_at=time.time())
                    self.broadcast_status()
                return receipt

            if not was_active and not stream_id and not local_tasks:
                receipt = {
                    "at": time.time(),
                    "ok": True,
                    "stopped": False,
                    "local_cancelled": 0,
                    "local_still_running": 0,
                    "upstream_stopped": False,
                    "upstream_status": None,
                    "note": "Being 当前空闲",
                }
                self.last_interrupt = receipt
                return receipt

            probe_state = "not_needed"
            probe_error = ""
            if not stream_id:
                try:
                    async with self.app["http"].get(
                        f"{self.base_url}/api/stream/active",
                        params={"token": token, "after": 0},
                        timeout=aiohttp.ClientTimeout(total=2),
                    ) as active_res:
                        if active_res.status in (204, 404):
                            probe_state = "none"
                        elif active_res.status == 200:
                            active_data = await active_res.json(content_type=None)
                            if isinstance(active_data, dict):
                                sid = str(active_data.get("stream_id") or "").strip()
                                if sid and not active_data.get("finished"):
                                    stream_id = sid
                                    probe_state = "found"
                                else:
                                    probe_state = "none"
                            else:
                                probe_state = "none"
                        else:
                            probe_state = "error"
                            probe_error = f"探测活跃流失败（HTTP {active_res.status}）"
                except Exception as exc:
                    probe_state = "error"
                    probe_error = f"探测活跃流异常（{_safe_error_text(exc)}）"

            if not stream_id and local_tasks and local_still_running == 0:
                if probe_state == "none":
                    self.last_error = ""
                    self.active_state.update(
                        active=False,
                        status="idle",
                        stream_id="",
                        detail="",
                        partial_text="",
                        updated_at=time.time(),
                    )
                    receipt = {
                        "at": time.time(),
                        "ok": True,
                        "stopped": True,
                        "local_cancelled": len(local_tasks),
                        "local_still_running": 0,
                        "upstream_stopped": False,
                        "upstream_status": None,
                        "upstream_probe": "none",
                        "note": "本地流已取消且上游确认无活跃流",
                    }
                    self.last_interrupt = receipt
                    self.broadcast_status()
                    return receipt
                # 无法证明上游已终止（探测失败/异常）：绝不伪报 stopped=true 或假 idle
                self.last_error = probe_error or "无法确认上游流是否已终止"
                receipt = {
                    "at": time.time(),
                    "ok": False,
                    "stopped": False,
                    "local_cancelled": len(local_tasks),
                    "local_still_running": 0,
                    "upstream_stopped": False,
                    "upstream_status": None,
                    "upstream_probe": probe_state,
                    "error": self.last_error,
                }
                self.last_interrupt = receipt
                self.broadcast_status()
                return receipt

            try:
                stop_payload = {"stream_id": stream_id} if stream_id else {}
                async with self.app["http"].post(
                    f"{self.base_url}/api/stop",
                    params={"token": token},
                    json=stop_payload,
                    timeout=aiohttp.ClientTimeout(total=8),
                ) as res:
                    raw_text = ""
                    res_data = None
                    try:
                        raw_text = await res.text()
                        if raw_text.strip():
                            res_data = json.loads(raw_text)
                    except ValueError:
                        res_data = None

                    if res.status >= 400:
                        upstream_ok = False
                        err_msg = ""
                        if isinstance(res_data, dict):
                            err_msg = str(res_data.get("error") or res_data.get("detail") or res_data.get("message") or "").strip()
                        self.last_error = f"停止请求失败（HTTP {res.status}{': ' + err_msg[:80] if err_msg else ''}）"
                    elif isinstance(res_data, dict):
                        explicit_fail = (
                            res_data.get("ok") is False
                            or res_data.get("stopped") is False
                            or bool(res_data.get("error"))
                            or str(res_data.get("status") or "").lower() in ("failed", "error", "denied")
                        )
                        upstream_ok = not explicit_fail
                        if explicit_fail:
                            err_msg = str(res_data.get("error") or res_data.get("detail") or res_data.get("status") or "响应拒绝停止").strip()
                            self.last_error = f"停止未生效（{err_msg[:100]}）"
                    elif not raw_text.strip():
                        upstream_ok = True
                    else:
                        upstream_ok = False
                        self.last_error = "停止请求返回非预期非 JSON 响应"

                    if "token=" in self.last_error:
                        import re
                        self.last_error = re.sub(r"token=[^&\s'\"]+", "token=[REDACTED]", self.last_error)

                    if upstream_ok:
                        self.last_error = ""
                        self.active_state.update(
                            active=False,
                            status="idle",
                            stream_id="",
                            detail="",
                            partial_text="",
                            updated_at=time.time(),
                        )
                    receipt = {
                        "at": time.time(),
                        "ok": upstream_ok and local_still_running == 0,
                        "stopped": upstream_ok,
                        "local_cancelled": len(local_tasks),
                        "local_still_running": local_still_running,
                        "upstream_stopped": upstream_ok,
                        "upstream_status": res.status,
                        "upstream_probe": probe_state,
                        **({"upstream_ack": res_data.get("status") or res_data.get("stopped")} if isinstance(res_data, dict) and upstream_ok else {}),
                        **({"error": self.last_error} if not upstream_ok else {}),
                    }
                    self.last_interrupt = receipt
                    self.broadcast_status()
                    return receipt
            except Exception as exc:
                safe_err = _safe_error_text(exc)
                self.last_error = f"停止请求异常（{safe_err}）"
                receipt = {
                    "at": time.time(),
                    "ok": False,
                    "stopped": False,
                    "local_cancelled": len(local_tasks),
                    "local_still_running": local_still_running,
                    "upstream_stopped": False,
                    "upstream_status": None,
                    "error": self.last_error,
                }
                self.last_interrupt = receipt
                self.broadcast_status()
                return receipt
        finally:
            self._stopping = False
