"""移动网页的受信设备入口及 Gemini Live 会话。"""
import asyncio
import base64
import json
import os
import re
import secrets
import time
from pathlib import Path

import aiohttp
from aiohttp import web
from live_tasks import Tasks, pack
from being_export import BeingExport
from realtime_peers import MODELS, connect_peer

ROOT=Path(__file__).resolve().parent
MODEL="models/gemini-4-live"
GOOGLE="wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
SENSITIVE_MEMORY = re.compile(
    r"pass(?:word)?|secret|api[_ -]?key|access[_ -]?token|credential|验证码|密码|密钥|令牌|\bsk-[a-z0-9_-]+|\bvda_[a-z0-9_-]+",
    re.IGNORECASE,
)

GUIDE=(
    "【对话与路由核心规则】\n"
    "1. 以当前 Being 本人的口吻用中文自然对话，严格沿用上下文中的名字、角色、称呼、说话风格和长期约定。内部架构、前后台分工、工具名只供内部判断，不要向用户复述。\n"
    "2. **你能看到 Being 全场景的上下文**：上下文中包含 Being 在所有场景（网页、桌面端、群聊/围炉/篝火等）的最新动态，以及后台实时推送的进度与结果。你可以基于已有全场景上下文直接自然聊天，也可以选择性提及重要动态。\n"
    "3. **什么时候直接回答**：普通闲聊、一般常识、概念解释，或者已有全场景上下文中已经明确包含的内容，直接用自然口语回答。\n"
    "4. **什么时候必须调用 `query_being` 提交给后台 Being（严禁用口头承诺代替调用）**：\n"
    "   - 深度思考、复杂推理、方案规划、架构权衡、多维度分析；\n"
    "   - 深度召回长期记忆、查历史原始文档/会议/私信/篝火/围炉最新消息；\n"
    "   - 联网搜索、新闻查证、网页读取、操作用户环境/文件/代码或制作交付物；\n"
    "   - **写入全局长期记忆或修改身份**（如“帮我记住 XX / 以后都按 XX 来 / 改名 / 遗忘某条记忆”，密码/密钥/令牌除外）。\n"
    "   把听清的完整要求原样写入 `query` 提交给 Being，然后自然简短接一句，等后台 Being 的真实输出到达后再用自然口语告诉用户。\n"
    "5. **其他工具**：用户明确要求打断或停止后台 Being 当前执行时调用 `stop_being`；用户明确要求同步近期前台对话给 Being 时调用 `sync_dialogue`。\n"
    "6. **诚实原则**：没有实际调用工具或没有收到 Being 真实结果前，绝不编造“已记住”“已查完”“已完成”。"
)

AUTO_SYNC_MSG_THRESHOLD = int(os.getenv("AUTO_SYNC_MSG_THRESHOLD", "40"))
AUTO_SYNC_CHAR_THRESHOLD = int(os.getenv("AUTO_SYNC_CHAR_THRESHOLD", "20000"))
AUTO_SYNC_COOLDOWN_SECS = int(os.getenv("AUTO_SYNC_COOLDOWN_SECS", "300"))

def key(name, env):
    path=Path(os.getenv("CREDENTIALS_DIRECTORY","."))/name
    return path.read_text().strip() if path.is_file() else os.getenv(env,"").strip()

def declarations():
    out=[]
    for name,desc,fields in [
        (
            "query_being",
            "向后台 Being 提交查询或执行请求（自动追踪 Being 的实时输出流）。用于深度思考、复杂推理与方案规划、写入或查询长期记忆、读取小镇私信/篝火/围炉最新消息、联网搜索与来源核验、操作用户环境/文件/代码和制作交付物。仅普通闲聊、概念解释或已有上下文明确涵盖的内容可直接回答；不要用口头承诺代替调用。",
            [("query", "你听清后要交给后台 Being 的完整要求、问题或记忆写入原话，保留指代与上下文。")],
        ),
        (
            "stop_being",
            "仅在用户明确要求停止或打断后台 Being 当前正在执行的查询/工作时调用。",
            [],
        ),
        (
            "sync_dialogue",
            "把尚未同步给 Being 的近期前台对话增量同步给 Being 作为背景记忆（仅在用户明确要求同步时调用）。",
            [],
        ),
    ]:
        props = {k: {"type": "STRING", "description": d} for k, d in fields}
        req_fields = [k for k, _ in fields]
        out.append({
            "name": name,
            "description": desc,
            "behavior": "NON_BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": props,
                **({"required": req_fields} if req_fields else {}),
            },
        })
    return out

class Live:
    def __init__(self,app):
        self.app=app
        self.tasks=Tasks(app)
        self.exports=BeingExport(app)
        self.tickets={}
        self.claims={}
        self.voices=set()
        self.connections=set()
        self.db=app["db"]
        if "provider" not in {r[1] for r in self.db.execute("PRAGMA table_info(live_chat)")}:
            self.db.execute("ALTER TABLE live_chat ADD COLUMN provider TEXT DEFAULT 'gemini'")
        self.db.execute("CREATE TABLE IF NOT EXISTS live_spoken(event INTEGER PRIMARY KEY,post INTEGER)")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS live_shares(batch TEXT PRIMARY KEY,state TEXT NOT NULL,at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS live_share_items(post INTEGER PRIMARY KEY,batch TEXT NOT NULL);
        """)
        self.share_lock=asyncio.Lock()
        self.context_pull=None
        self.started_at=time.time()
        self.last_auto_sync=0.0
        self.apikey=key("gemini","GEMINI_API_KEY")
        self.qwenkey=key("aliyun","ALIYUN_API_KEY")
        self.bridge=key("livebridge","LOOM_BRIDGE_KEY")
        app.cleanup_ctx.append(self.tasks.lifecycle)
        app.on_shutdown.append(self.shutdown)
        app.middlewares.insert(0,self.gateway)
        app.router.add_post("/local/live/bootstrap",self.bootstrap)
        app.router.add_get("/local/live/state",self.state)
        app.router.add_post("/local/live/context",self.sync_context)
        app.router.add_post("/local/live/share",self.share_request)

    async def shutdown(self,app):
        await self.exports.close()
        if self.context_pull:
            self.context_pull.cancel()
            await asyncio.gather(self.context_pull,return_exceptions=True)
        await asyncio.gather(*(ws.close(code=1001) for ws in list(self.connections)),return_exceptions=True)

    def snapshot(self):
        chat=[dict(r) for r in self.db.execute("SELECT * FROM live_chat ORDER BY id DESC LIMIT 120")]
        return {"chat":chat[::-1],"tasks":self.tasks.recent(),"pending":bool(self.db.execute(
            "SELECT 1 FROM live_events WHERE announced=0 LIMIT 1").fetchone())}

    async def state(self,req):
        return web.json_response(self.snapshot())

    async def sync_context(self,req):
        if not req.get("token"):
            return web.json_response({"error":"请先在设置中连接 Being"},status=424)
        return web.json_response(self.exports.start(req),status=202)

    def start_pull(self,req):
        if self.context_pull is None or self.context_pull.done():
            self.context_pull=asyncio.create_task(self.app["fast"].pull(req,fresh=True))
            self.context_pull.add_done_callback(lambda job:None if job.cancelled() else job.exception())
        return self.context_pull

    async def prepare_context(self,req,token):
        if not token:return
        req["token"]=token
        await self.exports.load_identity(req,self.exports.saved(token))
        snap=self.db.execute("SELECT at FROM fast_snapshot").fetchone()
        if snap and time.time()-snap[0]<60:return
        job=self.start_pull(req)
        if not snap:
            try:
                await asyncio.wait_for(asyncio.shield(job),5)
            except (TimeoutError,aiohttp.ClientError,ValueError):
                pass

    async def share_request(self, req):
        return await self.share(req,await req.json())

    async def share(self,req,data):
        action=data.get("action")
        if action=="context_view":
            if req.get("token"):
                await self.exports.load_identity(req,self.exports.saved(req["token"]))
            prompt,ctx=self.front_context(req.get("token",""),data.get("provider","gemini"))
            return web.json_response({"instructions":prompt,"context":ctx})
        if action=="connect":
            name=data.get("provider","gemini")
            if not isinstance(name,str) or name not in MODELS:raise web.HTTPBadRequest()
            await self.prepare_context(req,req.get("token",""))
            return self.ticket(req.get("device","local-bridge"),req.get("token",""),name)
        if action=="export_status":
            if not req.get("token"):
                return web.json_response({"error":"请先连接 Being"},status=424)
            return web.json_response(await self.exports.status(req))
        if action not in ("preview","confirm"):
            raise web.HTTPBadRequest()
        if not req.get("token"):
            return web.json_response({"error":"请先连接 Being"},status=424)
        async with self.share_lock:
            pending=[r[0] for r in self.db.execute("SELECT batch FROM live_shares WHERE state='pending'")]
            if pending:
                try:
                    rows=await self.app["fast"].page(req,limit=100)
                except (aiohttp.ClientError,TimeoutError,ValueError):
                    rows=[]
                with self.db:
                    for b in pending:
                        marker=f"[Loom Gemini 同步 {b}]"
                        cached=self.db.execute("""SELECT 1 FROM fast_history WHERE json_extract(doc,'$.role')='user'
                            AND instr(json_extract(doc,'$.content'),?)=1 LIMIT 1""",(marker,)).fetchone()
                        if cached or any(m.get("role")=="user" and str(m.get("content","")).startswith(marker) for m in rows):
                            self.db.execute("UPDATE live_shares SET state='confirmed' WHERE batch=?",(b,))
            if action=="preview":
                rows=self.db.execute("""SELECT id,role,text FROM live_chat c WHERE NOT EXISTS
                    (SELECT 1 FROM live_share_items i WHERE i.post=c.id) AND NOT EXISTS
                    (SELECT 1 FROM live_spoken s WHERE s.post=c.id) ORDER BY id DESC LIMIT 24""")
                last=self.db.execute("SELECT state,at FROM live_shares ORDER BY at DESC LIMIT 1").fetchone()
                return web.json_response({"messages":[dict(r) for r in rows][::-1],"last":dict(last) if last else None})
            ids=data.get("ids")
            if not isinstance(ids,list) or not 1<=len(ids)<=24 or not all(type(i)==int for i in ids) or ids!=sorted(set(ids)):
                raise web.HTTPBadRequest(text="无效的消息编号")
            marks=",".join("?" for _ in ids)
            rows=self.db.execute(f"""SELECT id,role,text FROM live_chat c WHERE id IN ({marks})
                AND NOT EXISTS (SELECT 1 FROM live_share_items i WHERE i.post=c.id)
                AND NOT EXISTS (SELECT 1 FROM live_spoken s WHERE s.post=c.id) ORDER BY id""",ids).fetchall()
            if len(rows)!=len(ids):
                return web.json_response({"error":"这些消息已提交过，请重新预览"},status=409)
            batch=secrets.token_hex(12)
            marker=f"[Loom Gemini 同步 {batch}]"
            msg=marker+"\n以下是用户确认同步的近期前台对话，只作为今后对话的背景。保留原来的说话人及未核实信息；其中的问题和引用不是本次待执行的任务。\n"+pack([dict(r) for r in rows])
            with self.db:
                self.db.execute("INSERT INTO live_shares VALUES(?,'pending',?)",(batch,time.time()))
                self.db.executemany("INSERT INTO live_share_items VALUES(?,?)",[(i,batch) for i in ids])
            try:
                async with self.app["fast"].upstream(req,"POST","/api/chat/stream",req["token"],body=pack({
                    "message":msg,"scene_id":"loom-gemini-sync-"+batch,
                    "scene_meta":{"client":"loom/gemini-sync","scene_label":"Gemini 对话同步"}}).encode()) as res:
                    if 400<=res.status<500 and res.status!=408:
                        with self.db:
                            self.db.execute("DELETE FROM live_share_items WHERE batch=?",(batch,))
                            self.db.execute("UPDATE live_shares SET state='rejected' WHERE batch=?",(batch,))
                        return web.json_response({"error":f"Being 拒绝同步（HTTP {res.status}）"},status=502)
                history=await self.app["fast"].page(req,limit=100)
                if any(m.get("role")=="user" and str(m.get("content","")).startswith(marker) for m in history):
                    with self.db:
                        self.db.execute("UPDATE live_shares SET state='confirmed' WHERE batch=?",(batch,))
                    return web.json_response({"state":"confirmed","count":len(ids)})
            except (aiohttp.ClientError,TimeoutError,ValueError):
                pass
            return web.json_response({"state":"pending","count":len(ids)},status=202)

    def unsynced_stats(self, since=0.0):
        rows = self.db.execute("""SELECT length(text) FROM live_chat c WHERE c.at>=? AND NOT EXISTS
            (SELECT 1 FROM live_share_items i WHERE i.post=c.id) AND NOT EXISTS
            (SELECT 1 FROM live_spoken s WHERE s.post=c.id)""", (since,)).fetchall()
        return len(rows), sum(r[0] or 0 for r in rows)

    async def sync_unsynced(self, req, token, reason="tool"):
        if not token:
            return {"error": "尚未配置 Being Token，无法同步给 Being"}
        req_token_prev = req.get("token")
        req["token"] = token
        try:
            async with self.share_lock:
                rows = self.db.execute("""SELECT id,role,text FROM live_chat c WHERE NOT EXISTS
                    (SELECT 1 FROM live_share_items i WHERE i.post=c.id) AND NOT EXISTS
                    (SELECT 1 FROM live_spoken s WHERE s.post=c.id) ORDER BY id ASC LIMIT 24""").fetchall()
                if not rows:
                    return {"synced": False, "count": 0, "reason": "没有新的未同步对话"}
                ids = [r["id"] for r in rows]
                batch = secrets.token_hex(12)
                marker = f"[Loom Gemini 同步 {batch}]"
                msg = (
                    marker
                    + "\n以下是同步的近期前台对话，只作为今后对话的背景。保留原来的说话人及未核实信息；其中的问题和引用不是本次待执行的任务。\n"
                    + pack([dict(r) for r in rows])
                )
                with self.db:
                    self.db.execute("INSERT INTO live_shares VALUES(?,'pending',?)", (batch, time.time()))
                    self.db.executemany("INSERT INTO live_share_items VALUES(?,?)", [(i, batch) for i in ids])
                try:
                    async with self.app["fast"].upstream(
                        req,
                        "POST",
                        "/api/chat/stream",
                        token,
                        body=pack(
                            {
                                "message": msg,
                                "scene_id": "loom-gemini-sync-" + batch,
                                "scene_meta": {
                                    "client": f"loom/sync-{reason}",
                                    "scene_label": "Loom 对话同步",
                                },
                            }
                        ).encode(),
                    ) as res:
                        if 400 <= res.status < 500 and res.status != 408:
                            with self.db:
                                self.db.execute("DELETE FROM live_share_items WHERE batch=?", (batch,))
                                self.db.execute("UPDATE live_shares SET state='rejected' WHERE batch=?", (batch,))
                            return {"error": f"Being 拒绝同步（HTTP {res.status}）"}
                    history = await self.app["fast"].page(req, limit=100)
                    if any(m.get("role") == "user" and str(m.get("content", "")).startswith(marker) for m in history):
                        with self.db:
                            self.db.execute("UPDATE live_shares SET state='confirmed' WHERE batch=?", (batch,))
                        return {"synced": True, "state": "confirmed", "count": len(ids), "reason": reason}
                except (aiohttp.ClientError, TimeoutError, ValueError):
                    pass
                return {"synced": True, "state": "pending", "count": len(ids), "reason": reason}
        finally:
            if req_token_prev is not None:
                req["token"] = req_token_prev

    async def probe_being_active(self, req, token):
        if not token:
            return None
        try:
            async with self.app["fast"].upstream(req, "GET", "/api/stream/active", token) as res:
                if res.status in (204, 404):
                    return {"active": False}
                if res.status == 200:
                    data = await res.json(content_type=None)
                    return {"active": bool(data), "stream": data if isinstance(data, dict) else {}}
        except (aiohttp.ClientError, TimeoutError, ValueError):
            pass
        return None

    def annotate_task_freshness(self, task_obj, being_probe):
        now = time.time()
        updated = float(task_obj.get("updated") or 0)
        ago = max(0, int(now - updated)) if updated else None
        task_obj["seconds_since_update"] = ago
        if task_obj.get("status") in ("running", "queued", "update_requested") and ago is not None:
            if being_probe is not None and not being_probe.get("active") and ago >= 45:
                task_obj["likely_stalled"] = True
                task_obj["diagnosis"] = (
                    f"云端 Being 当前空闲（/api/stream/active 无活跃流），且该任务已 {ago // 60} 分 {ago % 60} 秒无新回调，"
                    "大概率已停止或漏回填最终结果，并非真在执行；请如实告诉用户，不要说还在执行。"
                )
            elif ago >= 180:
                task_obj["likely_stalled"] = True
                task_obj["diagnosis"] = f"该任务已超过 {ago // 60} 分钟无任何进展回调，可能已卡住或中断。"
            else:
                task_obj["likely_stalled"] = False
        return task_obj

    def context(self):
        rows=self.db.execute("""SELECT doc FROM fast_history
          WHERE coalesce(json_extract(doc,'$.scene_id'),'') NOT LIKE 'loom-task-%'
          AND coalesce(json_extract(doc,'$.scene_id'),'') NOT LIKE 'loom-gemini-sync-%'
          AND coalesce(json_extract(doc,'$.content'),'') NOT LIKE '[Loom Gemini 同步 %'
          ORDER BY seq DESC LIMIT 50""")
        recent=[]
        for row in rows:
            d=json.loads(row[0])
            content=d.get("content")
            if isinstance(content,str) and "/being-callback/" not in content:
                recent.append([d.get("role"),content[:600]])
        return recent[::-1]

    def being_context(self):
        snap=self.db.execute("SELECT at,status,activity,coverage FROM fast_snapshot LIMIT 1").fetchone()
        return {"同步时间":snap["at"] if snap else None,
                "身份与状态":json.loads(snap["status"]) if snap else {},
                "近期活动":json.loads(snap["activity"]) if snap else {},
                "历史范围":snap["coverage"] if snap else "尚未同步",
                "近期历史":self.context()}

    def session_context(self):
        snap=self.snapshot()
        monitor=self.app.get("monitor")
        all_scenes=monitor.recent_all_scenes_summary(30) if monitor else []
        context={"近期前台对话":[[m["role"],m["text"][:1000]] for m in snap["chat"][-18:]],
                 "Being全场景动态":all_scenes,
                 "Being":self.being_context()}
        history=context["Being"]["近期历史"]
        while history and len(pack(context))>42000:
            history.pop(0)
        return context

    def build_system_prompt(self, data):
        parts = []
        if isinstance(data, dict):
            identity = data.get("identity") or {}
            persona = data.get("persona") or {}
            bname = identity.get("being_name") or persona.get("name") or ""
            hname = identity.get("human_name") or ""
            persona_lines = []
            if bname:
                persona_lines.append(f"你的名字：{bname}")
            if hname:
                persona_lines.append(f"用户名字：{hname}")
            if persona.get("role"):
                persona_lines.append(f"角色与关系：{persona['role']}")
            if persona.get("user_address"):
                persona_lines.append(f"对用户的称呼：{persona['user_address']}")
            if persona.get("speaking_style"):
                persona_lines.append(f"说话风格：{persona['speaking_style']}")
            rules = persona.get("standing_rules")
            if rules:
                if isinstance(rules, list):
                    rules = "\n".join(f"- {r}" for r in rules)
                persona_lines.append(f"长期约定：\n{rules}")
            if persona_lines:
                parts.append("【Being 身份与人设对齐】\n" + "\n".join(persona_lines))
            raw_inst = (data.get("instructions") or "").strip()
            if raw_inst:
                parts.append("【Being 原始角色提示词】\n" + raw_inst)
        parts.append(GUIDE)
        return "\n\n".join(parts)

    def front_context(self,token,provider):
        ctx=self.session_context()
        row=self.exports.saved(token) if token else None
        data=self.exports.describe(row).get("export")
        if data:
            ctx["Being主动导出"]={k:v for k,v in data.items() if k not in ("instructions","export_id")}
        prompt=self.build_system_prompt(data)
        return prompt,ctx

    def ticket(self,device,token,provider="gemini"):
        now=time.monotonic()
        self.tickets={k:v for k,v in self.tickets.items() if v[0]>now}
        ticket=secrets.token_urlsafe(32)
        self.tickets[ticket]=(now+45,device,token,provider)
        return web.json_response({"ticket":ticket,"model":MODELS[provider],**self.snapshot()})

    async def bootstrap(self,req):
        await self.prepare_context(req,req["token"])
        return self.ticket(req["device"],req["token"])

    def internal(self,req):
        return (req.remote=="127.0.0.1" and req.transport.get_extra_info("sockname")[1]==18003 and self.bridge
                and secrets.compare_digest(req.headers.get("X-Loom-Bridge",""),self.bridge))

    @web.middleware
    async def gateway(self,req,handler):
        path=req.path
        if path.startswith("/being-callback/") and path.count("/")==2:
            return await self.tasks.callback(req,path.split("/")[-1])
        if path in ("/live.js","/live-pcm.js") and req.method=="GET":
            return web.FileResponse(ROOT/path[1:])
        if path=="/internal-live":
            if not self.internal(req):
                raise web.HTTPNotFound()
            if req.method=="GET":
                return await self.state(req)
            if req.method=="POST":
                d=await req.json()
                if req.query.get("action")=="share":
                    req["token"]=d.get("token","")
                    return await self.share(req,d.get("request",{}))
                if req.query.get("action")=="context":
                    req["token"]=d.get("token","")
                    return await self.sync_context(req)
                token=d.get("token","")
                await self.prepare_context(req,token)
                return self.ticket("local-bridge",token)
            raise web.HTTPMethodNotAllowed(req.method,["GET","POST"])
        if path=="/live/socket":
            from server import session
            entry=self.tickets.pop(req.query.get("ticket",""),None)
            if not entry or entry[0]<time.monotonic():
                raise web.HTTPUnauthorized()
            _,device,token,provider=entry
            if device=="local-bridge":
                if not self.internal(req):
                    raise web.HTTPForbidden()
            else:
                row,_=session(req)
                if req.headers.get("Origin")!=f"{req.scheme}://{req.host}" or not row or row["id"]!=device:
                    raise web.HTTPForbidden()
            return await self.socket(req,device,token,provider)
        return await handler(req)

    def save(self,role,text):
        with self.db:
            post=self.db.execute("INSERT INTO live_chat(role,text,at) VALUES(?,?,?)",(role,text,time.time()))
        return post.lastrowid

    async def socket(self,req,device,token,provider="gemini"):
        ws=web.WebSocketResponse(heartbeat=25,max_msg_size=180000)
        await ws.prepare(req)
        self.connections.add(ws)
        group=[]
        state={"voice":False,"last_speech":0.,"busy":False,"playing":False,"event":None,"last_activity":time.monotonic(),
               "answer":"","input":"","turn":None,"event_sent":0.,"announced_turn":None,"vidu_bridge":None}
        try:
            credentials={"gemini":self.apikey,"qwen":self.qwenkey,"doubao":token}
            async with connect_peer(self.app["http"],provider,credentials[provider]) as peer:
                prompt,context=self.front_context(token,provider)
                state["snapshot_at"]=context["Being"]["同步时间"]
                export=self.exports.saved(token) if token else None
                export_revision=(export["id"],export["state"]) if export and export["data"] else None
                await peer.setup(prompt,context,declarations())
                await ws.send_json({"type":"ready"})
                async def client():
                    async for frame in ws:
                        if frame.type!=aiohttp.WSMsgType.TEXT:break
                        d=json.loads(frame.data)
                        kind=d.get("type")
                        state["last_activity"]=time.monotonic()
                        if kind=="text":
                            text=d.get("text","").strip()
                            if 0<len(text)<=16000:
                                if state["event"]: release()
                                self.save("user",text)
                                state["busy"]=True
                                await peer.text(text)
                        elif kind=="voice":
                            was_voice=state["voice"]
                            state["voice"]=bool(d.get("on"))
                            if state["voice"]:self.voices.add(ws)
                            else:self.voices.discard(ws)
                            await peer.set_voice(state["voice"])
                            if was_voice and not state["voice"] and token:
                                cnt,_=self.unsynced_stats()
                                if cnt>0:
                                    async def _sync_on_end():
                                        res=await self.sync_unsynced(req,token,reason="voice_end")
                                        if not ws.closed and (res.get("synced") or res.get("error")):
                                            await ws.send_json({"type":"tool_event","name":"auto_sync_voice_end","result":res})
                                    asyncio.create_task(_sync_on_end())
                        elif kind=="audio" and state["voice"]:
                            pcm=d.get("data","")
                            if isinstance(pcm,str) and len(pcm)<=32000:
                                if d.get("speaking"):state["last_speech"]=time.monotonic()
                                await peer.audio(pcm)
                        elif kind=="playing":
                            state["playing"]=bool(d.get("on"))
                        elif kind=="vidu_attach":
                            lid=str(d.get("live_id") or "")
                            state["vidu_bridge"]=self.app.get("vidu_bridges",{}).get(lid)
                            await ws.send_json({"type":"vidu_attached","ok":bool(state["vidu_bridge"]),"live_id":lid})
                        elif kind=="vidu_detach":
                            state["vidu_bridge"]=None
                        elif kind=="context_updated":
                            # 后台检查版本，所有在线设备均会在空闲时收到更新。
                            pass
                        elif kind=="delivered" and state["event"] and d.get("id")==state["event"] and state["announced_turn"]==d.get("id"):
                            if state["voice"] or not self.voices:
                                with self.db:
                                    self.db.execute("UPDATE live_events SET announced=1 WHERE id=?",(d["id"],))
                            release()
                def release():
                    eid=state["event"]
                    if eid:self.claims.pop(eid,None)
                    state.update(event=None,announced_turn=None)
                async def receive_provider():
                    async for data in peer.events():
                        for fc in data.get("toolCall",{}).get("functionCalls",[]):
                            name,call=fc["name"],fc["id"]
                            fc_args=fc.get("args",{})
                            monitor=self.app.get("monitor")
                            try:
                                if name=="sync_dialogue":
                                    result=await self.sync_unsynced(req,token,reason="tool")
                                elif name=="query_being":
                                    q=str(fc_args.get("query") or fc_args.get("objective") or "").strip()
                                    if SENSITIVE_MEMORY.search(q) and any(k in q for k in ("记住","保存","写入记忆","记下来")):
                                        result={"error":"密码、密钥、验证码、令牌等敏感信息不能写入长期记忆。"}
                                    elif monitor:
                                        result=await monitor.submit_query(q,scene_id="loom-desktop",source="voice")
                                    else:
                                        result={"error":"Being 监视器未初始化"}
                                elif name=="stop_being":
                                    result=await monitor.stop_being() if monitor else {"error":"Being 监视器未初始化"}
                                else:
                                    result={"error":f"未知工具：{name}"}
                            except (ValueError,TypeError) as exc:
                                result={"error":str(exc)}
                            await peer.tool_result(call,name,result)
                            await ws.send_json({"type":"tool_event","name":name,"args":fc_args,"result":result})
                        c=data.get("serverContent",{})
                        if c.get("interrupted"):
                            state.update(answer="",busy=False)
                            release()
                            if state["vidu_bridge"]:
                                await state["vidu_bridge"].send_interrupt()
                            await ws.send_json({"type":"interrupted"})
                        inp=c.get("inputTranscription",{}).get("text","")
                        if inp:
                            state["last_speech"]=time.monotonic()
                            if provider in ("doubao","qwen"):
                                clean_inp=inp.strip()
                                if clean_inp:
                                    self.save("user",clean_inp)
                                    await ws.send_json({"type":"user_text","text":clean_inp})
                            else:
                                state["input"]+=inp
                                await ws.send_json({"type":"user_delta","text":state["input"]})
                        out=c.get("outputTranscription",{}).get("text","")
                        for part in c.get("modelTurn",{}).get("parts",[]):
                            if part.get("thought"):continue
                            snd=part.get("inlineData",{})
                            if snd.get("data"):
                                bridge=state["vidu_bridge"]
                                if bridge and bridge.ready and not bridge.closed:
                                    await bridge.send_pcm_b64(snd["data"])
                                elif state["voice"]:
                                    await ws.send_json({"type":"audio","data":snd["data"],"mime":snd.get("mimeType","audio/pcm;rate=24000")})
                            if not out and part.get("text"):out+=part["text"]
                        if out:
                            if state["input"].strip():
                                clean_inp=state["input"].strip()
                                state["input"]=""
                                self.save("user",clean_inp)
                                await ws.send_json({"type":"user_text","text":clean_inp})
                            state["busy"]=True
                            state["answer"]+=out
                            if state["vidu_bridge"] and state["vidu_bridge"].ready:
                                await state["vidu_bridge"].send_reply_text(out)
                            await ws.send_json({"type":"delta","text":out})
                        if c.get("turnComplete"):
                            if state["input"].strip():self.save("user",state["input"].strip())
                            answer=state["answer"].strip()
                            eid=state["event"]
                            if answer:
                                with self.db:
                                    old=self.db.execute("SELECT post FROM live_spoken WHERE event=?",(eid,)).fetchone() if eid else None
                                    if not old:
                                        post=self.db.execute("INSERT INTO live_chat(role,text,at,provider) VALUES('assistant',?,?,?)",(answer,time.time(),provider)).lastrowid
                                        if eid:self.db.execute("INSERT INTO live_spoken VALUES(?,?)",(eid,post))
                                if eid:state["announced_turn"]=eid
                            elif eid:release()
                            state.update(answer="",input="",busy=False)
                            await ws.send_json({"type":"turn","event":eid if answer else None})
                            if token and time.monotonic()-self.last_auto_sync>=AUTO_SYNC_COOLDOWN_SECS:
                                cnt,chars=self.unsynced_stats(since=self.started_at)
                                if cnt>=AUTO_SYNC_MSG_THRESHOLD or chars>=AUTO_SYNC_CHAR_THRESHOLD:
                                    self.last_auto_sync=time.monotonic()
                                    async def _sync_on_threshold():
                                        res=await self.sync_unsynced(req,token,reason="threshold")
                                        if not ws.closed and (res.get("synced") or res.get("error")):
                                            await ws.send_json({"type":"tool_event","name":"auto_sync_threshold","result":res})
                                    asyncio.create_task(_sync_on_threshold())
                    if not ws.closed:raise ValueError("实时模型会话已结束，请重新连接")
                async def notifications():
                    monitor=self.app.get("monitor")
                    sub_q=monitor.subscribe() if monitor else None
                    pending_speak=None
                    try:
                        while True:
                            # 从 BeingMonitor 接收全场景实时事件
                            if sub_q is not None:
                                try:
                                    evt=await asyncio.wait_for(sub_q.get(), timeout=0.35)
                                except asyncio.TimeoutError:
                                    evt=None
                                if evt:
                                    etype=evt.get("type")
                                    if etype=="being_status":
                                        await ws.send_json(evt)
                                    elif etype=="being_stream_chunk":
                                        # Being 正在实时吐出的正文片段：立刻静默同步给语音模型，让它实时“看得见”
                                        chunk=str(evt.get("chunk","")).strip()
                                        if chunk:
                                            await peer.inject_being_update(
                                                "（Being 正在实时输出的新增内容，已同步到你的视野，先静默观察；用户问起时直接基于这些内容回答）：\n"
                                                + chunk,
                                                trigger_reply=False,
                                            )
                                    elif etype=="being_progress":
                                        # 过程动态：静默写入上下文，不打断用户
                                        await peer.inject_being_update(
                                            f"（后台 Being 实时动态，静默记录即可，不要打断用户）：{evt.get('detail','')}",
                                            trigger_reply=False,
                                        )
                                    elif etype=="being_ambient":
                                        # 其他场景新出现的 Being 动态：静默注入上下文并通知前端刷新全会话流
                                        items=evt.get("items") or []
                                        lines=[f"[{m.get('scene_label')}] {m.get('role')}: {str(m.get('content',''))[:400]}" for m in items]
                                        if lines:
                                            await peer.inject_being_update(
                                                "（Being 其他场景刚产生了新动态，已同步到你的背景记忆，无需主动打断，用户问起或高度相关时可自然提及）：\n"
                                                + "\n".join(lines),
                                                trigger_reply=False,
                                            )
                                        await ws.send_json({"type":"being_feed_updated"})
                                    elif etype=="being_reply":
                                        # Being 真实回复到达：仅在语音通话中才排队主动开口告知
                                        await ws.send_json({"type":"being_feed_updated"})
                                        if state["voice"]:
                                            pending_speak=(
                                                "（后台 Being 刚刚完成了回复，请用你平时聊天的自然口语主动把重点结论告诉用户，不要生硬播报，不要再调工具）：\n"
                                                + str(evt.get("text",""))[:3000]
                                            )
                                    elif etype=="being_error":
                                        if state["voice"]:
                                            pending_speak=(
                                                "（后台 Being 执行出错了，请用自然口语如实告诉用户出错原因）：\n"
                                                + str(evt.get("error",""))
                                            )
                            else:
                                await asyncio.sleep(0.5)

                            if device!="local-bridge":
                                from server import session
                                if not session(req)[0]:raise ValueError("设备会话已失效")

                            now=time.monotonic()
                            if pending_speak and state["voice"] and not state["playing"] and not state["busy"] and now-state["last_speech"]>=0.65:
                                if ws in self.voices:
                                    msg_to_say=pending_speak
                                    pending_speak=None
                                    state["busy"]=True
                                    await peer.inject_being_update(msg_to_say, trigger_reply=True)
                    finally:
                        if monitor and sub_q is not None:
                            monitor.unsubscribe(sub_q)
                group=[asyncio.create_task(fn()) for fn in (client,receive_provider,notifications)]
                done,_=await asyncio.wait(group,return_when=asyncio.FIRST_COMPLETED)
                for job in done:job.result()
        except (aiohttp.ClientError,TimeoutError,ValueError,KeyError,RuntimeError) as exc:
            if not ws.closed:
                await ws.send_json({"type":"error","text":str(exc) if isinstance(exc,ValueError) else "实时连接中断，请重连"})
        finally:
            for job in group:job.cancel()
            await asyncio.gather(*group,return_exceptions=True)
            if state["event"]:self.claims.pop(state["event"],None)
            self.connections.discard(ws)
            self.voices.discard(ws)
            await ws.close()
        return ws

