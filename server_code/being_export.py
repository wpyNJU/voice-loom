"""由 Being 直接输出上下文；按请求编号回收异步历史回复。"""
import asyncio
import hashlib
import json
import time
import uuid

import aiohttp


class BeingExport:
    def __init__(self, app):
        self.app = app
        self.db = app["db"]
        self.jobs = set()
        self.db.execute("""CREATE TABLE IF NOT EXISTS being_exports(
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, created REAL NOT NULL,
            state TEXT NOT NULL, data BLOB, error TEXT)""")
        if "identity" not in {r[1] for r in self.db.execute("PRAGMA table_info(being_exports)")}:
            self.db.execute("ALTER TABLE being_exports ADD COLUMN identity BLOB")

    async def close(self):
        for job in self.jobs:
            job.cancel()
        await asyncio.gather(*self.jobs, return_exceptions=True)

    def latest(self, token):
        owner = hashlib.sha256(token.encode()).hexdigest()
        return self.db.execute("SELECT * FROM being_exports WHERE owner=? ORDER BY created DESC LIMIT 1",
                               (owner,)).fetchone()

    def saved(self, token):
        owner = hashlib.sha256(token.encode()).hexdigest()
        return self.db.execute("SELECT * FROM being_exports WHERE owner=? AND data IS NOT NULL ORDER BY created DESC LIMIT 1",
                               (owner,)).fetchone()

    def start(self, req):
        token = req["token"]
        row = self.latest(token)
        if row and row["state"] == "waiting" and time.time() - row["created"] < 900:
            return self.describe(row)
        export_id = uuid.uuid4().hex
        owner = hashlib.sha256(token.encode()).hexdigest()
        with self.db:
            self.db.execute("INSERT INTO being_exports(id,owner,created,state) VALUES(?,?,?,'waiting')",
                            (export_id, owner, time.time()))
        job = asyncio.create_task(self.submit(req, export_id))
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)
        return self.describe(self.latest(token))

    def accept(self, export_id, text, token):
        if not isinstance(text, str):
            return False
        raw = text.strip()
        if raw.startswith('```') and raw.endswith('```'):
            raw = raw.partition('\n')[2][:-3].strip()
        try:
            value = json.loads(raw)
        except ValueError:
            return False
        if not isinstance(value, dict) or value.get("export_id") != export_id:
            return False
        if token in raw or "/being-callback/" in raw:
            self.fail(export_id, "导出包含接入凭据，未保存")
            return True
        instructions = value.get("instructions")
        context = value.get("context")
        if not isinstance(instructions, str) or not isinstance(context, (dict, list, str)) or not context:
            self.fail(export_id, "Being 返回的导出缺少上下文或角色配置字段")
            return True
        persona = value.get("persona")
        has_role = isinstance(persona, dict) and isinstance(persona.get("role"), str) and persona["role"].strip()
        state = "reported_complete" if value.get("complete") is True and instructions.strip() and has_role and not value.get("missing") else "partial"
        with self.db:
            self.db.execute("UPDATE being_exports SET state=?,data=? WHERE id=? AND state='waiting'",
                            (state, self.app["box"].encrypt(raw.encode()), export_id))
        return True

    def fail(self, export_id, reason):
        with self.db:
            self.db.execute("UPDATE being_exports SET state='failed',error=? WHERE id=? AND state='waiting'",
                            (reason, export_id))

    async def load_identity(self, req, row):
        if row is None or row["identity"] is not None:
            return
        try:
            status = await asyncio.wait_for(self.app["fast"].read(req, "/api/status"), 5)
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return
        identity = {key:status[key] for key in ("being_name","human_name","being_id")
                    if isinstance(status.get(key), str) and status[key].strip()}
        if identity:
            identity["source"] = "/api/status"
            encrypted = self.app["box"].encrypt(json.dumps(identity, ensure_ascii=False).encode())
            with self.db:
                self.db.execute("UPDATE being_exports SET identity=? WHERE id=? AND owner=? AND identity IS NULL",
                                (encrypted, row["id"], row["owner"]))

    async def submit(self, req, export_id):
        await self.load_identity(req, self.db.execute("SELECT * FROM being_exports WHERE id=?", (export_id,)).fetchone())
        msg = (f"[Loom 上下文导出 {export_id}]\n先导出你自己的角色与设定。请从你已有的身份卡、设定、记忆和双方约定中核实。"
               "在 persona 对象中分别填写 name（你自己的名字）、role（你是谁、与用户的关系）、"
               "user_address（平时如何称呼用户）、speaking_style（口吻、口头禅）、standing_rules（长期约定）。"
               "使用你有依据的公开自我描述或约定；没有依据的项填空字符串，并在 missing 说明。"
               "即使拿不到系统提示词原文，也请独立填写能确认的 persona 字段。"
               "请直接在当前对话输出本 Being 可交接给同一用户的完整上下文。"
               "包含用户配置的身份和说话方式、可共享记忆、当前任务、决策、近期状态及你能导出的对话，保持原文和顺序。"
               "instructions 填用户设置的 Being 角色提示词原文；取不到就留空。不要编造、压缩或用概述替代原文。"
               "排除接入密钥、任务回调凭据、平台内部指令、私有推理和此前的导出副本。"
               "只输出一个 JSON 对象，字段 export_id（本次编号）、persona、instructions、context、complete（布尔值）、"
               "missing（未能导出的内容）。超出可见范围或输出容量时明确标为不完整。")
        body = json.dumps({"message": msg, "scene_id": "loom-export-" + export_id,
                           "scene_meta": {"client": "loom/export", "scene_label": "Being 上下文导出"}}).encode()
        try:
            async with self.app["fast"].upstream(req, "POST", "/api/chat/stream", req["token"], body=body) as res:
                if 400 <= res.status < 500 and res.status != 408:
                    self.fail(export_id, f"Being 拒绝导出（HTTP {res.status}）")
                    return
                if res.status != 200 or res.content_type != "text/event-stream":
                    return
                parts = []
                event = ""
                size = 0
                async for line in res.content:
                    line = line.decode().strip()
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        try:
                            data = json.loads(line[5:])
                        except ValueError:
                            continue
                        if isinstance(data, dict) and (event or data.get("type")) == "content_block_delta":
                            delta = data.get("delta") or {}
                            text = delta.get("text") if isinstance(delta, dict) else None
                            if isinstance(text, str):
                                size += len(text)
                                if size > 4000000:
                                    self.fail(export_id, "导出超过单次接收上限，未保存截断内容")
                                    return
                                parts.append(text)
                    elif not line:
                        event = ""
                if parts:
                    self.accept(export_id, "".join(parts), req["token"])
        except (aiohttp.ClientError, TimeoutError, ValueError):
            # 断线后根据本次编号从 Being 历史回读，不重复发送导出请求。
            pass

    def describe(self, row):
        if row is None:
            return {"state": "none"}
        result = {"state": row["state"], "id": row["id"], "created": row["created"]}
        if row["data"]:
            result["export"] = json.loads(self.app["box"].decrypt(row["data"]))
            if row["identity"]:
                result["export"]["identity"] = json.loads(self.app["box"].decrypt(row["identity"]))
        if row["error"]:
            result["error"] = row["error"]
        return result

    async def status(self, req):
        token = req["token"]
        row = self.latest(token)
        if row and row["data"] and row["identity"] is None:
            await self.load_identity(req, row)
            row = self.latest(token)
        if row and row["state"] == "waiting":
            try:
                history = await self.app["fast"].read(req, "/api/history", {"limit": 100})
                for m in reversed(history.get("messages", [])):
                    if m.get("role") in ("assistant", "being") and self.accept(row["id"], m.get("content"), token):
                        break
            except (aiohttp.ClientError, TimeoutError, ValueError):
                pass
            if time.time() - row["created"] > 900:
                self.fail(row["id"], "等待 15 分钟仍未收到可验证编号的完整回复")
            row = self.latest(token)
        return self.describe(row)
