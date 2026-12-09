import asyncio
import base64
import hashlib
import json
import os
import secrets
import signal
import sqlite3
import ssl
import time
from collections import deque
from pathlib import Path

import aiohttp
from aiohttp import web
from fast_thinking import FastThinking, service_key
from gemini_live import Live
from cryptography.exceptions import InvalidSignature
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

ROOT = Path(__file__).resolve().parent
ACCOUNT = os.getenv("LOOM_ACCOUNT", "your-account")
BASE = os.getenv("BEING_BASE_URL", "https://your-hearth-host/your-being")
COOKIE = "__Host-loom-device"
LIFETIME = 180 * 86400
ROUTES = {
    "/health": {"GET"}, "/api/status": {"GET"}, "/api/history": {"GET"},
    "/api/stream/active": {"GET"}, "/api/chat/stream": {"POST"}, "/api/stop": {"POST"},
    "/api/llm/config": {"GET", "PATCH"}, "/api/llm/keys": {"POST", "PUT"},
    "/api/llm/routes": {"GET"}, "/api/llm/models": {"GET"},
    "/api/llm/oauth/start": {"POST"}, "/api/llm/oauth/poll": {"GET"},
    "/api/llm/oauth": {"DELETE"},
}

def fail(status, message):
    return web.json_response({"error": message}, status=status)

def now():
    return int(time.time())

def database(directory):
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / "loom.sqlite3")
    db.row_factory = sqlite3.Row
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY, pub BLOB, sid TEXT, label TEXT, expires INTEGER);
    CREATE TABLE IF NOT EXISTS attempts(id INTEGER PRIMARY KEY, at INTEGER, provider TEXT, model TEXT, base TEXT, result TEXT);
    CREATE TABLE IF NOT EXISTS models(id INTEGER PRIMARY KEY, provider TEXT, model TEXT, base TEXT, credential BLOB,
      last_used INTEGER DEFAULT 0, UNIQUE(provider,model,base));
    """)
    key = directory / "cookie.key"
    if not key.exists():
        with key.open("xb") as f:
            f.write(Fernet.generate_key())
    return db, Fernet(key.read_bytes())

def parse_json(raw):
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except (ValueError, UnicodeError, TypeError):
        return {}

def public_row(data):
    try:
        pub = base64.b64decode(data, validate=True)
        key = serialization.load_der_public_key(pub)
        if isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1):
            return pub
    except (TypeError, ValueError):
        pass
    raise ValueError("设备密钥无效")

def session(req):
    try:
        value = req.app["box"].decrypt(req.cookies.get(COOKIE, "").encode(), ttl=LIFETIME)
        info = json.loads(value)
        row = req.app["db"].execute("SELECT * FROM devices WHERE id=? AND sid=? AND expires>?",
                                    (info["id"], info["sid"], now())).fetchone()
        if row:
            return row, info["token"]
    except (InvalidToken, ValueError, KeyError):
        pass
    return None, None

def valid_proof(req, pub):
    stamp = req.headers.get("X-Loom-Time", "")
    nonce = req.headers.get("X-Loom-Nonce", "")
    seen = req.app["seen"]
    while seen and next(iter(seen.values())) < now()-125:
        seen.pop(next(iter(seen)))
    if len(nonce) != 36 or nonce in seen:
        return False
    try:
        if abs(now()-int(stamp)) > 60:
            return False
        signature = base64.b64decode(req.headers.get("X-Loom-Proof", ""), validate=True)
        if len(signature) != 64:
            return False
        msg = "\n".join((req.method, req.raw_path, stamp, nonce)).encode()
        r, s = int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
        serialization.load_der_public_key(pub).verify(utils.encode_dss_signature(r,s), msg, ec.ECDSA(hashes.SHA256()))
    except (ValueError, InvalidSignature):
        return False
    seen[nonce] = now()
    return True

@web.middleware
async def guard(req, handler):
    if req.method not in ("GET","HEAD") and req.headers.get("Origin") != f"{req.scheme}://{req.host}":
        return fail(403, "请求来源无效")
    if not req.get("local_user") and req.path not in ("/", "/settings", "/device.js", "/account.js", "/fast.js", "/login"):
        row, token = session(req)
        if not row or not valid_proof(req, row["pub"]):
            return fail(401, "请重新登录并验证设备")
        req["device"], req["token"] = row["id"], token
    try:
        return await handler(req)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return fail(502, "Being 暂时无法连接，请稍后重试")

async def headers(req, response):
    response.headers.update({"Cache-Control":"no-store","Referrer-Policy":"no-referrer",
                             "X-Content-Type-Options":"nosniff","X-Frame-Options":"DENY",
                             "Content-Security-Policy":"frame-ancestors 'none'; base-uri 'none'; object-src 'none'"})

async def index(req):
    row, _ = session(req)
    page="login.html"
    if row and "login" not in req.query:
        page="loom.html" if req.path=="/settings" else "live.html"
        if page=="loom.html" and req.query.get("panel")=="1":
            text=(ROOT/page).read_text(encoding="utf8")
            text=text.replace('class="btn-close" onclick="toggleSettings()"','class="btn-close" onclick="location.assign(&quot;/&quot;)"')
            text=text.replace("</head>","<style>#app{display:none!important}#settings-panel{position:static;width:min(100%,560px);margin:auto;height:100dvh}</style></head>")
            return web.Response(text=text.replace("</body>","<script>addEventListener('load',()=>{if(!settingsOpen)toggleSettings()})</script></body>"),content_type="text/html")
    return web.FileResponse(ROOT/page)

async def device_script(req):
    return web.FileResponse(ROOT / req.path[1:])

def upstream(req, method, path, token, *, query=None, body=None):
    params = dict(query or {})
    params["token"] = token
    hdr = {"Accept":"text/event-stream" if path == "/api/chat/stream" else "application/json"}
    if path.startswith("/api/llm/"):
        hdr["X-Relay-Secret"] = token
    if body is not None:
        hdr["Content-Type"] = "application/json"
    return req.app["http"].request(method, req.app["base"]+path, params=params, data=body,
                                   headers=hdr, allow_redirects=False)

async def login(req):
    attempts = req.app["logins"]
    while attempts and attempts[0][0] <= now()-300:
        attempts.popleft()
    if sum(ip == req.remote for _,ip in attempts) >= 20 or len(attempts) >= 1000:
        return fail(429, "尝试次数过多，请稍后再试")
    attempts.append((now(),req.remote))
    data = parse_json(await req.read())
    token = data.get("password")
    if data.get("account") != ACCOUNT or not isinstance(token,str) or not 1 <= len(token) <= 1024:
        return fail(401,"账号或 Being token 不正确")
    try:
        pub = public_row(data.get("pub"))
    except ValueError:
        return fail(400,"设备密钥无效")
    if not valid_proof(req, pub):
        return fail(401,"设备校验失败，请检查系统时间")
    async with upstream(req,"GET","/api/status",token) as res:
        if res.status in (401,403):
            return fail(401,"账号或 Being token 不正确")
        info = parse_json(await res.read())
        if res.status != 200 or not (info.get("being_name") or info.get("being_id") or info.get("name")):
            return fail(502,"Being 状态接口未返回身份，请稍后再试")
    db = req.app["db"]
    did = hashlib.sha256(pub).hexdigest()
    sid = secrets.token_urlsafe(24)
    with db:
        db.execute("BEGIN IMMEDIATE")
        known = db.execute("SELECT 1 FROM devices WHERE id=?",(did,)).fetchone()
        if not known and db.execute("SELECT count(*) FROM devices").fetchone()[0] >= 2:
            return fail(409,"已绑定两台设备。更换设备需由服务器管理员解绑。")
        db.execute("INSERT OR REPLACE INTO devices VALUES(?,?,?,?,?)",
                   (did,pub,sid,str(data.get("label") or "浏览器")[:60],now()+LIFETIME))
    ticket = req.app["box"].encrypt(json.dumps({"id":did,"sid":sid,"token":token}).encode()).decode()
    response = web.json_response({"ok":True})
    response.set_cookie(COOKIE, ticket, max_age=LIFETIME, secure=True, httponly=True, samesite="Strict", path="/")
    return response

async def devices(req):
    rows = req.app["db"].execute("SELECT id,label FROM devices ORDER BY rowid")
    return web.json_response([{"label":r["label"],"current":r["id"]==req["device"]} for r in rows])


def close_revoked_streams(app):
    bound = {r["id"] for r in app["db"].execute("SELECT id FROM devices")}
    for device,tasks in list(app["streams"].items()):
        if device not in bound:
            for task in list(tasks):
                task.cancel()

def profile(cfg):
    return tuple(str(cfg.get(k) or "").strip() for k in ("provider","model","base_url"))

def record_model(app, cfg, credential=None, used=False):
    provider,model,base = profile(cfg)
    if not provider or not model:
        return
    enc = app["box"].encrypt(credential.encode()) if credential else None
    app["db"].execute("""INSERT INTO models(provider,model,base,credential,last_used) VALUES(?,?,?,?,?)
      ON CONFLICT(provider,model,base) DO UPDATE SET credential=COALESCE(excluded.credential,models.credential),
      last_used=MAX(models.last_used,excluded.last_used)""",(provider,model,base,enc,now() if used else 0))

async def configure(req, patch):
    app, db = req.app, req.app["db"]
    async with app["switch"]:
        with db:
            cur = db.execute("INSERT INTO attempts(at,provider,model,base,result) VALUES(?,?,?,?,?)",
                             (now(),*profile(patch),"pending"))
        result = "upstream_error"
        try:
            async with upstream(req,"PATCH","/api/llm/config",req["token"],body=json.dumps(patch).encode()) as res:
                raw = await res.read()
                data = parse_json(raw)
                if res.status == 200 and data.get("ok") and not data.get("rolled_back") and isinstance(data.get("config"),dict):
                    with db:
                        record_model(app,data["config"],patch.get("api_key"))
                    result = "applied"
                else:
                    result = "rejected"
                return web.Response(body=raw,status=res.status,content_type="application/json")
        finally:
            with db:
                db.execute("UPDATE attempts SET result=? WHERE id=?",(result,cur.lastrowid))

async def history(req):
    db = req.app["db"]
    if req.method == "GET":
        rows = db.execute("SELECT id,provider,model,base FROM models WHERE last_used>0 ORDER BY last_used DESC,id DESC")
        return web.json_response([dict(r) for r in rows])
    row = db.execute("SELECT * FROM models WHERE id=? AND last_used>0",(req.match_info["model"],)).fetchone()
    if not row:
        return fail(404,"模型记录不存在")
    patch = {"provider":row["provider"],"model":row["model"]}
    if row["base"]:
        patch["base_url"] = row["base"]
    if row["credential"]:
        patch["api_key"] = req.app["box"].decrypt(row["credential"]).decode()
    return await configure(req,patch)

async def current_config(req):
    try:
        async with upstream(req,"GET","/api/llm/config",req["token"]) as res:
            return parse_json(await res.read()) if res.status == 200 else {}
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return {}

async def chat(req, body):
    app = req.app
    async with app["switch"]:
        cfg = await current_config(req)
        upstream_res = await upstream(req,"POST","/api/chat/stream",req["token"],body=body)
    async with upstream_res as res:
        if res.status != 200 or res.content_type != "text/event-stream":
            return web.Response(status=res.status,body=await res.read(),content_type=res.content_type)
        response = web.StreamResponse(headers={"Content-Type":"text/event-stream","X-Accel-Buffering":"no"})
        if not req.get("local_user") and not session(req)[0]:
            return fail(401,"设备登录已失效")
        await response.prepare(req)
        event, pieces = "", []
        wrote_text = finished = failed = False
        streams = app["streams"].setdefault(req["device"],set())
        task = asyncio.current_task()
        streams.add(task)
        try:
            async for line in res.content:
                raw = line.decode("utf-8","replace").rstrip("\r\n")
                if raw.startswith("event:"):
                    event = raw[6:].strip()
                elif raw.startswith("data:"):
                    pieces.append(raw[5:].lstrip())
                elif not raw:
                    data = parse_json("\n".join(pieces))
                    if event == "content_block_delta" and (data.get("delta") or {}).get("text"):
                        wrote_text = True
                    if event == "message_stop" and wrote_text:
                        finished = True
                    if event == "error":
                        failed = True
                    event, pieces = "", []
                await response.write(line)
            if finished and not failed:
                with app["db"]:
                    record_model(app,cfg,used=True)
            await response.write_eof()
        finally:
            streams.discard(task)
            if not streams:
                app["streams"].pop(req["device"],None)
        return response

async def proxy(req):
    path = req.path
    if req.method not in ROUTES.get(path,set()):
        return fail(404,"未知接口")
    body = await req.read() if req.can_read_body else None
    if path == "/api/llm/config" and req.method == "PATCH":
        return await configure(req,parse_json(body))
    if path == "/api/chat/stream":
        return await chat(req,body)
    async with upstream(req,req.method,path,req["token"],query=req.query,body=body) as res:
        return web.Response(status=res.status,body=await res.read(),content_type=res.content_type)

async def clients(app):
    app["http"] = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None,sock_connect=12,sock_read=180),
                                        read_bufsize=1024*1024)
    yield
    await app["http"].close()
    app["db"].close()

def create_app(directory,base=BASE):
    app = web.Application(middlewares=[guard],client_max_size=50*1024*1024)
    app["db"],app["box"] = database(directory)
    app.update({"base":base,"seen":{},"streams":{},"logins":deque(),"switch":asyncio.Lock()})
    app.cleanup_ctx.append(clients)
    app.on_response_prepare.append(headers)
    app.router.add_get("/",index)
    app.router.add_get("/settings",index)
    app.router.add_get("/device.js",device_script)
    app.router.add_get("/account.js",device_script)
    app.router.add_get("/fast.js",device_script)
    app.router.add_post("/login",login)
    app.router.add_get("/local/devices",devices)
    app.router.add_get("/local/models",history)
    app.router.add_post("/local/models/{model}",history)
    fast = FastThinking(app, upstream, service_key())
    app["fast"] = fast
    fast.register()
    Live(app)
    app.router.add_route("*","/{other:.*}",proxy)
    return app

async def main():
    os.umask(0o077)
    app = create_app(Path("/var/lib/loom-mobile"))
    asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1, close_revoked_streams, app)
    runner = web.AppRunner(app,access_log=None)
    await runner.setup()
    await web.TCPSite(runner,"127.0.0.1",18003).start()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(os.environ["CREDENTIALS_DIRECTORY"]+"/chain",os.environ["CREDENTIALS_DIRECTORY"]+"/key")
    await web.TCPSite(runner,"0.0.0.0",8003,ssl_context=ctx).start()
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()

if __name__ == "__main__":
    asyncio.run(main())
