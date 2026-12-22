"""Loom Desktop 本地桌面端服务器。

整合服务器下载的 Loom 核心代码、本地凭证、Being 上下文查看、
实时语音通话（Gemini / Qwen / 豆包）与 Vidu S3 实时数字人视频通话代理。
"""
import asyncio
import base64
import json
import mimetypes
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
from aiohttp import web

BASE_DIR = Path(__file__).resolve().parent
SERVER_CODE_DIR = BASE_DIR / "server_code"
CREDENTIALS_DIR = BASE_DIR / "credentials"
STATE_DIR = BASE_DIR / "state"
WEB_DIR = BASE_DIR / "web"
ENV_FILE = BASE_DIR / ".env"

# 将下载的服务器代码加入导入路径
if str(SERVER_CODE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_CODE_DIR))
sys.path.insert(0, str(BASE_DIR / "skydive"))


def load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            values[k] = v
    return values


def save_env_file(path: Path, updates: dict[str, str]) -> None:
    existing = load_env_file(path)
    existing.update({k: v for k, v in updates.items() if v is not None})
    lines = ["# Loom Desktop 本地配置（由桌面端自动维护）"]
    for k, v in existing.items():
        safe_v = str(v).replace("\n", " ").strip()
        lines.append(f'{k}="{safe_v}"')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def read_key_file(filename: str) -> str:
    p = CREDENTIALS_DIR / filename
    return p.read_text(encoding="utf-8").strip() if p.is_file() else ""


def bootstrap_environment() -> None:
    """在加载 server_code 模块之前，将本地凭证与 .env 注入环境变量。"""
    env_vals = load_env_file(ENV_FILE)
    for k, v in env_vals.items():
        if v and not os.environ.get(k):
            os.environ[k] = v

    key_map = {
        "GEMINI_API_KEY": "gemini.key",
        "ALIYUN_API_KEY": "aliyun.key",
        "BOSON_API_KEY": "boson.key",
        "XAI_API_KEY": "x.key",
        "GROK_API_KEY": "xai.key",
        "OPENROUTER_API_KEY": "openrouter.key",
        "LOOM_BRIDGE_KEY": "livebridge.key",
        "VIDU_API_KEY": "vidu.key",
    }
    for env_name, fname in key_map.items():
        if not os.environ.get(env_name):
            val = read_key_file(fname)
            if val:
                os.environ[env_name] = val


bootstrap_environment()

# 现在可以安全导入原始 server_code 模块
import server as loom_server  # noqa: E402
from being_monitor import BeingMonitor  # noqa: E402
from fast_thinking import FastThinking  # noqa: E402
from gemini_live import GUIDE, Live  # noqa: E402
from realtime_peers import MODELS  # noqa: E402
from vidu_bridge import ViduComponentBridge  # noqa: E402


def mask_secret(val: str) -> str:
    val = (val or "").strip()
    if not val:
        return ""
    if len(val) <= 8:
        return "•" * len(val)
    return f"{val[:4]}••••{val[-4:]}"


def get_config_value(key: str, default: str = "") -> str:
    env_vals = load_env_file(ENV_FILE)
    if key in env_vals and env_vals[key]:
        return env_vals[key]
    return os.environ.get(key, default).strip()


def get_vidu_key() -> str:
    return get_config_value("VIDU_API_KEY") or read_key_file("vidu.key")


def extract_being_token(raw: str) -> str:
    """支持直接填 token，也支持直接粘贴整条 https://your-hearth-host/your-being/?token=xxx 链接。"""
    val = (raw or "").strip()
    if "token=" in val:
        from urllib.parse import parse_qs
        parsed = urlparse(val)
        qs = parse_qs(parsed.query)
        if qs.get("token"):
            return qs["token"][0].strip()
        return val.split("token=", 1)[1].split("&", 1)[0].strip()
    return val


def get_being_token() -> str:
    return extract_being_token(get_config_value("BEING_TOKEN"))


def latest_saved_export_row(db):
    return db.execute(
        "SELECT * FROM being_exports WHERE data IS NOT NULL ORDER BY created DESC LIMIT 1"
    ).fetchone()


def desktop_front_context(app, live: Live, provider: str = "gemini"):
    """读取上下文：优先按 token 查 Being 导出，若本地未填 token 则自动回退到数据库最新导出。"""
    token = get_being_token()
    ctx = live.session_context()
    row = live.exports.saved(token) if token else None
    if row is None:
        row = latest_saved_export_row(app["db"])
    export_desc = live.exports.describe(row)
    data = export_desc.get("export")
    if data:
        ctx["Being主动导出"] = {
            k: v for k, v in data.items() if k not in ("instructions", "export_id")
        }
    prompt = live.build_system_prompt(data)
    return prompt, ctx, export_desc


VIDU_PERSONA_LIMIT = 45000


def find_local_avatar() -> Path | None:
    for ext in ("png", "jpg", "jpeg", "webp"):
        p = STATE_DIR / f"avatar.{ext}"
        if p.is_file():
            return p
    return None


def local_avatar_data_uri() -> str:
    p = find_local_avatar()
    if not p:
        return ""
    mime = mimetypes.guess_type(str(p))[0] or "image/png"
    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def resolve_vidu_image_uri(configured: str) -> str:
    val = (configured or "").strip()
    if not val or val.startswith("/local/vidu/avatar"):
        return local_avatar_data_uri()
    return val


def build_vidu_persona(app, live: Live, extra_persona: str = "") -> str:
    """把 Loom 当前 Being 完整上下文（上限 45,000 字符）注入为 Vidu S3 实时数字人 persona。"""
    prompt, ctx, export_desc = desktop_front_context(app, live, "gemini")
    export = export_desc.get("export") or {}
    identity = export.get("identity") or {}
    persona = export.get("persona") or {}

    sections: list[str] = []
    if extra_persona.strip():
        sections.append(extra_persona.strip())

    name = identity.get("being_name") or persona.get("name") or "Loom"
    human = identity.get("human_name") or "用户"
    sections.append(
        f"你是 {name}，正在与 {human} 进行实时视频通话。请严格沿用下方身份、人设、称呼、说话风格和长期约定，用自然口语对话。"
    )

    if persona.get("role"):
        sections.append(f"【角色与关系】\n{persona['role']}")
    if persona.get("user_address"):
        sections.append(f"【对用户的称呼】\n{persona['user_address']}")
    if persona.get("speaking_style"):
        sections.append(f"【说话风格】\n{persona['speaking_style']}")
    if persona.get("standing_rules"):
        rules = persona["standing_rules"]
        if isinstance(rules, list):
            rules = "\n".join(f"- {x}" for x in rules)
        sections.append(f"【长期约定】\n{rules}")
    if prompt and prompt != GUIDE:
        sections.append(f"【角色提示词】\n{prompt}")

    export_ctx = export.get("context")
    if export_ctx:
        ctx_str = (
            export_ctx
            if isinstance(export_ctx, str)
            else json.dumps(export_ctx, ensure_ascii=False, indent=2)
        )
        sections.append(f"【Being 主动导出的共享记忆与状态】\n{ctx_str}")

    tasks = ctx.get("近期任务") or []
    if tasks:
        tlines = [
            f"- [{t.get('status')}] {t.get('objective')}：{t.get('detail', '')[:300]}"
            for t in tasks[:12]
        ]
        sections.append("【近期任务】\n" + "\n".join(tlines))

    recent_chat = ctx.get("近期对话") or []
    if recent_chat:
        clines = []
        for role, text in recent_chat[-18:]:
            who = human if role == "user" else name
            clines.append(f"{who}: {str(text)[:600]}")
        sections.append("【近期前台对话】\n" + "\n".join(clines))

    base_text = "\n\n".join(sections)

    # 在 45,000 字符上限内尽量多塞入 Being 历史对话（按从新到旧保留）
    being_history = list(((ctx.get("Being") or {}).get("近期历史") or []))
    if being_history and len(base_text) < VIDU_PERSONA_LIMIT - 500:
        budget = VIDU_PERSONA_LIMIT - len(base_text) - 100
        kept: list[str] = []
        used = 0
        for role, text in reversed(being_history):
            who = human if role == "user" else name
            line = f"{who}: {str(text)[:600]}"
            if used + len(line) + 1 > budget:
                break
            kept.append(line)
            used += len(line) + 1
        if kept:
            kept.reverse()
            base_text += "\n\n【Being 近期历史记录】\n" + "\n".join(kept)

    return base_text[:VIDU_PERSONA_LIMIT]


def create_desktop_app() -> web.Application:
    app = web.Application(client_max_size=50 * 1024 * 1024)
    app["db"], app["box"] = loom_server.database(STATE_DIR)
    app.update(
        {
            "base": loom_server.BASE,
            "seen": {},
            "streams": {},
            "logins": loom_server.deque(),
            "switch": asyncio.Lock(),
            "vidu_bridges": {},
        }
    )
    app.cleanup_ctx.append(loom_server.clients)

    async def close_vidu_bridges(a):
        for b in list(a["vidu_bridges"].values()):
            await b.close()
        a["vidu_bridges"].clear()

    app.on_shutdown.append(close_vidu_bridges)

    # 先挂上原始 FastThinking、BeingMonitor 与 Live
    fast = FastThinking(app, loom_server.upstream, "")
    app["fast"] = fast
    fast.register()
    monitor = BeingMonitor(app, base_url=loom_server.BASE, token_getter=get_being_token)
    app["monitor"] = monitor
    app.cleanup_ctx.append(monitor.lifecycle)
    live = Live(app)
    app["live"] = live

    # 让 Live 在本地桌面模式下也能回退读取本地已保存的 Being 导出上下文
    orig_front_context = live.front_context

    def patched_front_context(token, provider):
        if token:
            return orig_front_context(token, provider)
        prompt, ctx, _ = desktop_front_context(app, live, provider)
        return prompt, ctx

    live.front_context = patched_front_context

    # 本地桌面端鉴权中间件（仅允许回环地址 127.0.0.1 / ::1 免设备签名访问）
    @web.middleware
    async def desktop_auth(req, handler):
        if req.remote in ("127.0.0.1", "::1", "localhost"):
            req["local_user"] = True
            req["device"] = "loom-desktop"
            req["token"] = get_being_token()
        return await handler(req)

    # 本地桌面 WebSocket 放行（替换原 /live/socket 的手机端 cookie 校验）
    @web.middleware
    async def desktop_ws_override(req, handler):
        if req.path == "/live/socket" and req.remote in ("127.0.0.1", "::1", "localhost"):
            entry = live.tickets.pop(req.query.get("ticket", ""), None)
            if not entry or entry[0] < time.monotonic():
                raise web.HTTPUnauthorized(text="会话票据已过期，请重连")
            _, device, token, provider = entry
            return await live.socket(req, "local-bridge", token or get_being_token(), provider)
        return await handler(req)

    # 插入到所有中间件最前面
    app.middlewares.insert(0, desktop_ws_override)
    app.middlewares.insert(0, desktop_auth)

    # ---------- 桌面端静态页面 ----------
    async def serve_desktop_index(req):
        res = web.FileResponse(WEB_DIR / "desktop.html")
        res.headers["Cache-Control"] = "no-store"
        return res

    async def serve_web_asset(req):
        name = req.match_info["name"]
        target = (WEB_DIR / name).resolve()
        if not target.is_file() or WEB_DIR not in target.parents:
            raise web.HTTPNotFound()
        res = web.FileResponse(target)
        res.headers["Cache-Control"] = "no-store"
        return res

    async def serve_pcm_worklet(req):
        return web.FileResponse(SERVER_CODE_DIR / "live-pcm.js")

    # ---------- 桌面端上下文 API ----------
    async def get_desktop_context(req):
        provider = req.query.get("provider", "gemini")
        prompt, ctx, export_desc = desktop_front_context(app, live, provider)
        export = export_desc.get("export") or {}
        snap = live.snapshot()
        return web.json_response(
            {
                "has_being_token": bool(get_being_token()),
                "export_state": export_desc.get("state", "none"),
                "export_created": export_desc.get("created"),
                "export_error": export_desc.get("error"),
                "identity": export.get("identity") or {},
                "persona": export.get("persona") or {},
                "instructions": prompt,
                "export_full": export,
                "being_context": ctx.get("Being") or {},
                "chat": snap["chat"],
                "being_feed": monitor.feed(limit=80),
                "being_status": monitor.status(),
                "front_context": ctx,
                "models": MODELS,
            }
        )

    # ---------- 桌面端配置与密钥 API ----------
    async def desktop_config(req):
        if req.method == "GET":
            return web.json_response(
                {
                    "keys": {
                        "gemini": {
                            "configured": bool(live.apikey),
                            "preview": mask_secret(live.apikey),
                            "source": "credentials/gemini.key",
                        },
                        "aliyun": {
                            "configured": bool(live.qwenkey),
                            "preview": mask_secret(live.qwenkey),
                            "source": "credentials/aliyun.key",
                        },
                        "boson": {
                            "configured": bool(live.bosonkey),
                            "preview": mask_secret(live.bosonkey),
                            "source": "credentials/boson.key / .env",
                        },
                        "grok": {
                            "configured": bool(live.grokkey),
                            "preview": mask_secret(live.grokkey),
                            "source": "credentials/xai.key / .env",
                        },
                        "openrouter": {
                            "configured": bool(live.openrouterkey),
                            "preview": mask_secret(live.openrouterkey),
                            "source": "credentials/openrouter.key / .env",
                        },
                        "livebridge": {
                            "configured": bool(live.bridge),
                            "preview": mask_secret(live.bridge),
                            "source": "credentials/livebridge.key",
                        },
                        "vidu": {
                            "configured": bool(get_vidu_key()),
                            "preview": mask_secret(get_vidu_key()),
                            "source": "credentials/vidu.key / .env",
                        },
                        "being_token": {
                            "configured": bool(get_being_token()),
                            "preview": mask_secret(get_being_token()),
                            "source": ".env",
                        },
                    },
                    "vidu": {
                        "host": get_config_value("VIDU_HOST", "https://api.vidu.cn"),
                        "model": get_config_value("VIDU_MODEL", "vidu-s3"),
                        "avatar_image": get_config_value("VIDU_AVATAR_IMAGE", "")
                        or ("/local/vidu/avatar" if find_local_avatar() else ""),
                        "has_local_avatar": bool(find_local_avatar()),
                        "voice": get_config_value("VIDU_VOICE", ""),
                        "persona_limit": VIDU_PERSONA_LIMIT,
                    },
                    "boson": {
                        "model": get_config_value("BOSON_REALTIME_MODEL", "higgs-realtime"),
                        "voice": get_config_value("BOSON_VOICE", "default"),
                    },
                    "grok": {
                        "model": get_config_value("GROK_REALTIME_MODEL", "grok-voice-latest"),
                        "voice": get_config_value("GROK_VOICE", "Ara"),
                    },
                    "openrouter": {
                        "provider": get_config_value("CASCADE_LLM_PROVIDER", "dashscope"),
                        "dashscope_model": get_config_value("DASHSCOPE_MODEL", "qwen4-35b-a3b"),
                        "model": get_config_value("OPENROUTER_MODEL", "qwen/qwen4-35b-a3b"),
                        "base_url": get_config_value("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
                    },
                    "paths": {
                        "project_dir": str(BASE_DIR),
                        "credentials_dir": str(CREDENTIALS_DIR),
                        "state_db": str(STATE_DIR / "loom.sqlite3"),
                        "env_file": str(ENV_FILE),
                    },
                }
            )

        data = await req.json()
        env_updates: dict[str, str] = {}

        if data.get("vidu_api_key"):
            key_val = str(data["vidu_api_key"]).strip()
            if not key_val.startswith("vda_"):
                return web.json_response(
                    {"error": "Vidu API Key 格式不对（应以 vda_ 开头），请确认没有把 Being Token 填到 Vidu 框里。"},
                    status=400,
                )
            CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)
            vidu_key_path = CREDENTIALS_DIR / "vidu.key"
            vidu_key_path.write_text(key_val + "\n", encoding="utf-8")
            try:
                os.chmod(vidu_key_path, 0o600)
            except OSError:
                pass
            os.environ["VIDU_API_KEY"] = key_val
            env_updates["VIDU_API_KEY"] = key_val

        for field, env_name in [
            ("vidu_host", "VIDU_HOST"),
            ("vidu_model", "VIDU_MODEL"),
            ("vidu_avatar_image", "VIDU_AVATAR_IMAGE"),
            ("vidu_voice", "VIDU_VOICE"),
            ("boson_voice", "BOSON_VOICE"),
            ("grok_voice", "GROK_VOICE"),
            ("cascade_llm_provider", "CASCADE_LLM_PROVIDER"),
            ("dashscope_model", "DASHSCOPE_MODEL"),
            ("openrouter_model", "OPENROUTER_MODEL"),
            ("being_token", "BEING_TOKEN"),
        ]:
            if field in data and data[field] is not None:
                val = str(data[field]).strip()
                # 对于密码字段，空字符串表示不修改（除非显式清空）
                if field == "being_token":
                    if not val:
                        continue
                    val = extract_being_token(val)
                os.environ[env_name] = val
                env_updates[env_name] = val

        if data.get("gemini_api_key"):
            val = str(data["gemini_api_key"]).strip()
            live.apikey = val
            os.environ["GEMINI_API_KEY"] = val
            (CREDENTIALS_DIR / "gemini.key").write_text(val + "\n", encoding="utf-8")

        if data.get("aliyun_api_key"):
            val = str(data["aliyun_api_key"]).strip()
            live.qwenkey = val
            os.environ["ALIYUN_API_KEY"] = val
            (CREDENTIALS_DIR / "aliyun.key").write_text(val + "\n", encoding="utf-8")

        if data.get("boson_api_key"):
            val = str(data["boson_api_key"]).strip()
            live.bosonkey = val
            os.environ["BOSON_API_KEY"] = val
            env_updates["BOSON_API_KEY"] = val
            CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)
            boson_key_path = CREDENTIALS_DIR / "boson.key"
            boson_key_path.write_text(val + "\n", encoding="utf-8")
            try:
                os.chmod(boson_key_path, 0o600)
            except OSError:
                pass

        if data.get("grok_api_key"):
            val = str(data["grok_api_key"]).strip()
            live.grokkey = val
            os.environ["XAI_API_KEY"] = val
            env_updates["XAI_API_KEY"] = val
            CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)
            xai_key_path = CREDENTIALS_DIR / "xai.key"
            xai_key_path.write_text(val + "\n", encoding="utf-8")
            try:
                os.chmod(xai_key_path, 0o600)
            except OSError:
                pass

        if data.get("openrouter_api_key"):
            val = str(data["openrouter_api_key"]).strip()
            live.openrouterkey = val
            os.environ["OPENROUTER_API_KEY"] = val
            env_updates["OPENROUTER_API_KEY"] = val
            CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)
            or_key_path = CREDENTIALS_DIR / "openrouter.key"
            or_key_path.write_text(val + "\n", encoding="utf-8")
            try:
                os.chmod(or_key_path, 0o600)
            except OSError:
                pass

        if env_updates:
            save_env_file(ENV_FILE, env_updates)

        return web.json_response({"ok": True, "being_status": monitor.status()})

    # ---------- Vidu S3 实时数字人视频通话代理 ----------
    async def vidu_create_component_session(req):
        """创建 Vidu S3 组件版会话（平台托管 AliRTC），并建立后端 24kHz PCM 音频驱动桥接。"""
        vidu_key = get_vidu_key()
        if not vidu_key:
            return web.json_response(
                {"error": "尚未配置 Vidu API Key，请先点击右上角「配置与密钥」填写以 vda_ 开头的密钥。"},
                status=400,
            )

        body = await req.json() if req.can_read_body else {}
        host = (body.get("host") or get_config_value("VIDU_HOST", "https://api.vidu.cn")).rstrip("/")
        model = body.get("model") or get_config_value("VIDU_MODEL", "vidu-s3")
        resolution = body.get("resolution") or "720p"
        configured_img = (body.get("image_uri") or get_config_value("VIDU_AVATAR_IMAGE", "")).strip()
        image_uri = resolve_vidu_image_uri(configured_img)

        if not image_uri:
            return web.json_response(
                {"error": "请先在配置中选择本地数字人照片或填写图片 URL。"},
                status=400,
            )

        # 组件版中对话大脑由 Loom 自有语音模型负责，persona 主要用于指导数字人表情与姿态
        _, _, export_desc = desktop_front_context(app, live, "gemini")
        export = export_desc.get("export") or {}
        persona_obj = export.get("persona") or {}
        visual_persona = (
            f"你是 {persona_obj.get('name') or 'Epoch'}，表情自然生动、眼神专注温柔，说话时配合自然的点头与微笑。"
            + (f"风格：{persona_obj.get('speaking_style')}" if persona_obj.get("speaking_style") else "")
        )

        payload = {
            "model": model,
            "resolution": resolution,
            "image_uri": image_uri,
            "managed_rtc": {"provider": "artc"},
            "persona": visual_persona[:2000],
        }
        url = f"{host}/live/s_avatar/component"
        headers = {
            "Authorization": f"Token {vidu_key}",
            "Content-Type": "application/json",
        }
        try:
            async with app["http"].post(url, json=payload, headers=headers) as res:
                raw = await res.read()
                try:
                    resp_json = json.loads(raw)
                except ValueError:
                    resp_json = {"raw": raw.decode("utf-8", "replace")}
                if res.status >= 400:
                    msg = (
                        resp_json.get("message")
                        or resp_json.get("error")
                        or resp_json.get("detail")
                        or f"Vidu 组件版 API 返回 HTTP {res.status}"
                    )
                    return web.json_response(
                        {"error": msg, "status": res.status, "detail": resp_json},
                        status=res.status,
                    )

                live_id = str((resp_json.get("live") or {}).get("id") or resp_json.get("live_id") or "")
                client_secret = str(resp_json.get("client_secret") or "")
                if not live_id:
                    return web.json_response({"error": "Vidu 响应缺少 live_id", "detail": resp_json}, status=502)

                # 关闭旧桥接，建立新的 24kHz PCM 驱动桥接
                for old_id, old_b in list(app["vidu_bridges"].items()):
                    await old_b.close()
                    app["vidu_bridges"].pop(old_id, None)

                bridge = ViduComponentBridge(app["http"], host, vidu_key, live_id, client_secret)
                await bridge.connect()
                app["vidu_bridges"][live_id] = bridge

                return web.json_response(
                    {
                        **resp_json,
                        "live_id": live_id,
                        "bridge_ready": True,
                        "host": host,
                        "mode": "component",
                    }
                )
        except Exception as exc:
            return web.json_response({"error": f"Vidu 组件版连接失败：{exc}"}, status=502)

    async def vidu_stop_component_session(req):
        body = await req.json() if req.can_read_body else {}
        live_id = str(body.get("live_id") or "")
        if live_id:
            b = app["vidu_bridges"].pop(live_id, None)
            if b:
                await b.close()
        else:
            for k, b in list(app["vidu_bridges"].items()):
                await b.close()
                app["vidu_bridges"].pop(k, None)
        return web.json_response({"ok": True})

    async def vidu_create_session(req):
        vidu_key = get_vidu_key()
        if not vidu_key:
            return web.json_response(
                {"error": "尚未配置 Vidu API Key，请先点击右上角「配置与密钥」填写。"},
                status=400,
            )

        body = await req.json() if req.can_read_body else {}
        host = (body.get("host") or get_config_value("VIDU_HOST", "https://api.vidu.cn")).rstrip("/")
        model = body.get("model") or get_config_value("VIDU_MODEL", "vidu-s3")
        call_mode = body.get("call_mode") or "video"
        configured_img = (body.get("image_uri") or get_config_value("VIDU_AVATAR_IMAGE", "")).strip()
        image_uri = resolve_vidu_image_uri(configured_img)
        voice = (body.get("voice") or get_config_value("VIDU_VOICE", "")).strip()
        extra_persona = str(body.get("persona") or "")

        if not image_uri:
            return web.json_response(
                {"error": "请先在配置中选择本地数字人照片或填写图片 URL。"},
                status=400,
            )

        merged_persona = build_vidu_persona(app, live, extra_persona)
        payload = {
            "model": model,
            "call_mode": call_mode,
            "avatar": {
                "persona": merged_persona,
                "image_uri": image_uri,
                "voice": voice,
            },
        }

        url = f"{host}/live/s_avatar/realtime"
        headers = {
            "Authorization": f"Token {vidu_key}",
            "Content-Type": "application/json",
        }
        try:
            async with app["http"].post(url, json=payload, headers=headers) as res:
                raw = await res.read()
                try:
                    resp_json = json.loads(raw)
                except ValueError:
                    resp_json = {"raw": raw.decode("utf-8", "replace")}
                if res.status >= 400:
                    msg = (
                        resp_json.get("message")
                        or resp_json.get("error")
                        or resp_json.get("detail")
                        or f"Vidu API 返回 HTTP {res.status}"
                    )
                    return web.json_response(
                        {"error": msg, "status": res.status, "detail": resp_json},
                        status=res.status,
                    )
                live_id = (resp_json.get("live") or {}).get("id") or resp_json.get("live_id") or ""
                return web.json_response(
                    {
                        **resp_json,
                        "live_id": live_id,
                        "ws_proxy_path": f"/local/vidu/ws?live_id={live_id}" if live_id else "",
                        "persona_used": merged_persona,
                        "host": host,
                    }
                )
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return web.json_response({"error": f"无法连接 Vidu 服务：{exc}"}, status=502)

    async def vidu_get_session(req):
        vidu_key = get_vidu_key()
        if not vidu_key:
            return web.json_response({"error": "未配置 Vidu API Key"}, status=400)
        live_id = req.match_info["live_id"]
        host = get_config_value("VIDU_HOST", "https://api.vidu.cn").rstrip("/")
        url = f"{host}/live/v1/lives/{live_id}"
        headers = {"Authorization": f"Token {vidu_key}"}
        async with app["http"].get(url, headers=headers) as res:
            return web.Response(
                status=res.status,
                body=await res.read(),
                content_type=res.content_type or "application/json",
            )

    async def vidu_ws_proxy(req):
        vidu_key = get_vidu_key()
        live_id = req.query.get("live_id", "").strip()
        if not vidu_key or not live_id:
            raise web.HTTPBadRequest(text="缺少 Vidu API Key 或 live_id")

        host = get_config_value("VIDU_HOST", "https://api.vidu.cn").rstrip("/")
        parsed = urlparse(host)
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        upstream_url = f"{ws_scheme}://{parsed.netloc}/live/ws/live/connect?live_id={live_id}"

        client_ws = web.WebSocketResponse(heartbeat=25)
        await client_ws.prepare(req)

        try:
            async with app["http"].ws_connect(
                upstream_url,
                headers={"Authorization": f"Token {vidu_key}"},
                heartbeat=25,
            ) as upstream_ws:
                async def c2u():
                    async for msg in client_ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await upstream_ws.send_str(msg.data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            await upstream_ws.send_bytes(msg.data)
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                            break

                async def u2c():
                    async for msg in upstream_ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await client_ws.send_str(msg.data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            await client_ws.send_bytes(msg.data)
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                            break

                tasks = [asyncio.create_task(c2u()), asyncio.create_task(u2c())]
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        except Exception as exc:
            if not client_ws.closed:
                await client_ws.send_json({"type": "proxy_error", "error": str(exc)})
        finally:
            if not client_ws.closed:
                await client_ws.close()
        return client_ws

    async def vidu_avatar(req):
        if req.method == "GET":
            p = find_local_avatar()
            if not p:
                raise web.HTTPNotFound(text="尚未生成或上传本地数字人图片")
            return web.FileResponse(p)

        data = await req.json()
        data_url = str(data.get("data_url") or "")
        if not data_url.startswith("data:image/") or ";base64," not in data_url:
            return web.json_response({"error": "无效的图片格式"}, status=400)
        header, b64 = data_url.split(";base64,", 1)
        mime = header[5:]
        ext_map = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
        ext = ext_map.get(mime)
        if not ext:
            return web.json_response({"error": "仅支持 PNG / JPG / WEBP 图片"}, status=400)
        raw = base64.b64decode(b64)
        if len(raw) > 20 * 1024 * 1024:
            return web.json_response({"error": "图片超过 20MB 上限"}, status=400)
        for old in ("png", "jpg", "jpeg", "webp"):
            p = STATE_DIR / f"avatar.{old}"
            if p.exists():
                p.unlink()
        target = STATE_DIR / f"avatar.{ext}"
        target.write_bytes(raw)
        save_env_file(ENV_FILE, {"VIDU_AVATAR_IMAGE": "/local/vidu/avatar"})
        os.environ["VIDU_AVATAR_IMAGE"] = "/local/vidu/avatar"
        return web.json_response({"ok": True, "url": f"/local/vidu/avatar?t={int(time.time())}"})

    # ---------- Being 全场景流与直连查询 API ----------
    async def desktop_being_feed(req):
        scene = req.query.get("scene", "").strip()
        return web.json_response(monitor.feed(scene=scene, limit=100))

    async def desktop_being_query(req):
        body = await req.json()
        q = str(body.get("query") or "").strip()
        scene_id = str(body.get("scene_id") or "loom-desktop").strip()
        try:
            res = await monitor.submit_query(q, scene_id=scene_id, source="desktop")
            return web.json_response(res)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def desktop_being_stop(req):
        return web.json_response(await monitor.stop_being())

    async def desktop_chat_stream(req):
        """底部输入框直连 Being 后台 SSE 流（无需启动前台语音模型）。"""
        token = get_being_token()
        if not token:
            return web.json_response({"error": "请先在右上角「配置与密钥」填写 Being Token"}, status=400)
        body = await req.json()
        text = str(body.get("message") or "").strip()
        scene_id = str(body.get("scene_id") or "loom-desktop").strip()
        if not text:
            return web.json_response({"error": "消息不能为空"}, status=400)

        # 写入本地对话记录，供主时间线和后续语音会话共享
        with app["db"]:
            app["db"].execute(
                "INSERT INTO live_chat(role,text,at,provider) VALUES('user',?,?,'being')",
                (text, time.time()),
            )

        chat_task = asyncio.current_task()
        monitor.register_chat_task(chat_task)
        monitor.active_state.update(
            active=True,
            stream_id="",
            scene_id=scene_id,
            status="thinking",
            detail="Being 正在思考…",
            partial_text="",
            query=text[:300],
            started_at=time.time(),
            updated_at=time.time(),
        )
        monitor.broadcast_status()

        resp = web.StreamResponse(
            status=200,
            headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store"},
        )
        await resp.prepare(req)

        async def send_sse(ev: str, data: dict):
            await resp.write(f"event: {ev}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8"))

        pieces: list[str] = []
        payload = {
            "message": text,
            "scene_id": scene_id,
            "scene_meta": {"client": "loom-desktop/text", "scene_label": "桌面端文字"},
        }
        try:
            async with app["http"].post(
                app["base"] + "/api/chat/stream",
                params={"token": token},
                json=payload,
                headers={"Accept": "text/event-stream", "Content-Type": "application/json"},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=240),
            ) as upstream_res:
                if upstream_res.status == 202:
                    await send_sse("status", {"text": "Being 已受理，排队处理中…"})
                    await send_sse("done", {"text": ""})
                    await resp.write_eof()
                    return resp
                if upstream_res.status != 200 or "text/event-stream" not in (upstream_res.content_type or ""):
                    err_txt = (await upstream_res.text())[:300]
                    await send_sse("error", {"error": f"Being 返回 HTTP {upstream_res.status}: {err_txt}"})
                    await resp.write_eof()
                    return resp

                ev_name = ""
                data_lines: list[str] = []

                async def flush():
                    nonlocal ev_name, data_lines
                    if not data_lines:
                        ev_name = ""
                        return
                    raw = "\n".join(data_lines)
                    etype = ev_name or "message"
                    ev_name = ""
                    data_lines = []
                    try:
                        d = json.loads(raw)
                    except ValueError:
                        return
                    if not isinstance(d, dict):
                        return
                    if etype == "meta" and d.get("stream_id"):
                        monitor.active_state["stream_id"] = str(d["stream_id"])
                    elif etype in ("thinking", "reasoning"):
                        monitor.active_state.update(status="thinking", detail="Being 正在思考…", updated_at=time.time())
                        monitor.broadcast_status()
                        await send_sse("status", {"text": "Being 正在思考…"})
                    elif etype == "tool_use":
                        tname = d.get("name") or (d.get("tool") or {}).get("name") or "工具"
                        monitor.active_state.update(status="tool", detail=f"Being 正在调用 {tname}…", updated_at=time.time())
                        monitor.broadcast_status()
                        await send_sse("status", {"text": f"Being 正在调用 {tname}…"})
                    elif etype == "tool_result":
                        monitor.active_state.update(status="thinking", detail="工具返回结果，Being 正在整理…", updated_at=time.time())
                        monitor.broadcast_status()
                        await send_sse("status", {"text": "Being 正在整理工具结果…"})
                    elif etype == "content_block_delta":
                        delta = d.get("delta") or {}
                        chunk = delta.get("text") if isinstance(delta, dict) else None
                        if isinstance(chunk, str) and chunk:
                            pieces.append(chunk)
                            full = "".join(pieces)
                            monitor.active_state.update(
                                status="streaming",
                                detail="Being 正在回复…",
                                partial_text=full[-2000:],
                                updated_at=time.time(),
                            )
                            monitor.broadcast_status()
                            await send_sse("delta", {"text": chunk})
                    elif etype == "error":
                        err = d.get("error") or d
                        msg = err.get("message") if isinstance(err, dict) else str(err)
                        await send_sse("error", {"error": msg or "Being 返回错误"})

                async for raw_line in upstream_res.content:
                    line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                    if not line:
                        await flush()
                    elif line.startswith("event:"):
                        ev_name = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip(" "))
                await flush()

            final_text = "".join(pieces).strip()
            if final_text:
                with app["db"]:
                    app["db"].execute(
                        "INSERT INTO live_chat(role,text,at,provider) VALUES('assistant',?,?,'being')",
                        (final_text, time.time()),
                    )
                monitor._upsert_messages(
                    [
                        {
                            "id": f"local-text-{int(time.time() * 1000)}",
                            "at": time.time(),
                            "scene_id": scene_id,
                            "scene_meta": {"scene_label": "桌面端文字"},
                            "role": "assistant",
                            "content": final_text,
                        }
                    ],
                    emit_ambient=False,
                )
            await send_sse("done", {"text": final_text})
        except asyncio.CancelledError:
            try:
                await send_sse("error", {"error": "已中断"})
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                await send_sse("error", {"error": str(exc)})
            except Exception:
                pass
        finally:
            monitor.unregister_chat_task(chat_task)
            if not getattr(monitor, "_stopping", False):
                monitor.active_state.update(active=False, status="idle", detail="", partial_text="", updated_at=time.time())
                monitor.broadcast_status()
            try:
                await resp.write_eof()
            except Exception:
                pass
        return resp

    import cu_demo
    cu_demo.register(app, live, get_being_token, STATE_DIR)

    # 注册桌面端路由
    app.router.add_get("/", serve_desktop_index)
    app.router.add_get("/web/{name}", serve_web_asset)
    app.router.add_get("/live-pcm.js", serve_pcm_worklet)
    app.router.add_get("/local/desktop/context", get_desktop_context)
    app.router.add_get("/local/desktop/config", desktop_config)
    app.router.add_post("/local/desktop/config", desktop_config)
    app.router.add_get("/local/desktop/feed", desktop_being_feed)
    app.router.add_post("/local/desktop/query", desktop_being_query)
    app.router.add_post("/local/desktop/stop", desktop_being_stop)
    app.router.add_post("/local/desktop/chat/stream", desktop_chat_stream)
    app.router.add_get("/local/vidu/avatar", vidu_avatar)
    app.router.add_post("/local/vidu/avatar", vidu_avatar)
    app.router.add_post("/local/vidu/component/session", vidu_create_component_session)
    app.router.add_post("/local/vidu/component/stop", vidu_stop_component_session)
    app.router.add_post("/local/vidu/session", vidu_create_session)
    app.router.add_get("/local/vidu/session/{live_id}", vidu_get_session)
    app.router.add_get("/local/vidu/ws", vidu_ws_proxy)
    app.router.add_get("/health", lambda req: web.json_response({"ok": True, "mode": "desktop"}))

    return app


async def main():
    host = get_config_value("LOOM_DESKTOP_HOST", "127.0.0.1")
    port = int(get_config_value("LOOM_DESKTOP_PORT", "8783"))
    app = create_desktop_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    print(f"Loom Desktop running at http://{host}:{port}/", flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
