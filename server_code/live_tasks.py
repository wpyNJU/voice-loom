"""Being 通过任务专属回调写入状态；聊天流只用于递交指令。"""
import asyncio
import hmac
import json
import os
import secrets
import time
import uuid

import aiohttp
from aiohttp import web

END = {"completed", "failed", "cancelled"}
PUBLIC = os.getenv("LOOM_PUBLIC_URL", "http://127.0.0.1:8783")
FIELDS = "id,objective,revision,request,status,detail,seq,delivery,updated"

def pack(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))

class Tasks:
    def __init__(self, app):
        self.app = app
        self.db = app["db"]
        self.jobs = set()
        self.locks = {}
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS live_tasks(
            id TEXT PRIMARY KEY,objective TEXT NOT NULL,revision INTEGER NOT NULL,request TEXT NOT NULL,
            status TEXT NOT NULL, detail TEXT NOT NULL,seq INTEGER NOT NULL,delivery TEXT NOT NULL,
            updated REAL NOT NULL,secret BLOB NOT NULL, credential BLOB NOT NULL);
          CREATE TABLE IF NOT EXISTS live_commands(
            id INTEGER PRIMARY KEY,task TEXT,revision INTEGER,kind TEXT,body TEXT,delivery TEXT,
            UNIQUE(task,revision));
          CREATE TABLE IF NOT EXISTS live_calls(
            call TEXT PRIMARY KEY,result TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS live_events(
            id INTEGER PRIMARY KEY,task TEXT NOT NULL,seq INTEGER NOT NULL,revision INTEGER NOT NULL,
            status TEXT NOT NULL,detail TEXT NOT NULL,announced INTEGER DEFAULT 0,
            UNIQUE(task,seq));
          CREATE TABLE IF NOT EXISTS live_chat(
            id INTEGER PRIMARY KEY,role TEXT NOT NULL,text TEXT NOT NULL,at REAL NOT NULL);
        """)
        # 请求可能已经被 Being 接收，重启后等同一任务的回填，不盲目重派。
        with self.db:
            self.db.execute("UPDATE live_commands SET delivery='unconfirmed' WHERE delivery='sending'")
            self.db.execute("""UPDATE live_tasks SET delivery='unconfirmed' WHERE EXISTS(
                SELECT 1 FROM live_commands c WHERE c.task=live_tasks.id AND
                c.revision=live_tasks.revision AND c.delivery='unconfirmed')""")

    def one(self, tid):
        row = self.db.execute(f"SELECT {FIELDS} FROM live_tasks WHERE id=?", (tid,)).fetchone()
        if row is None:
            raise ValueError("任务 ID 不存在")
        return dict(row)

    def recent(self):
        return [dict(r) for r in self.db.execute(f"SELECT {FIELDS} FROM live_tasks ORDER BY updated DESC LIMIT 60")]

    def spawn(self, tid):
        job = asyncio.create_task(self.dispatch(tid))
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)

    async def lifecycle(self, app):
        for r in self.db.execute("SELECT DISTINCT task FROM live_commands WHERE delivery='queued'"):
            self.spawn(r[0])
        yield
        for j in list(self.jobs):
            j.cancel()
        await asyncio.gather(*list(self.jobs), return_exceptions=True)

    def tool(self, name, args, call, token):
        cached = self.db.execute("SELECT result FROM live_calls WHERE call=?", (call,)).fetchone()
        if cached:
            return json.loads(cached[0])
        if name == "list_tasks":
            return {"tasks": self.recent()}
        tid = str(args.get("task_id", ""))
        if name == "get_task":
            task=self.one(tid)
            task["events"]=[dict(row) for row in self.db.execute(
                "SELECT seq,revision,status,substr(detail,1,1600) AS detail FROM live_events WHERE task=? ORDER BY seq DESC LIMIT 20",(tid,))][::-1]
            return task
        if name not in {"create_task","update_task","cancel_task"}:
            raise ValueError("未知工具")
        if not token:
            raise ValueError("请先连接 Being")
        content = args.get("objective" if name=="create_task" else "instruction", "")
        if not isinstance(content,str) or len(content)>6000 or (name!="cancel_task" and not content.strip()):
            raise ValueError("任务内容为空或过长")
        content = content.strip()
        with self.db:
            if name=="create_task":
                tid=str(uuid.uuid4())
                encrypt=self.app["box"].encrypt
                self.db.execute("INSERT INTO live_tasks VALUES(?,?,1,?,'queued','',0,'queued',?,?,?)",
                    (tid,content,content,time.time(),encrypt(secrets.token_urlsafe(32).encode()),encrypt(token.encode())))
                rev=1
            else:
                task=self.one(tid)
                if task["status"] in END:
                    raise ValueError("任务已结束")
                if task["status"]=="cancel_requested":
                    return task
                rev=task["revision"]+1
                self.db.execute("UPDATE live_tasks SET revision=?,request=?,status=?,delivery='queued',updated=? WHERE id=?",
                    (rev,content or "停止当前任务", "cancel_requested" if name=="cancel_task" else "update_requested",time.time(),tid))
            self.db.execute("INSERT INTO live_commands(task,revision,kind,body,delivery) VALUES(?,?,?,?,'queued')",
                            (tid,rev,name,content))
            result=self.one(tid)
            self.db.execute("INSERT INTO live_calls VALUES(?,?)",(call,pack(result)))
        self.spawn(tid)
        return result

    async def dispatch(self, tid):
        lock = self.locks.setdefault(tid,asyncio.Lock())
        async with lock:
            while True:
                cmd=self.db.execute("SELECT * FROM live_commands WHERE task=? AND delivery='queued' ORDER BY revision LIMIT 1",(tid,)).fetchone()
                if not cmd:
                    break
                row=self.db.execute("SELECT * FROM live_tasks WHERE id=?",(tid,)).fetchone()
                if row["status"] in END:
                    with self.db:
                        self.db.execute("UPDATE live_commands SET delivery='superseded' WHERE task=? AND delivery='queued'",(tid,))
                    break
                decrypt=self.app["box"].decrypt
                bearer=decrypt(row["secret"]).decode()
                token=decrypt(row["credential"]).decode()
                url=PUBLIC+"/being-callback/"+tid
                spec={"task_id":tid,"operation":cmd["kind"],"revision":cmd["revision"],"instruction":cmd["body"],
                      "callback_url":url,"authorization":"Bearer "+bearer}
                msg=("这是 Loom 任务系统的委托。用可用的 HTTP 或 Portal 工具实际调用 callback_url，"
                     "请求头 Authorization 使用所附值；请勿在聊天或回填正文中输出凭据。GET 获取最新要求、revision 和 next_seq。"
                     "每次关键进展及最终结果均须 POST 同一地址，Content-Type: application/json。"
                     "JSON 字段为 revision（当前版本）、seq（next_seq）、status（running/completed/failed/cancelled）、detail（给用户的真实进展或完整结论）。"
                     "第一次接单先回填 running。异步工作完成后仍要回填；派出子任务本身不是完成。"
                     "遇到409先GET最新版本；停止请求实际处理后回填cancelled。不在聊天里代替HTTP回填。"
                     "对同一task_id只执行一次，update_task为补充要求，不是新任务。任务数据：\n"+pack(spec))
                with self.db:
                    self.db.execute("UPDATE live_commands SET delivery='sending' WHERE id=?",(cmd["id"],))
                try:
                    async with self.app["http"].post(self.app["base"]+"/api/chat/stream",params={"token":token},
                            json={"message":msg,"scene_id":"loom-task-"+tid,"scene_meta":{"client":"loom/tasks","scene_label":"Loom 后台任务"}},
                            allow_redirects=False,timeout=aiohttp.ClientTimeout(total=45)) as res:
                        delivery="accepted" if res.status in (200,202) else "unconfirmed" if res.status>=500 else "rejected"
                        # 不消费返回的聊天内容；所有任务状态由回调决定。
                except (aiohttp.ClientError,TimeoutError):
                    delivery="unconfirmed"
                with self.db:
                    self.db.execute("UPDATE live_commands SET delivery=? WHERE id=?",(delivery,cmd["id"]))
                    self.db.execute("UPDATE live_tasks SET delivery=? WHERE id=? AND revision=?",
                                    (delivery,tid,cmd["revision"]))
        if not lock.locked():
            self.locks.pop(tid,None)

    async def callback(self, req, tid):
        row=self.db.execute("SELECT * FROM live_tasks WHERE id=?",(tid,)).fetchone()
        supplied=req.headers.get("Authorization","").encode()
        if row is None or not hmac.compare_digest(supplied,b"Bearer "+self.app["box"].decrypt(row["secret"])):
            raise web.HTTPUnauthorized()
        if req.method=="GET":
            changes=[dict(r) for r in self.db.execute(
                "SELECT revision,kind,body FROM live_commands WHERE task=? ORDER BY revision",(tid,))]
            return web.json_response({**self.one(tid),"commands":changes,"next_seq":row["seq"]+1})
        if req.method!="POST":
            raise web.HTTPMethodNotAllowed(req.method,["GET","POST"])
        if req.content_length and req.content_length>80000:
            raise web.HTTPBadRequest()
        try:
            raw=bytearray()
            async for chunk in req.content.iter_chunked(8192):
                raw.extend(chunk)
                if len(raw)>80000:raise ValueError()
            data=json.loads(raw)
            seq,rev,status,detail=(data[k] for k in ("seq","revision","status","detail"))
            if type(seq)!=int or type(rev)!=int or not isinstance(detail,str) or not 1<=len(detail.strip())<=16000 or status not in END|{"running"}:
                raise ValueError()
        except (ValueError,TypeError,KeyError):
            raise web.HTTPBadRequest(text="无效回填")
        detail=detail.strip()
        if supplied[7:].decode() in detail:
            raise web.HTTPBadRequest(text="回填正文请勿包含任务凭据")
        old=self.db.execute("SELECT revision,status,detail FROM live_events WHERE task=? AND seq=?",(tid,seq)).fetchone()
        if old and tuple(old)==(rev,status,detail):
            return web.json_response({"accepted":True,"duplicate":True})
        current=self.one(tid)
        if old or seq!=current["seq"]+1 or rev!=current["revision"] or current["status"] in END:
            raise web.HTTPConflict(text="请读取最新任务版本及序号")
        new_status="cancel_requested" if current["status"]=="cancel_requested" and status=="running" else status
        with self.db:
            self.db.execute("INSERT INTO live_events(task,seq,revision,status,detail) VALUES(?,?,?,?,?)",(tid,seq,rev,status,detail))
            self.db.execute("UPDATE live_tasks SET status=?,detail=?,seq=?,updated=? WHERE id=?",(new_status,detail,seq,time.time(),tid))
            if status in END:
                self.db.execute("UPDATE live_tasks SET credential=? WHERE id=?",(b"",tid))
        return web.json_response({"accepted":True,"task_id":tid,"seq":seq})

