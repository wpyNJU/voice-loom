"""Local desktop Computer Use routes."""
from __future__ import annotations

import asyncio
import base64
import time
import json
import os
import sys
from typing import Any
from pathlib import Path

import aiohttp
from aiohttp import web

import computer_use

OS_PROFILE = {"name": "macOS", "window_controls": "左上角红黄绿按钮",
              "shortcuts": "Cmd+C 复制，Cmd+V 粘贴，Cmd+L 定位地址栏"}


WEB_DIR = Path(__file__).resolve().parent / "web"


def register(app, live, get_being_token, STATE_DIR):
    app["computer_use_enabled"] = sys.platform == "darwin" and os.getenv("COMPUTER_USE_ENABLED") == "1"

    def local(handler):
        async def guarded(req):
            if req.remote not in ("127.0.0.1", "::1") or req.url.host not in ("localhost", "127.0.0.1", "::1"):
                raise web.HTTPForbidden()
            origin = req.headers.get("Origin")
            if (origin or handler is cu_demo_ws) and origin != f"{req.scheme}://{req.host}":
                raise web.HTTPForbidden()
            return await handler(req)
        return guarded

    async def status(req):
        if sys.platform != "darwin":
            result = {"error": "桌面控制需要 macOS"}
        elif app["computer_use_enabled"]:
            result = await computer_use.check_status()
        else:
            result = {"trusted": False}
        return web.json_response({**result, "enabled": app["computer_use_enabled"]})

    async def serve_cu_demo(req):
        return web.FileResponse(WEB_DIR / "cu-demo.html", headers={"Cache-Control": "no-store, max-age=0"})

    async def cu_demo_tasks(req):
        import cu_state
        return web.json_response({"tasks": cu_state.list_recent_tasks(12)})

    async def cu_demo_ws(req):
        import cu_agent
        import cu_duplex
        import cu_inputs
        import cu_supervisor

        ws = web.WebSocketResponse(heartbeat=25, max_msg_size=2_000_000)
        await ws.prepare(req)
        runner = cu_agent.ComputerTaskRunner(app, OS_PROFILE)
        duplex = cu_duplex.FullDuplexRunner(app, OS_PROFILE)

        # 持续语音插话（走豆包实时 ASR，国内低延迟零翻墙，开启即进入控制状态）
        asr_state: dict[str, Any] = {
            "ws": None,
            "task": None,
            "hud": None,
            "cfg": {
                "mode": "self_hosted",
                "server_url": "",
                "api_key": "",
                "fps": 2.0,
                "max_steps": 0,
            },
        }

        async def _stop_asr() -> None:
            for tk in ("task", "mic_task", "intent_task"):
                t = asr_state.get(tk)
                asr_state[tk] = None
                if t and t is not asyncio.current_task() and not t.done():
                    t.cancel()
            mp = asr_state.get("mic_proc")
            asr_state["mic_proc"] = None
            if mp and mp.returncode is None:
                try:
                    if mp.stdin:
                        mp.stdin.write(b"QUIT\n")
                        await mp.stdin.drain()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(mp.wait(), timeout=1.0)
                except Exception:
                    try:
                        mp.kill()
                    except Exception:
                        pass
            aws = asr_state.get("ws")
            asr_state["ws"] = None
            if aws and not aws.closed:
                try:
                    await aws.close()
                except Exception:
                    pass
            shud = asr_state.get("hud")
            asr_state["hud"] = None
            if shud:
                try:
                    await shud.close()
                except Exception:
                    pass

        async def _stop_from_hud():
            await _stop_asr()
            if not ws.closed:
                await ws.send_json({"type": "asr_stopped"})

        async def _send_pcm(aws, raw, source):
            await aws.send_json({"type": "input_audio_buffer.append", "audio": base64.b64encode(raw).decode("ascii")})
            if len(raw) >= 2:
                level = max(map(abs, memoryview(raw[:len(raw)//2*2]).cast("h")))
                asr_state["peak"] = max(asr_state.get("peak", 0), level)
                now = time.monotonic()
                if now >= asr_state.get("meter_at", 0) and not ws.closed:
                    await ws.send_json({"type":"asr_level", "source":source, "peak":asr_state["peak"]})
                    asr_state.update(peak=0, meter_at=now+.25)

        async def _start_asr(cfg_in: dict[str, Any]) -> None:
            await _stop_asr()
            duplex.session_goal = ""
            duplex.dialogue_history.clear()
            asr_state["cfg"].update({k: v for k, v in cfg_in.items() if v is not None})
            token = get_being_token()
            if not token:
                await ws.send_json({"type": "asr_error", "error": "缺少 Being Token，无法连接豆包实时语音识别"})
                return
            from cascade_peer import DOUBAO_URL, _doubao_session_cfg, _wait_session_created
            doubao_url = os.getenv("DOUBAO_REALTIME_URL", DOUBAO_URL)
            aws = None
            asr_state.update(peak=0, meter_at=0)
            try:
                aws = await app["http"].ws_connect(
                    doubao_url,
                    headers={"Authorization": f"Bearer {token}"},
                    max_msg_size=8 * 1024 * 1024,
                    heartbeat=25,
                )
                await aws.send_json({
                    "type": "session.create",
                    "session": _doubao_session_cfg("仅做静音语音转写，不要输出任何回复。"),
                })
                await _wait_session_created(aws)
                await aws.send_json({"type": "input_audio_unmute.commit"})
                asr_state["ws"] = aws
            except Exception as exc:
                if aws is not None:
                    await aws.close()
                await ws.send_json({"type": "asr_error", "error": f"语音识别建连失败 {type(exc).__name__} {getattr(exc,'status','')}，请检查网络和 Being Token"})
                return

            # 优先启动 macOS 原生 VoiceProcessingIO 录音进程（系统级硬件消除外放音乐/视频声，只收人声）
            native_aec = False
            mic_bin = STATE_DIR / "loom-mic"
            mp = None
            test_only = bool(cfg_in.get("test_only"))
            if mic_bin.is_file() and not cfg_in.get("browser_mic"):
                try:
                    mp = await asyncio.create_subprocess_exec(
                        str(mic_bin), *(["--aec"] if cfg_in.get("aec") else []), stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                    async with asyncio.timeout(4):
                        while line := await mp.stderr.readline():
                            try:
                                info = json.loads(line)
                            except ValueError:
                                continue
                            if info.get("ok"):
                                asr_state["mic_proc"] = mp
                                native_aec = bool(info.get("voice_processing"))
                                break
                            if info.get("error"):
                                break
                except Exception:
                    pass
                finally:
                    if mp and asr_state.get("mic_proc") is not mp and mp.returncode is None:
                        mp.kill()
                        await mp.wait()

            async def _native_mic_pump():
                try:
                    while asr_state.get("ws") is aws and not aws.closed:
                        chunk = await asyncio.wait_for(mp.stdout.readexactly(640), 2.5)
                        await _send_pcm(aws, chunk, "系统")
                except (asyncio.IncompleteReadError, TimeoutError):
                    if asr_state.get("mic_proc") is not mp:
                        return
                    asr_state["mic_proc"] = None
                    if mp.returncode is None:
                        mp.kill()
                        await mp.wait()
                    if asr_state.get("ws") is aws and not ws.closed and not aws.closed:
                        await ws.send_json({"type":"asr_ready", "native":False, "fallback":True})
                except Exception:
                    await aws.close()

            # 开启持续语音插话即进入控制状态：若当前无任务，弹出待命 HUD（按 ESC 退出）
            if not test_only and not duplex.active:
                shud = computer_use.ControlHud()
                hud_tip = (
                    "🎙️ 系统级消噪语音控制中（自动屏蔽外放音乐）· 按 ESC 退出"
                    if native_aec else
                    "🎙️ 持续语音控制中 · 直接开口下任务或插话（按 ESC 退出）"
                )
                await shud.start(
                    hud_tip,
                    on_stop=lambda _r: asyncio.create_task(_stop_from_hud()),
                )
                asr_state["hud"] = shud
            native = asr_state.get("mic_proc") is not None
            await ws.send_json({"type": "asr_ready", "native_aec": native_aec, "native":native})
            if native:
                asr_state["mic_task"] = asyncio.create_task(_native_mic_pump())

            async def _resolve_idle(txt):
                try:
                    await _start_from_voice(txt)
                except Exception as exc:
                    if not ws.closed:
                        await ws.send_json({"type": "asr_error", "error": f"意图理解失败：{exc}"})

            async def _start_from_voice(txt):
                # 空闲控制态下开口说话：先过 System 2 极速语义入口（纠错 ASR + 融合跨轮上下文 + 过滤串音/喊停）！
                if not app.get("computer_use_enabled"):
                    if not ws.closed:
                        await ws.send_json({"type": "error", "error": "请在 macOS 的 .env 中设置 COMPUTER_USE_ENABLED=1 后重启。"})
                    return
                if asr_state.get("hud"):
                    await asr_state["hud"].update(f"🧠 System 2 理解中：{txt[:20]}…")
                frame, mime = "", "image/jpeg"
                # Do not stream an idle desktop for background conversation.
                if any(word in txt for word in ("这个", "那个", "这里", "那里", "屏幕", "左边", "右边", "当前", "画面", "上面", "下面", "刚才", "窗口", "它", "点开", "继续")):
                    frame, mime = await computer_use.capture_screen_local(max_dim=960)
                resolved = await cu_supervisor.resolve_voice_intent(
                    app["http"],
                    txt,
                    recent_dialogue=duplex.dialogue_history,
                    prior_state=cu_duplex.cu_state.related_state(duplex.last_success, txt),
                    active_goal="", session_goal=duplex.session_goal, frame=frame, mime=mime,
                    active_direction="",
                    is_running=False,
                    aliyun_key=live.qwenkey,
                    openai_key=os.getenv("OPENAI_API_KEY", ""),
                    dacall_key=os.getenv("DACALL_API_KEY", ""),
                )
                if ws.closed or aws.closed or asr_state.get("ws") is not aws or not app.get("computer_use_enabled") or duplex.active:
                    return
                intent = resolved.get("intent")
                if intent not in ("new_task", "refine") or not resolved.get("resolved_goal"):
                    if intent == "stop":
                        duplex.session_goal = ""
                    if intent == "ignore":
                        duplex.dialogue_history.append({"role": "user", "raw": txt[:160], "resolved": "无操作目标"})
                        del duplex.dialogue_history[:-12]
                    if intent == "unavailable":
                        await ws.send_json({"type": "asr_error", "error": "未能确认语音意图，本次未执行"})
                    if asr_state.get("hud"):
                        await asr_state["hud"].update("🎙️ 持续语音控制在线 · 等待你的下一句指令（按 ESC 退出）")
                    return
                final_goal = str(resolved["resolved_goal"]).strip()
                init_dir = str(resolved.get("direction") or "").strip()
                duplex.dialogue_history.append({"role": "user", "raw": txt, "resolved": final_goal})
                if len(duplex.dialogue_history) > 12:
                    del duplex.dialogue_history[:-12]
                if not ws.closed and final_goal != txt:
                    await ws.send_json({"type": "asr_text", "text": f"🧠 理解为：{final_goal}"})
                shud = asr_state.get("hud")
                asr_state["hud"] = None
                if shud:
                    await shud.close()
                c = asr_state["cfg"]
                if ws.closed or aws.closed or not app.get("computer_use_enabled") or duplex.active:
                    return
                duplex.start(
                    goal=final_goal, initial_frame=frame,
                    mode=str(c.get("mode") or "self_hosted"),
                    on_event=_on_event,
                    server_url=str(c.get("server_url") or ""),
                    server_api_key=str(c.get("api_key") or ""),
                    gemini_key=live.apikey,
                    openai_key=os.getenv("OPENAI_API_KEY", ""),
                    aliyun_key=live.qwenkey,
                    dacall_key=os.getenv("DACALL_API_KEY", ""),
                    openrouter_key=live.openrouterkey,
                    fps=float(c.get("fps") or 2.0),
                    max_steps=int(c.get("max_steps") or 0),
                    initial_direction=init_dir,
                    initial_success=str(resolved.get("success") or ""),
                    session_goal=str(resolved.get("session_goal") or ""),
                )

            async def _asr_recv():
                try:
                    async for f in aws:
                        if f.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                            break
                        e = json.loads(f.data)
                        if e.get("type") in ("error","conversation.item.input_audio_transcription.failed") or e.get("error"):
                            raise RuntimeError("ASR error")
                        if e.get("type") in ("input_audio_buffer.speech_started","conversation.item.input_audio_transcription.started"):
                            await ws.send_json({"type":"asr_speech"})
                        if e.get("type") == "conversation.item.input_audio_transcription.completed":
                            txt = (e.get("transcript") or e.get("text") or "").strip()
                            if not txt:
                                continue
                            if test_only:
                                await ws.send_json({"type":"asr_test_result", "text":txt})
                                continue
                            pending = asr_state.get("intent_task")
                            if pending and not pending.done():
                                pending.cancel()
                                prior = asr_state.get("pending_raw")
                                if prior and not duplex.active:
                                    duplex.dialogue_history.append({"role": "user", "raw": prior[:160], "resolved": "未执行，仅作语境"})
                                    del duplex.dialogue_history[:-12]
                            # Interrupt before any network/HUD await.
                            stopped = txt.rstrip("。.!！,，?？ ") in ("停下", "停止", "退出", "退出控制", "别点了", "停", "算了", "退了吧", "算了退了吧", "算了，退了吧", "别弄了", "停吧", "取消")
                            if stopped:
                                duplex.stop("用户语音喊停")
                                runner.stop("用户语音喊停")
                            steered = not stopped and duplex.steer(txt)
                            if not ws.closed:
                                await ws.send_json({"type": "asr_text", "text": txt})
                            if stopped:
                                continue
                            # 在屏幕上显示你说的话
                            if not duplex.active and asr_state.get("hud"):
                                await asr_state["hud"].show_subtitle(txt)

                            if steered:
                                await duplex.show_user_speech(txt)
                            else:
                                asr_state["pending_raw"] = txt
                                asr_state["intent_task"] = asyncio.create_task(_resolve_idle(txt))
                except asyncio.CancelledError:
                    return
                except Exception:
                    pass
                if asr_state.get("ws") is aws:
                    await _stop_asr()
                    if not ws.closed:
                        await ws.send_json({"type":"asr_error","error":"语音识别服务断开，请重新开启语音。"})

            asr_state["task"] = asyncio.create_task(_asr_recv())

        async def _clear_exit_toast():
            t = asr_state.get("exit_toast_task")
            asr_state["exit_toast_task"] = None
            if t and not t.done():
                t.cancel()
            eh = asr_state.get("exit_toast_hud")
            asr_state["exit_toast_hud"] = None
            if eh:
                await eh.close()

        async def _show_exit_toast(msg: str):
            if asr_state.get("hud"):
                await asr_state["hud"].show_ai_say(msg)
                return
            eh = asr_state.get("exit_toast_hud")
            if eh is None:
                eh = computer_use.ControlHud()
                asr_state["exit_toast_hud"] = eh
                await eh.start(msg[:46], on_stop=lambda _r: asyncio.create_task(_clear_exit_toast()))
            else:
                await eh.update(msg[:46])
            # 绝不自动收起，一直保留到有新任务启动或用户按 ESC 关闭
            await eh.show_ai_say(msg)

        async def _on_event(ev_obj):
            if not ws.closed:
                await ws.send_json({"type": "cu_task_event", **ev_obj})
            if ev_obj.get("phase") == "started":
                await _clear_exit_toast()
            if ev_obj.get("phase") in ("done", "stopped", "failed"):
                g_txt = str(ev_obj.get("goal") or duplex.last_goal or "").strip()
                s_txt = str(ev_obj.get("summary") or "").strip()
                if g_txt or s_txt:
                    duplex.dialogue_history.append({
                        "role": "system",
                        "summary": f"刚结束任务「{g_txt[:60]}」({ev_obj.get('phase')})：{s_txt[:80]}",
                    })
                    if len(duplex.dialogue_history) > 12:
                        del duplex.dialogue_history[:-12]
            # 若持续语音控制仍开着，任务结束（done/stopped/failed）后自动切回待命 HUD，让用户明确知道语音控制仍在线、并未退出
            if ev_obj.get("phase") in ("done", "stopped", "failed") and asr_state.get("ws") and not asr_state["ws"].closed and not asr_state.get("hud"):
                shud = computer_use.ControlHud()
                await shud.start(
                    "🎙️ 持续语音控制在线 · 等待你的下一句指令（按 ESC 退出）",
                    on_stop=lambda _r: asyncio.create_task(_stop_from_hud()),
                )
                asr_state["hud"] = shud
            # 无论是否开启持续语音，退出时都在屏幕上清晰弹出 AI 退出原因卡片（8.5秒自动消失，不遮挡点击）
            if ev_obj.get("phase") in ("done", "stopped", "failed"):
                s_txt = str(ev_obj.get("summary") or "").strip()
                if s_txt and s_txt != "Demo 连接已关闭":
                    ph = ev_obj.get("phase")
                    prefix = "✅ 任务完成，已退出：" if ph == "done" else ("⚠️ 任务异常退出：" if ph == "failed" else "⏹️ 已停止：")
                    await _show_exit_toast(f"{prefix}{s_txt}")

        async def _on_done(_rec):
            await cu_inputs.finish(_rec)

        async def _capture_step():
            rec = runner.current
            image, mime = await computer_use.capture_screen_local()
            cu_inputs.record(rec, "rest", image)
            return image, mime

        try:
            async for frame in ws:
                if frame.type != aiohttp.WSMsgType.TEXT:
                    break
                d = json.loads(frame.data)
                kind = d.get("type")
                if kind == "asr_start" and not app["computer_use_enabled"]:
                    await ws.send_json({"type": "asr_error", "error": "请先启用 COMPUTER_USE_ENABLED 并重启。"})
                    continue
                if kind == "asr_start":
                    await _start_asr({
                        "browser_mic": bool(d.get("browser_mic")),
                        "test_only": bool(d.get("test_only")),
                        "aec": bool(d.get("aec")),
                        "mode": d.get("mode"),
                        "server_url": d.get("server_url"),
                        "api_key": d.get("api_key"),
                        "fps": d.get("fps"),
                        "max_steps": d.get("max_steps"),
                    })
                elif kind == "asr_stop":
                    await _stop_asr()
                    await ws.send_json({"type": "asr_stopped"})
                elif kind == "audio":
                    # 原生 loom-mic 已开启系统级消噪录音时，忽略浏览器端重复音频
                    if asr_state.get("mic_proc") is not None:
                        continue
                    aws = asr_state.get("ws")
                    pcm = d.get("data") or ""
                    if aws and not aws.closed and isinstance(pcm, str) and pcm:
                        try:
                            await _send_pcm(aws, base64.b64decode(pcm, validate=True), "浏览器")
                        except Exception:
                            await aws.close()
                elif kind == "start":
                    if not app.get("computer_use_enabled"):
                        await ws.send_json({"type": "error", "error": "请在 macOS 的 .env 中设置 COMPUTER_USE_ENABLED=1 后重启。"})
                        continue
                    goal = str(d.get("goal") or "").strip()
                    if not goal:
                        await ws.send_json({"type": "error", "error": "请先输入任务需求。"})
                        continue
                    duplex.stop("切换到单步 HTTP 模式")
                    backend = str(d.get("backend") or "dacall").strip()
                    raw_ms = d.get("max_steps")
                    max_steps = 0 if raw_ms in (None, "") else max(0, int(raw_ms))
                    resume_id = str(d.get("resume_task_id") or "").strip()
                    runner.start(
                        goal=goal,
                        capture_fn=_capture_step,
                        on_event=_on_event,
                        on_done=_on_done,
                        dacall_key=os.getenv("DACALL_API_KEY", ""),
                        openai_key=os.getenv("OPENAI_API_KEY", ""),
                        aliyun_key=live.qwenkey,
                        max_steps=max_steps,
                        backend=backend,
                        include_screenshots=True,
                        resume_task_id=resume_id,
                    )
                    cu_inputs.begin(runner.current)
                elif kind == "start_duplex":
                    if not app.get("computer_use_enabled"):
                        await ws.send_json({"type": "error", "error": "请在 macOS 的 .env 中设置 COMPUTER_USE_ENABLED=1 后重启。"})
                        continue
                    goal = str(d.get("goal") or "").strip()
                    if not goal:
                        await ws.send_json({"type": "error", "error": "请先输入任务需求。"})
                        continue
                    runner.stop("切换到全双工直播模式")
                    shud = asr_state.get("hud")
                    asr_state["hud"] = None
                    if shud:
                        await shud.close()
                    mode = str(d.get("mode") or "gemini_duplex").strip()
                    server_url = str(d.get("server_url") or "").strip()
                    custom_key = str(d.get("api_key") or "").strip()
                    fps = float(d.get("fps") or 2.0)
                    raw_ms = d.get("max_steps")
                    max_steps = 0 if raw_ms in (None, "") else max(0, int(raw_ms))
                    resume_id = str(d.get("resume_task_id") or "").strip()
                    duplex.start(
                        require_review=True,
                        goal=goal,
                        mode=mode,
                        on_event=_on_event,
                        server_url=server_url,
                        server_api_key=custom_key,
                        gemini_key=live.apikey,
                        openai_key=os.getenv("OPENAI_API_KEY", ""),
                        aliyun_key=live.qwenkey,
                        dacall_key=os.getenv("DACALL_API_KEY", ""),
                        openrouter_key=live.openrouterkey,
                        fps=fps,
                        max_steps=max_steps,
                        resume_task_id=resume_id,
                    )
                elif kind == "steer":
                    txt = str(d.get("text") or "").strip()
                    if txt:
                        duplex.steer(txt)
                elif kind == "resume":
                    if not duplex.resume(str(d.get("note") or "用户在页面点击了继续执行").strip()):
                        await ws.send_json({"type":"cu_task_event", "phase":"resume_rejected",
                                            "message":"当前没有等待接管的任务。如任务已停止，请从最近任务断点续跑。"})
                elif kind == "stop":
                    runner.stop("用户在 Demo 页面点击停止")
                    duplex.stop("用户在 Demo 页面点击停止")
        finally:
            await _clear_exit_toast()
            await _stop_asr()
            runner.stop("Demo 连接已关闭")
            duplex.stop("Demo 连接已关闭")
            await ws.close()
        return ws

    app.router.add_get("/local/desktop/computer-use", local(status))
    app.router.add_get("/cu-demo", local(serve_cu_demo))
    app.router.add_get("/web/cu-demo.html", local(serve_cu_demo))
    app.router.add_get("/local/cu-demo/tasks", local(cu_demo_tasks))
    app.router.add_get("/local/cu-demo/ws", local(cu_demo_ws))
