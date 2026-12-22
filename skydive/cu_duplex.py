"""全双工桌面控制客户端。自部署网关协议和配置见 docs/computer-use.md。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
from urllib.parse import urlsplit
import struct
import time
from typing import Any, Awaitable, Callable

import aiohttp

import computer_use
import cu_state
import cu_inputs
import cu_zoom
import cu_supervisor
from game_control import GamePad, SceneGate, KEY_ACTIONS, LoadingWait
from realtime_peers import connect_peer


def _handoff(rec, event):
    log = rec.setdefault("handoff_log", [])
    log.append(dict(event=event, ts=time.time(), step=rec.get("step",0),
                    goal_version=rec.get("goal_version",1)))
    del log[:-60]
    cu_state.save_task(rec)


def _map_crop(action, crop):
    if not crop:
        return
    left, top, right, bottom = crop
    for x, y in (("x", "y"), ("x2", "y2")):
        if action.get(x) is not None and action.get(y) is not None:
            action[x] = left + min(1000, max(0, float(action[x]))) * (right-left) / 1000
            action[y] = top + min(1000, max(0, float(action[y]))) * (bottom-top) / 1000


def _temporal_diff_ratio(prev_bytes: bytes, curr_bytes: bytes) -> float:
    """极速估算相邻两帧压缩数据的时序变化比例（0.0=完全静止，1.0=剧烈变化）。"""
    if not prev_bytes:
        return 1.0
    if prev_bytes == curr_bytes:
        return 0.0
    n = min(len(prev_bytes), len(curr_bytes))
    if n == 0:
        return 1.0
    len_diff = abs(len(prev_bytes) - len(curr_bytes)) / max(len(prev_bytes), len(curr_bytes))
    # 采样 256 个均匀分布字节点比较
    step = max(1, n // 256)
    diff_cnt = 0
    total = 0
    for i in range(0, n, step):
        total += 1
        if abs(prev_bytes[i] - curr_bytes[i]) > 12:
            diff_cnt += 1
    byte_diff = diff_cnt / max(1, total)
    return min(1.0, max(len_diff * 2.5, byte_diff))


class MediaPause:
    """A pause toggle is not idempotent. One dispatch per goal version."""
    def __init__(self, goal):
        text = goal.lower()
        self.enabled = any(t in text for t in ("暂停", "pause", "停止播放")) and not any(
            t in text for t in ("然后继续", "再播放", "再恢复", "暂停后播放"))
        self.sent = False
        self.blocked = 0
        self.positions = []

    def classify(self, action):
        if not self.enabled:
            return ""
        kind = action.get("action")
        if kind in ("hotkey", "key_down", "key_hold", "hold"):
            key = str(action.get("keys", "")).lower()
            if key in ("space", "spacebar", " ", "playpause", "play_pause", "k"):
                return "block" if self.sent else "toggle"
        if kind not in ("click", "double_click"):
            return ""
        if self.sent:
            return "block"
        x, y = action.get("x"), action.get("y")
        if x is not None and y is not None and any(
            abs(float(x)-px) <= 25 and abs(float(y)-py) <= 25 for px,py in self.positions
        ):
            return "block"
        label = (str(action.get("target", "")) + " " + str(action.get("thought", ""))).lower()
        if not label.strip() or any(t in label for t in ("暂停", "停播", "播放按钮", "pause", "play button", "playback")):
            return "toggle"
        return ""

    def record(self, action, intent):
        if not self.enabled:
            return
        if action.get("action") == "click" and action.get("x") is not None and action.get("y") is not None:
            self.positions.append((float(action["x"]), float(action["y"])))
        if intent == "toggle":
            self.sent = True


class FullDuplexRunner:
    """管理全双工直播流操控会话：后台持续推流 + 流式动作执行 + 随时插话纠偏 + ESC 退出。"""

    def __init__(self, app: dict[str, Any], os_profile: dict[str, str]):
        self.app = app
        self.os_profile = os_profile
        self._task: asyncio.Task | None = None
        self._stop_flag = False
        self._stop_reason = ""
        self._control_changed = asyncio.Event()
        self._waiting_for_human = False
        self._restart_on_resume = False
        self._steer_q: asyncio.Queue[str] = asyncio.Queue()
        self._resume_q: asyncio.Queue[str] = asyncio.Queue()
        self._hud: computer_use.ControlHud | None = None
        self.active = False
        self.dialogue_history: list[dict[str, Any]] = []
        self.session_goal = ""
        self.last_success = None
        self.last_goal: str = ""
        self.last_direction: str = ""

    async def show_user_speech(self, text: str) -> None:
        if self._hud:
            await self._hud.show_subtitle(text)

    def steer(self, text: str) -> bool:
        t = (text or "").strip()
        if not self.active or not t:
            return False
        self._steer_q.put_nowait(t)
        self._control_changed.set()
        return True

    def resume(self, note: str = "") -> bool:
        if not self.active or self._stop_flag or not self._waiting_for_human or not self._resume_q.empty():
            return False
        self._resume_q.put_nowait((note or "用户已完成接管，请继续执行").strip())
        if self._restart_on_resume:
            self._control_changed.set()
        return True

    def stop(self, reason: str = "用户主动停止") -> None:
        self.session_goal = ""
        self._stop_flag = True
        self._stop_reason = reason
        if self._task and not self._task.done():
            self._task.cancel()

    def start(
        self,
        goal: str,
        mode: str,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        server_url: str = "",
        server_api_key: str = "",
        gemini_key: str = "",
        openai_key: str = "",
        aliyun_key: str = "",
        dacall_key: str = "",
        openrouter_key: str = "",
        fps: float = 2.0,
        max_steps: int = 0,
        resume_task_id: str = "",
        initial_direction: str = "",
        initial_success: str = "",
        session_goal: str = "",
        initial_frame: str = "",
        require_review: bool = False,
    ) -> None:
        previous = self._task
        if previous and not previous.done():
            self.stop("被新全双工会话替换")
        self._stop_flag = False
        self._stop_reason = ""
        while not self._steer_q.empty():
            try:
                self._steer_q.get_nowait()
            except asyncio.QueueEmpty:
                break
        self.session_goal = session_goal[:160]
        self._waiting_for_human = False
        self._restart_on_resume = mode == "self_hosted"
        self._resume_q = asyncio.Queue()
        self.active = True

        async def run_after_cleanup():
            if previous and not previous.done():
                await asyncio.gather(previous, return_exceptions=True)
            await self._run(
                goal, mode, on_event, server_url, server_api_key, gemini_key,
                openai_key, aliyun_key, dacall_key,
                max(0.5, min(5.0, fps)), max(0, int(max_steps)), resume_task_id,
                initial_direction=initial_direction, initial_success=initial_success,
                openrouter_key=openrouter_key, initial_frame=initial_frame, require_review=require_review,
            )

        self._task = asyncio.create_task(run_after_cleanup())
        self._task.add_done_callback(self._clear_cancelled_start)

    def _clear_cancelled_start(self, task):
        if task is self._task and (task.cancelled() or task.exception() is not None):
            self.active = False
            self.last_goal = self.last_direction = self.session_goal = ""

    async def _execute_local_action(
        self,
        act_obj: dict[str, Any],
        latest_img_b64: str,
        hud: computer_use.ControlHud,
        image_crop=None,
    ) -> tuple[dict[str, Any], str, dict[str, Any]]:
        act = str(act_obj.get("action") or "").strip().lower()
        target = str(act_obj.get("target") or "").strip()
        exec_args: dict[str, Any] = {"action": act}
        for k in ("target", "x", "y", "x2", "y2", "points", "text", "keys", "delta_x", "delta_y", "duration_ms"):
            if act_obj.get(k) is not None and act_obj.get(k) != "":
                exec_args[k] = act_obj[k]

        locate_tag = ""
        if act in ("click", "double_click", "right_click", "move") and target:
            ax_loc = await computer_use.find_ax_target(target)
            if ax_loc and ax_loc.get("found"):
                exec_args["x"] = ax_loc["x"]
                exec_args["y"] = ax_loc["y"]
                locate_tag = f"AX({ax_loc.get('ms', 0)}ms)"
            elif latest_img_b64:
                ocr_loc = await computer_use.find_ocr_target(latest_img_b64, target)
                if ocr_loc and ocr_loc.get("found"):
                    _map_crop(ocr_loc, image_crop)
                    exec_args["x"] = ocr_loc["x"]
                    exec_args["y"] = ocr_loc["y"]
                    locate_tag = f"OCR({ocr_loc.get('ms', 0)}ms)"
                else:
                    locate_tag = "Model"

        if act in ("click", "double_click", "right_click") and exec_args.get("x") is not None and exec_args.get("y") is not None:
            await hud.show_click(float(exec_args["x"]), float(exec_args["y"]), act)
        elif act in ("move", "scroll", "drag", "swipe") and exec_args.get("x") is not None and exec_args.get("y") is not None:
            await hud.move_ai_cursor(float(exec_args["x"]), float(exec_args["y"]))

        if self._stop_flag or not self._steer_q.empty() or not self.app.get("computer_use_enabled"):
            return {"ok": False, "error": "superseded", "skipped": True}, locate_tag, exec_args
        res = await computer_use.execute_action(exec_args)
        if act == "type" and res.get("ok") and act_obj.get("press_enter"):
            await asyncio.sleep(0.05)
            if self._steer_q.empty() and not self._stop_flag and self.app.get("computer_use_enabled"):
                res = await computer_use.execute_action({"action": "hotkey", "keys": "enter"})
        return res, locate_tag, exec_args

    async def _run(
        self,
        goal: str,
        mode: str,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        server_url: str,
        server_api_key: str,
        gemini_key: str,
        openai_key: str,
        aliyun_key: str,
        dacall_key: str,
        fps: float,
        max_steps: int,
        resume_task_id: str = "",
        initial_direction: str = "",
        initial_success: str = "",
        openrouter_key: str = "",
        initial_frame: str = "",
        require_review: bool = False,
    ) -> None:
        scope = hashlib.sha256((server_url or os.getenv("SELF_CUA_WS_URL") or "").strip().encode()).hexdigest()
        rec = cu_state.load_task(resume_task_id) if resume_task_id else None
        if not resume_task_id and mode == "self_hosted":
            candidate, exact = cu_state.checkpoint_candidate(goal, scope)
            if candidate and (exact or await cu_supervisor.confirms_continuation(
                    self.app["http"], goal, candidate["goal"], aliyun_key, openai_key, dacall_key)):
                rec = candidate
                resume_task_id = rec["id"]
                goal = rec["goal"]
                initial_direction = ""
                rec["goal_version"] = rec.get("goal_version", 1) + 1
                max_steps = rec["step"] + max_steps if max_steps else 0
                rec["max_steps"] = max_steps
                _handoff(rec, "matched_checkpoint")
        if rec:
            rec["status"] = "running"
            rec["summary"] = ""
            rec["mode"] = mode
            if goal and goal.strip() != rec["goal"]:
                cu_state.apply_resolved_intent(rec, goal, goal, is_new_task=True)
            if mode == "self_hosted" and rec.get("step"):
                rec["direction"] = rec["expected"] = ""
            if initial_direction:
                rec["direction"] = initial_direction
            cu_state.save_task(rec)
        else:
            rec = cu_state.create_task(goal=goal, mode=mode, max_steps=max_steps)
            if initial_direction:
                rec["direction"] = initial_direction
            rec["success"] = initial_success[:160]
            cu_state.save_task(rec)

        if mode == "self_hosted":
            rec["gateway_scope"] = scope
            cu_state.save_task(rec)
        rec["require_review"] = require_review
        cu_inputs.begin(rec)
        cu_inputs.record(rec, "voice.initial", initial_frame)
        self.last_goal = rec.get("goal", "")
        self.last_direction = rec.get("direction", "")

        sid = rec["id"]
        goal = rec["goal"]
        hud = computer_use.ControlHud()
        self._hud = hud
        status = "done"
        summary = ""
        step_count = int(rec.get("step") or 0)

        try:
            await hud.start(
                f"⚡ AI 全双工直播操控中 · 按 ESC 立即退出控制",
                on_stop=lambda reason: self.stop(reason),
                on_resume=lambda note: self.resume(note),
            )
            await on_event({
                "phase": "started",
                "task_id": sid,
                "goal": goal,
                "step": step_count,
                "max_steps": max_steps,
                "duplex": True,
                "mode": mode,
                "resumed": bool(resume_task_id and step_count > 0),
                "subgoals": rec.get("subgoals", []),
                "notes": rec.get("notes", []),
                "facts": rec.get("facts", []),
                "draft": rec.get("draft", ""),
            })

            resume_note = "从任务断点继续" if resume_task_id and step_count else ""

            async def run_attempt():
                rec.pop("action_state", None)
                rec["state_tracking"] = True
                prior = cu_state.related_state(self.last_success, rec["goal"])
                rec.pop("prior_state", None)
                if prior and cu_state.window_reference(prior, rec["goal"]):
                    grounded = cu_state.ground_reference({"intent":"new_task"}, prior, rec["goal"])
                    rec.update(goal=grounded["resolved_goal"], direction="", success=grounded["success"])
                if prior:
                    current = await computer_use.observe_focus(prior["window"])
                    prior["current"] = current.get("reference_state", "未知")
                    rec["prior_state"] = prior
                if mode == "self_hosted":
                    return await self._run_self_hosted(
                        rec, server_url, server_api_key, fps, max_steps, hud, on_event,
                        resume_note=resume_note,
                        openai_key=openai_key, aliyun_key=aliyun_key, dacall_key=dacall_key)
                if mode == "deepseek_duplex":
                    return await self._run_deepseek_duplex(
                        rec, openrouter_key, fps, max_steps, hud, on_event,
                        openai_key=openai_key, aliyun_key=aliyun_key, dacall_key=dacall_key)
                if mode == "gemini_duplex":
                    return await self._run_gemini_duplex(rec, gemini_key, fps, max_steps, hud, on_event)
                return "failed", f"未知全双工模式：{mode}", rec.get("step", 0)

            async def run_version():
                nonlocal resume_note
                rejected = 0
                while True:
                    result, claim, steps = await run_attempt()
                    if result != "done" or not require_review:
                        return result, claim, steps
                    if self._stop_flag or not self._steer_q.empty() or not self.app.get("computer_use_enabled"):
                        return "stopped", "验收前已停止", steps
                    version = rec.get("goal_version", 1)
                    entry = dict(ts=time.time(), step=steps, goal_version=version, source=mode,
                                 claim=str(claim)[:500], decision="pending")
                    rec.setdefault("review_log", []).append(entry)
                    cu_state.save_task(rec)
                    await hud.update("慢脑正在验收，已暂停桌面操作")
                    await on_event(dict(phase="reviewing", task_id=sid, step=steps))
                    try:
                        verdict = await cu_supervisor.review_completion(
                            self.app["http"], rec, claim, openai_key=openai_key,
                            aliyun_key=aliyun_key, dacall_key=dacall_key)
                    except asyncio.CancelledError:
                        entry["decision"] = "cancelled"
                        rec.pop("action_state", None)
                        raise
                    except Exception as exc:
                        entry["error"] = type(exc).__name__
                        verdict = None
                    if (self._stop_flag or not self._steer_q.empty() or not self.app.get("computer_use_enabled")
                            or version != rec.get("goal_version", 1)):
                        entry["decision"] = "cancelled"
                        return "stopped", "验收结果已失效", steps
                    if not cu_supervisor.valid_review(verdict):
                        entry["decision"] = "unavailable"
                        rec.pop("action_state", None)
                        return "failed", "慢脑未返回有效验收结果，未确认完成。可从最近任务断点续跑。", steps
                    decision = verdict["decision"]
                    entry.update(decision=decision, model=verdict.get("_model",""),
                                 evidence=str(verdict.get("evidence") or "")[:500],
                                 directive=str(verdict.get("directive") or "")[:300])
                    if decision == "done":
                        if rec.get("action_state"):
                            self.last_success = rec["action_state"]
                        return "done", str(verdict.get("user_message") or entry["evidence"]), steps
                    rec.pop("action_state", None)
                    if decision == "need_human":
                        message = verdict["user_message"]
                        self._waiting_for_human = True
                        self._restart_on_resume = True
                        _handoff(rec, "need_human")
                        await hud.show_ask(message)
                        await on_event(dict(phase="need_human", task_id=sid, step=steps, message=message))
                        return "stopped", message, steps
                    rejected += 1
                    rec["direction"] = entry["directive"]
                    rec["expected"] = ""
                    if rejected >= 3 or (max_steps and steps >= max_steps):
                        return "failed", "慢脑验收未通过，已暂停。"+rec["direction"], steps
                    rec["goal_version"] = version + 1
                    resume_note = ""
                    cu_state.save_task(rec)
                    await hud.update("验收未通过，继续执行：" + rec["direction"][:36])
                    await on_event(dict(phase="review_retry", task_id=sid, step=steps,
                                        directive=rec["direction"]))
                    if self._stop_flag or not self._steer_q.empty() or not self.app.get("computer_use_enabled"):
                        return "stopped", "已停止控制", steps

            while True:
                if self._stop_flag or not self.app.get("computer_use_enabled"):
                    status, summary = "stopped", "已停止控制"
                    break
                if self._steer_q.empty():
                    # Keep the utterance in the queue until the old worker has drained.
                    self._control_changed.clear()
                    worker = asyncio.create_task(run_version())
                    signal = asyncio.create_task(self._control_changed.wait())
                    try:
                        await asyncio.wait((worker, signal), return_when=asyncio.FIRST_COMPLETED)
                        if self._steer_q.empty() and not (self._restart_on_resume and self._waiting_for_human):
                            status, summary, step_count = await worker
                            break
                    finally:
                        worker.cancel()
                        signal.cancel()
                        await asyncio.gather(worker, signal, return_exceptions=True)
                if self._stop_flag or not self.app.get("computer_use_enabled"):
                    status, summary = "stopped", "已停止控制"
                    break
                # H20 may stop inference after need_human. Drain the old socket
                # before waiting, then create a clean session on explicit resume.
                resume_note = ""
                if self._restart_on_resume and self._waiting_for_human:
                    while self._resume_q.empty() and self._steer_q.empty():
                        self._control_changed.clear()
                        await self._control_changed.wait()
                    if not self._resume_q.empty():
                        note = self._resume_q.get_nowait()
                        if self._steer_q.empty():
                            resume_note = note
                            self._waiting_for_human = False
                            rec["goal_version"] = rec.get("goal_version", 1) + 1
                            rec["direction"] = rec["expected"] = ""
                            _handoff(rec, "resume_requested")
                            await hud.clear_ask()
                            await hud.update("正在重新连接快脑，等待最新画面")
                            await on_event({"phase":"human_resuming", "task_id":sid})
                            continue
                # Reopen the transport for every revision. Older GPU servers may
                # omit sequence numbers, so even their late done events are isolated.
                txt = self._steer_q.get_nowait()
                step_count = rec.get("step", 0)
                await hud.update("正在结合语音和当前画面理解指令")
                frame, mime = await computer_use.capture_screen_local(max_dim=960)
                cu_inputs.record(rec, "voice.steer", frame)
                resolved = await cu_supervisor.resolve_voice_intent(
                    self.app["http"], txt, recent_dialogue=self.dialogue_history,
                    prior_state=cu_state.related_state(self.last_success, txt),
                    session_goal=self.session_goal, active_goal=rec["goal"], active_direction=rec.get("direction", ""),
                    active_subgoals=rec.get("subgoals"), is_running=True, frame=frame, mime=mime,
                    aliyun_key=aliyun_key, openai_key=openai_key, dacall_key=dacall_key)
                intent = resolved.get("intent")
                if intent == "ignore":
                    if self._waiting_for_human:
                        status, summary = "stopped", "仍需人工处理，已停止控制"
                        break
                    continue
                if intent not in ("refine", "new_task"):
                    status, summary = "stopped", resolved.get("reason") or "语音已停止"
                    break
                self.session_goal = str(resolved.get("session_goal") or "")[:160]
                goal = resolved["resolved_goal"].strip()
                cu_state.apply_resolved_intent(rec, txt, goal, str(resolved.get("direction") or ""),
                                               is_new_task=intent == "new_task")
                rec["success"] = str(resolved.get("success") or "")[:160]
                cu_state.save_task(rec)
                self.last_goal, self.last_direction = rec["goal"], rec["direction"]
                self.dialogue_history.append({"role": "user", "raw": txt, "resolved": goal})
                del self.dialogue_history[:-12]
                self._waiting_for_human = False
                await hud.clear_ask()
                await hud.update(f"🎯 {goal[:26]}")
                await on_event({"phase": "task_state", "task_id": sid, "goal": goal,
                                "goal_version": rec["goal_version"], "subgoals": [], "notes": [],
                                "facts": rec.get("facts", []), "draft": "", "planner": "system2_voice"})
                await on_event({"phase": "steer_sent", "text": f"{txt} → {goal}"})
        except asyncio.CancelledError:
            status = "stopped"
            summary = self._stop_reason or "全双工任务已停止。"
        except Exception as exc:
            status = "failed"
            summary = f"全双工会话异常：{exc}"
        finally:
            if self._task is asyncio.current_task():
                self.active = False
                if status != "done":
                    self.session_goal = ""
                self.last_goal = self.last_direction = ""
                self._hud = None
            step_count = max(step_count, rec.get("step", 0))
            rec["status"] = status
            rec["summary"] = summary
            rec["step"] = step_count
            cu_state.save_task(rec)
            await hud.close()
            await cu_inputs.finish(rec)
            try:
                if self._task is not asyncio.current_task():
                    return
                await on_event({
                    "phase": status,
                    "task_id": sid,
                    "goal": goal,
                    "step": step_count,
                    "max_steps": max_steps,
                    "summary": summary,
                    "duplex": True,
                })
            except Exception:
                pass

    async def _run_self_hosted(
        self,
        rec: dict[str, Any],
        server_url: str,
        server_api_key: str,
        fps: float,
        max_steps: int,
        hud: computer_use.ControlHud,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        openai_key: str = "",
        aliyun_key: str = "",
        dacall_key: str = "",
        resume_note: str = "",
    ) -> tuple[str, str, int]:
        sid = rec["id"]
        goal = rec["goal"]
        before = {}
        completion_rechecks = 0
        url = (server_url or os.getenv("SELF_CUA_WS_URL") or "").strip()
        endpoint = urlsplit(url)
        if not endpoint.hostname or not (endpoint.scheme == "wss" or (
            endpoint.scheme == "ws" and endpoint.hostname in ("localhost", "127.0.0.1", "::1")
        )):
            return "failed", "请填写有效的自部署 GPU 全双工 WebSocket 地址（如 wss://gateway.example/ws/cua）", int(rec.get("step") or 0)

        api_key = server_api_key.strip() if server_api_key else ""
        if not api_key and url == os.getenv("SELF_CUA_WS_URL", "").strip():
            api_key = os.getenv("SELF_CUA_API_KEY", "").strip()
        headers = {"Authorization": f"Bearer {api_key}", "X-API-Key": api_key} if api_key else {}

        st_info = await computer_use.check_status()
        src_w = int(st_info.get("screen_width") or 1470)
        src_h = int(st_info.get("screen_height") or 956)
        os_tag = "macOS" if "macOS" in self.os_profile.get("name", "macOS") else self.os_profile.get("name", "Linux")
        latest_frame = {"b64": "", "mime": "image/jpeg"}
        stats = {"captured": 0, "sent": 0, "skipped": 0, "bytes_kb": 0, "cap_ms": 0}
        step_count = int(rec.get("step") or 0)
        final_status = "stopped"
        final_summary = ""
        server_model = "qwen4-35b-a3b"
        force_next_frame = asyncio.Event()
        force_next_frame.set()
        executing_action = False
        action_exec_lock = asyncio.Lock()
        awaiting_post_action_frame = False
        in_flight_infer = False
        infer_sent_at = 0.0
        batch_done_at = 0.0
        media = MediaPause(goal)
        last_click_pos: tuple[float, float, float] = (-999.0, -999.0, 0.0)
        post_action_min_ts = 0.0
        post_action_fallback_ts = 0.0
        control_mode = "office"  # "office" | "game"（由 System 2 慢脑自动切换与切回）
        game_crop: tuple[float, float, float, float] | None = None
        game_controls = ""
        last_type_ts = 0.0
        stream_reload_ev = asyncio.Event()
        last_action_dedup: tuple[str, str, float] = ("", "", 0.0)
        recent_clicks: list[tuple[float, float]] = []
        recent_sigs: list[str] = []
        held_keys: set[str] = set()
        pad = GamePad(computer_use.execute_action, held_keys)
        gate = SceneGate(rec)
        zoom = cu_zoom.Zoom()
        loading = LoadingWait()
        fail_streak = 0
        last_supervised_step = 0
        same_spot_replans = 0
        wake_timer = None
        resume_step = step_count
        human_paused = self._waiting_for_human = False
        blocked_click_spot: tuple[float, float, float] | None = None  # (x, y, expire_ts)
        supervisor_task: asyncio.Task | None = None
        supervisor_stop_event = asyncio.Event()
        supervisor_stop_result: dict[str, str] = {"status": "", "summary": ""}

        async def _enter_human_pause(ws_conn, msg_text: str) -> None:
            """模型需要用户接管时：不退出会话！在屏幕上弹出对话卡片，静待用户处理完点击「继续」或语音插话。"""
            nonlocal human_paused
            if human_paused:
                return
            human_paused = self._waiting_for_human = True
            _handoff(rec, "need_human")
            await pad.release()
            if held_keys:
                try:
                    await computer_use.execute_action({"action": "key_up", "keys": "all"})
                except Exception:
                    pass
                held_keys.clear()
            await hud.update("⏸️ AI 等待你接管 · 处理完点下方「继续」或直接语音说")
            await hud.show_ask(msg_text)
            await on_event({
                "phase": "need_human",
                "task_id": sid,
                "step": step_count,
                "message": msg_text,
            })

            self._control_changed.set()

        async def _sync_system1_context(ws_conn, hint_msg: str = "", include_shared_mem: bool = False) -> None:
            """把 System 2 最新的完整目标、方向指导、子目标进度和避坑点同步刷新到 System 1 的常驻上下文里。"""
            if ws_conn.closed:
                return
            ctx = cu_state.format_system1_context(rec, include_shared_mem=include_shared_mem)
            if rec.get("require_review"):
                ctx += "\n完成全部目标后才申请验收。请让屏幕显示实际交付结果及保存状态。"
                last_review = (rec.get("review_log") or [{}])[-1]
                if (last_review.get("decision") == "replan"
                        and last_review.get("goal_version") == rec.get("goal_version", 1) - 1):
                    ctx += "\n【上次验收未通过】" + last_review["directive"]
                    if rec.get("draft"):
                        ctx += "\n已有草稿：" + rec["draft"][:3000]
            if resume_note and step_count == resume_step:
                ctx += "\n【恢复执行】" + resume_note[:120] + "。先核实新画面，从当前进度继续，勿重复已完成步骤。"
                if rec.get("facts"):
                    ctx += "\n已收集资料：" + str(rec["facts"])[:1200]
                if rec.get("draft"):
                    ctx += "\n已有草稿：" + str(rec["draft"])[:3000]
            if control_mode == "office":
                ctx += "\n" + cu_zoom.PROMPT
                if media.enabled:
                    ctx += "\n暂停只切换一次。若当前显示播放三角形，说明已暂停。已发送暂停后只核实，无法确认则交还用户。"
            self.last_goal = rec.get("goal", "")
            self.last_direction = rec.get("direction", "")
            await ws_conn.send_json({
                "type": "start_task",
                "task_id": sid, "goal_version": rec.get("goal_version", 1),
                "goal": ctx,
                "task": ctx,
                "mode": control_mode,
                "os": os_tag,
                "screen_width": src_w,
                "screen_height": src_h,
            })
            if hint_msg:
                await ws_conn.send_json({"type": "interrupt", "hint": hint_msg, "text": hint_msg, "instruction": hint_msg})

        async def _switch_mode(
            ws_conn,
            target_mode: str,
            crop: Any = None,
            controls: str = "",
        ) -> None:
            """由 System 2 慢脑控制：在「办公模式(960px全屏)」与「游戏极速模式(480px裁剪窗口+精简提示+0ms等待)」之间无缝切换。"""
            nonlocal control_mode, game_crop, game_controls, awaiting_post_action_frame, in_flight_infer
            if ws_conn.closed or target_mode not in ("game", "office"):
                return
            await pad.release()
            latest_frame["b64"] = ""
            frame_crops.clear()
            if target_mode == "game":
                clean_crop: tuple[float, float, float, float] | None = None
                if isinstance(crop, (list, tuple)) and len(crop) == 4:
                    try:
                        x1, y1, x2, y2 = [max(0.0, min(1000.0, float(v))) for v in crop]
                        if x2 > x1 + 80 and y2 > y1 + 80:
                            clean_crop = (x1, y1, x2, y2)
                    except (TypeError, ValueError):
                        clean_crop = None
                control_mode = "game"
                game_crop = clean_crop
                if controls:
                    game_controls = controls.strip()[:180]
                awaiting_post_action_frame = False
                in_flight_infer = False
                stream_reload_ev.set()
                crop_tag = f"窗口裁剪[{int(clean_crop[0])},{int(clean_crop[1])}~{int(clean_crop[2])},{int(clean_crop[3])}]" if clean_crop else "全屏"
                game_prompt = pad.prompt(rec["goal"], game_controls)
                await ws_conn.send_json({
                    "type": "start_task",
                    "task_id": sid, "goal_version": rec.get("goal_version", 1),
                    "goal": game_prompt,
                    "task": game_prompt,
                    "mode": "game",
                    "os": os_tag,
                    "screen_width": src_w,
                    "screen_height": src_h,
                })
                await hud.update(f"🎮 游戏极速模式 [480px · {crop_tag}] · 按 ESC 退出")
                await hud.show_ai_say(f"🎮 已切换至游戏极速模式（480px · {crop_tag} · 目标 8 FPS）{(' · ' + game_controls) if game_controls else ''}")
                await on_event({
                    "phase": "mode_switch",
                    "task_id": sid,
                    "mode": "game",
                    "crop": list(clean_crop) if clean_crop else None,
                    "controls": game_controls,
                })
                force_next_frame.set()
            elif target_mode == "office" and control_mode != "office":
                if held_keys:
                    try:
                        await computer_use.execute_action({"action": "key_up", "keys": "all"})
                    except Exception:
                        pass
                    held_keys.clear()
                control_mode = "office"
                game_crop = None
                game_controls = ""
                awaiting_post_action_frame = False
                in_flight_infer = False
                stream_reload_ev.set()
                await _sync_system1_context(ws_conn)
                await hud.update("⚡ 办公操控模式 [960px · 全屏] · 按 ESC 立即退出控制")
                await hud.show_ai_say("💼 已切回办公模式（960px 全屏 · 完整防误触护栏）")
                await on_event({
                    "phase": "mode_switch",
                    "task_id": sid,
                    "mode": "office",
                    "crop": None,
                    "controls": "",
                })
                force_next_frame.set()

        def _spawn_supervisor(ws_conn, reason: str) -> None:
            """异步并行启动 System 2 全局反思，绝不阻塞 System 1（H20）的 250ms 高速执行流。"""
            nonlocal supervisor_task, last_supervised_step
            if supervisor_task and not supervisor_task.done():
                return
            sampled = time.monotonic()
            if not latest_frame["b64"] or human_paused:
                return
            if (gate.interested or control_mode == "game") and not gate.due(control_mode, sampled):
                return
            gate.last_request = sampled
            epoch = gate.epoch
            last_supervised_step = step_count
            snap_b64 = latest_frame["b64"]
            previous = gate.previous(snap_b64, sampled)
            snap_mime = latest_frame["mime"]
            snap_step = step_count

            async def _bg_supervise():
                nonlocal same_spot_replans, game_controls, step_count, executing_action, awaiting_post_action_frame, batch_done_at, in_flight_infer, wake_timer
                try:
                    full_reason = f"[当前模式:{control_mode}] {reason}"
                    if same_spot_replans >= 2:
                        full_reason += f"（注意：针对同一卡点已连续换路 {same_spot_replans} 次仍未突破，请审慎判断是否应直接输出 need_human 交还用户）"
                    if control_mode == "game":
                        full_reason += f" 当前按键 {pad.status()}"
                    is_game_goal = gate.interested
                    sup = await cu_supervisor.supervise_task(
                        self.app["http"],
                        rec,
                        snap_b64,
                        snap_mime,
                        trigger_reason=full_reason,
                        os_name=self.os_profile.get("name", "macOS"),
                        openai_key=openai_key,
                        aliyun_key=aliyun_key,
                        dacall_key=dacall_key,
                        fast_game_mode=(control_mode == "game" or is_game_goal), previous_frame=previous,
                    )
                    if media.sent:
                        return
                    if not sup or self._stop_flag or ws_conn.closed or not self._steer_q.empty():
                        return
                    if human_paused or epoch != gate.epoch:
                        return
                    msw = gate.decide(control_mode, sup, sampled, time.monotonic())
                    if rec["scene_log"][-1]["stale"] and (gate.interested or control_mode == "game"):
                        return
                    decision = str(sup.get("decision") or "continue").strip().lower()
                    now = time.monotonic()
                    was_waiting = now < loading.until
                    if loading.update(sup, rec.get("goal_version", 1), now):
                        if wake_timer:
                            wake_timer.cancel()
                        delay = loading.until - now
                        wake_timer = asyncio.get_running_loop().call_later(delay, force_next_frame.set)
                        awaiting_post_action_frame = False
                        in_flight_infer = False
                        async with action_exec_lock:
                            await pad.release()
                        await hud.update(f"⏳ 加载中，暂停快脑操作最多 {delay:g} 秒")
                    elif was_waiting and not loading.until:
                        force_next_frame.set()
                    rec["scene_log"][-1]["wait_ms"] = max(0, round((loading.until - now) * 1000))
                    analysis = str(sup.get("analysis") or "").strip()
                    directive = str(sup.get("directive") or "").strip()
                    user_msg = str(sup.get("user_message") or analysis).strip()
                    new_facts = sup.get("extracted_facts") if isinstance(sup.get("extracted_facts"), list) else []
                    rec["expected"] = str(sup.get("expected") or "")[:120]
                    new_draft = str(sup.get("draft") or "").strip()
                    cu_state.update_plan(
                        rec,
                        sup.get("subgoals"),
                        str(sup.get("note") or ""),
                        facts=new_facts,
                        draft=new_draft,
                        direction=directive or analysis,
                    )
                    await on_event({
                        "phase": "task_state",
                        "task_id": sid,
                        "subgoals": rec.get("subgoals", []),
                        "notes": rec.get("notes", []),
                        "facts": rec.get("facts", []),
                        "draft": rec.get("draft", ""),
                        "planner": "system2",
                    })
                    await on_event({
                        "phase": "supervisor", "scene_info": rec["scene_log"][-1],
                        "task_id": sid,
                        "step": snap_step,
                        "reason": reason,
                        "decision": "pending_review" if decision == "done" and rec.get("require_review") else decision,
                        "analysis": analysis,
                        "directive": directive,
                        "user_message": user_msg,
                        "facts_added": len(new_facts),
                        "has_draft": bool(rec.get("draft")),
                        "model": sup.get("_model", ""),
                        "ms": sup.get("_ms", 0),
                    })

                    if decision in ("done", "batch") and snap_step != step_count and not msw:
                        # A response based on a screen that preceded newer actions
                        # must not terminate the current task or issue a blind batch.
                        return
                    if decision == "done" and rec.get("require_review"):
                        return
                    if decision == "done" and not msw:
                        supervisor_stop_result["status"] = "done"
                        supervisor_stop_result["summary"] = user_msg or "全局监督确认任务已完成。"
                        supervisor_stop_event.set()
                        await ws_conn.close()
                        return

                    new_gc = str(sup.get("game_controls") or "").strip()
                    async with action_exec_lock:
                        if gate.pending_exit:
                            await pad.release()
                        if msw:
                            await _switch_mode(ws_conn, msw, crop=sup.get("game_crop"), controls=new_gc or directive)
                            return
                    if decision == "wait" or (sup.get("scene") == "loading" and decision in ("continue", "replan")):
                        # Do not send a second, unbounded wait instruction to the gateway.
                        return
                    if control_mode == "game":
                        if new_gc:
                            game_controls = new_gc[:180]
                        if decision == "need_human":
                            await _enter_human_pause(ws_conn, user_msg or "需要人工处理")
                        elif (directive or new_gc) and not gate.pending_exit:
                            hint = f"当前场景 {sup.get('scene','')}。{game_controls}。{directive[:120]}。按键状态 {pad.status()}"
                            await ws_conn.send_json({"type":"interrupt", "hint":hint, "text":hint, "instruction":hint})
                        return

                    if decision == "need_human":
                        await _enter_human_pause(ws_conn, user_msg or analysis or "需要你人工接管当前步骤，处理完成后点「继续」即可。")
                    elif decision == "batch" and not media.enabled and control_mode != "game" and isinstance(sup.get("actions"), list) and sup.get("actions"):
                        batch_list = [a for a in sup["actions"][:12] if isinstance(a, dict)]
                        has_draw = any(str(a.get("action") or "").lower() == "draw_path" for a in batch_list)
                        # 防“3秒前的慢脑抢方向盘”：若慢脑思考期间 H20 已经往前跑了 >=2 步（且非手绘任务），说明截屏已过期，绝不盲目执行旧连招导致重复输入/双开！
                        if batch_list and (not has_draw) and (step_count - snap_step >= 2):
                            if directive and not self._stop_flag and not ws_conn.closed:
                                hint_msg = f"【System 2 方向提醒】{directive}"
                                await ws_conn.send_json({"type": "interrupt", "hint": hint_msg, "text": hint_msg, "instruction": hint_msg})
                        elif batch_list:
                            async with action_exec_lock:
                                if self._stop_flag or ws_conn.closed or human_paused:
                                    return
                                executing_action = True
                                awaiting_post_action_frame = False
                                ok_cnt = 0
                                try:
                                    for b_idx, raw_b in enumerate(batch_list):
                                        if self._stop_flag or ws_conn.closed or human_paused:
                                            break
                                        bn = _normalize_h20_action(raw_b)
                                        b_act = bn["action"]
                                        if b_act in ("done", "fail", "need_human", "wait", ""):
                                            continue
                                        step_count += 1
                                        b_brief = bn["target"] or (f"{len(bn.get('points') or [])}点笔画" if b_act == "draw_path" else str(bn.get("keys") or bn.get("text") or f"{bn.get('x')},{bn.get('y')}"))
                                        await hud.update(f"⚡ 连续动作 [{b_idx+1}/{len(batch_list)}] · {b_act} {b_brief[:18]}")
                                        t_b = time.monotonic()
                                        b_res, b_loc, b_args = await self._execute_local_action(bn, latest_frame["b64"], hud)
                                        b_ms = int((time.monotonic() - t_b) * 1000)
                                        if b_res.get("ok"):
                                            ok_cnt += 1
                                        cu_state.append_step(rec, {
                                            "step": step_count,
                                            "action": b_act,
                                            "brief": b_brief[:60],
                                            "thought": bn["thought"] or analysis,
                                            "locate": b_loc or "S2-Batch",
                                            "result": "已执行，效果待核实" if b_res.get("ok") else f"失败:{b_res.get('error','')}",
                                            "ms": b_ms,
                                        })
                                        await on_event({
                                            "phase": "step",
                                            "task_id": sid,
                                            "step": step_count,
                                            "max_steps": max_steps,
                                            "action": b_act,
                                            "brief": b_brief[:60],
                                            "thought": bn["thought"] or analysis,
                                            "locate": b_loc or "S2-Batch",
                                            "model": f"{sup.get('_model', 'qwen4-max')}(连招)",
                                            "plan_ms": sup.get("_ms", 0) if b_idx == 0 else 0,
                                            "x": b_args.get("x"),
                                            "y": b_args.get("y"),
                                            "screenshot": f"data:{latest_frame['mime']};base64,{latest_frame['b64']}" if latest_frame["b64"] else "",
                                        })
                                        if not b_res.get("ok"):
                                            break
                                        await asyncio.sleep(0.06)
                                finally:
                                    executing_action = False
                                    batch_done_at = time.monotonic()
                                    in_flight_infer = False
                                if not self._stop_flag and not ws_conn.closed:
                                    hint_msg = f"【System 2 已连续执行完 {ok_cnt} 步连招】{analysis}。请根据当前最新画面继续或确认完成。"
                                    await ws_conn.send_json({"type": "interrupt", "hint": hint_msg, "text": hint_msg, "instruction": hint_msg})
                                    force_next_frame.set()
                    elif decision == "replan" and directive:
                        same_spot_replans += 1
                        draft_part = f"\n【必须原样写入的真实总结正文】：\n{rec['draft']}" if new_draft else ""
                        hint_msg = f"【System 2 换路指导】{analysis}。请执行：{directive}{draft_part}"
                        await ws_conn.send_json({"type": "interrupt", "hint": hint_msg, "text": hint_msg, "instruction": hint_msg})
                        recent_clicks.clear()
                        recent_sigs.clear()
                        force_next_frame.set()
                    elif decision == "continue":
                        same_spot_replans = 0
                        if directive or new_draft or rec.get("expected"):
                            draft_part = f"\n【已整理好的真实总结正文，进入文档后请直接原样写入】：\n{rec['draft']}" if new_draft else ""
                            hint_msg = f"【System 2 方向同步】{directive}。预期变化：{rec.get('expected') or '按画面核实'}{draft_part}"
                            await ws_conn.send_json({"type": "interrupt", "hint": hint_msg, "text": hint_msg, "instruction": hint_msg})
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    rec["supervisor_error"] = type(exc).__name__

            supervisor_task = asyncio.create_task(_bg_supervise())

        def _normalize_h20_action(raw_act: dict[str, Any]) -> dict[str, Any]:
            act = str(raw_act.get("action") or raw_act.get("type") or "").strip().lower()
            alias = {
                "left_click": "click",
                "single_click": "click",
                "press": "hotkey",
                "key": "hotkey",
                "key_press": "hotkey",
                "hold": "key_hold",
                "hold_key": "key_hold",
                "long_press": "key_hold",
                "key_down": "key_down",
                "hold_down": "key_down",
                "press_and_hold": "key_down",
                "key_up": "key_up",
                "release": "key_up",
                "release_key": "key_up",
                "mouse_drag": "drag",
                "swipe_left": "scroll",
                "swipe_right": "scroll",
                "scroll_left": "scroll",
                "scroll_right": "scroll",
                "scroll_up": "scroll",
                "scroll_down": "scroll",
                "input": "type",
                "write": "type",
                "finish": "done",
                "complete": "done",
                "stop": "done",
                "error": "fail",
                "ask_user": "need_human",
                "human": "need_human",
                "pause": "need_human",
                "wait_user": "need_human",
            }
            act = alias.get(act, act)
            out: dict[str, Any] = {
                "action": act,
                "thought": str(raw_act.get("reason") or raw_act.get("thought") or ""),
                "target": str(raw_act.get("target") or raw_act.get("app") or raw_act.get("url") or ""),
                "summary": str(raw_act.get("summary") or raw_act.get("reason") or ""),
            }
            if isinstance(raw_act.get("x"), (list, tuple)) and len(raw_act["x"]) >= 2:
                out["x"] = raw_act["x"][0]
                out["y"] = raw_act["x"][1]
            else:
                if raw_act.get("x") is not None:
                    out["x"] = raw_act["x"]
                if raw_act.get("y") is not None:
                    out["y"] = raw_act["y"]
            if raw_act.get("text") is not None:
                out["text"] = raw_act["text"]
            elif raw_act.get("content") is not None:
                out["text"] = raw_act["content"]
            if raw_act.get("keys") is not None:
                raw_keys = raw_act["keys"]
                if isinstance(raw_keys, list):
                    out["keys"] = "+".join(str(k).strip().lower() for k in raw_keys if str(k).strip())
                else:
                    out["keys"] = str(raw_keys).strip().lower()
            elif raw_act.get("key") is not None:
                raw_key = raw_act["key"]
                if isinstance(raw_key, list):
                    out["keys"] = "+".join(str(k).strip().lower() for k in raw_key if str(k).strip())
                else:
                    out["keys"] = str(raw_key).strip().lower()
            # macOS 上模型习惯输出 ctrl+l / ctrl+a / ctrl+c / ctrl+v / ctrl+t / ctrl+w / ctrl+r / ctrl+z，自动映射为 cmd+*
            if out.get("keys") and "macOS" in self.os_profile.get("name", "macOS"):
                parts = [p.strip() for p in out["keys"].split("+") if p.strip()]
                if len(parts) == 2 and parts[0] in ("ctrl", "control") and parts[1] in ("a", "c", "v", "x", "z", "l", "t", "w", "r", "f", "s", "n", "k"):
                    out["keys"] = f"cmd+{parts[1]}"
            if raw_act.get("duration_ms") is not None:
                out["duration_ms"] = raw_act["duration_ms"]
            elif raw_act.get("duration") is not None:
                try:
                    dv = float(raw_act["duration"])
                    out["duration_ms"] = int(dv * 1000) if dv <= 10.0 else int(dv)
                except (TypeError, ValueError):
                    pass
            elif raw_act.get("ms") is not None:
                out["duration_ms"] = raw_act["ms"]
            if raw_act.get("press_enter") or raw_act.get("enter") or raw_act.get("submit"):
                out["press_enter"] = True
            if raw_act.get("x2") is not None:
                out["x2"] = raw_act["x2"]
            elif raw_act.get("end_x") is not None:
                out["x2"] = raw_act["end_x"]
            elif raw_act.get("to_x") is not None:
                out["x2"] = raw_act["to_x"]
            if raw_act.get("y2") is not None:
                out["y2"] = raw_act["y2"]
            elif raw_act.get("end_y") is not None:
                out["y2"] = raw_act["end_y"]
            elif raw_act.get("to_y") is not None:
                out["y2"] = raw_act["to_y"]
            if isinstance(raw_act.get("points"), list):
                out["points"] = raw_act["points"]
            if raw_act.get("delta_x") is not None:
                out["delta_x"] = raw_act["delta_x"]
            if raw_act.get("delta_y") is not None:
                out["delta_y"] = raw_act["delta_y"]
            elif act == "scroll":
                raw_type = str(raw_act.get("action") or raw_act.get("type") or "").lower()
                direction = str(raw_act.get("direction") or "").lower()
                amount = int(raw_act.get("amount") or 5)
                if "left" in raw_type or direction == "left":
                    out["delta_x"] = amount
                    out["delta_y"] = 0
                elif "right" in raw_type or direction == "right":
                    out["delta_x"] = -amount
                    out["delta_y"] = 0
                elif "up" in raw_type or direction == "up":
                    out["delta_y"] = amount
                else:
                    out["delta_y"] = -amount
            return out

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=10)) as own_http:
            async with own_http.ws_connect(url, headers=headers, heartbeat=20, timeout=15) as ws:
                await _sync_system1_context(ws)

                async def _skip(message, action, reason):
                    await ws.send_json({
                        "type": "action_ack", "seq": message.get("seq", step_count),
                        "action_id": message.get("action_id", ""), "action": action,
                        "goal_version": rec.get("goal_version", 1),
                        "ok": False, "executed": False, "effect": "skipped",
                        "held_keys": sorted(held_keys), "ms": 0, "error": reason,
                    })

                first_frame = asyncio.Event()
                first_reply = asyncio.Event()
                previous_frame = None
                mode_seq = 0
                sent_epoch = -1
                resumed_generation = 0

                frame_crops = {}
                frame_times = {}

                async def _send_binary_jpeg(raw_jpeg: bytes, seq_num: int, ev: dict, force_infer: bool) -> None:
                    nonlocal previous_frame, mode_seq, sent_epoch, resumed_generation
                    if ws.closed or self._stop_flag or human_paused:
                        return
                    if time.monotonic() >= loading.until and resumed_generation != loading.generation:
                        resumed_generation = loading.generation
                        mode_seq = seq_num
                        force_infer = True
                    if sent_epoch != gate.epoch:
                        mode_seq, sent_epoch = seq_num, gate.epoch
                    now = time.monotonic()
                    gate.observe(latest_frame["b64"], now)
                    if gate.due(control_mode, now) and not human_paused:
                        _spawn_supervisor(ws, "按画面复查游戏阶段")
                    effect = cu_state.observe_frame(rec, previous_frame, raw_jpeg)
                    if effect == "unchanged" and control_mode == "office":
                        history = cu_state.current_history(rec)
                        if len(history) >= 2 and all(h.get("effect") == "unchanged" for h in history[-2:]):
                            _spawn_supervisor(ws, "连续两次操作后画面未变，请检查焦点、加载状态及是否需要换路")
                    previous_frame = raw_jpeg
                    flags = 0x01 if force_infer else 0x00
                    hdr = struct.pack("!BBHHIH", 0x01, flags, src_w, src_h, seq_num, 0)
                    try:
                        frame_crops[seq_num] = ev.get("crop")
                        frame_crops.pop(seq_num - 128, None)
                        frame_times[seq_num] = now
                        frame_times.pop(seq_num - 128, None)
                        cu_inputs.record(rec, "fast.h20", raw_jpeg, frame_seq=seq_num, mode=control_mode,
                                         crop=ev.get("crop"), force=force_infer, screen=[src_w, src_h],
                                         capture=ev.get("source"), size=[ev.get("w"),ev.get("h")])
                        await ws.send_bytes(hdr + raw_jpeg)
                        if resume_note and not first_frame.is_set():
                            _handoff(rec, "fresh_frame_sent")
                            _spawn_supervisor(ws, "接管后重新核对最新画面和下一步")
                        first_frame.set()
                    except (ConnectionResetError, RuntimeError, aiohttp.ClientError):
                        pass

                async def push_video_loop():
                    nonlocal awaiting_post_action_frame, in_flight_infer, infer_sent_at
                    seq = 0
                    while not self._stop_flag and not ws.closed and self.app.get("computer_use_enabled"):
                        stream_reload_ev.clear()
                        is_game = (control_mode == "game")
                        fast_stream = computer_use.ModeScreenStream(is_game, fps, game_crop, (src_w, src_h), rec)
                        cur_fps = fast_stream.fps
                        reloaded = False
                        try:
                            while not self._stop_flag and not ws.closed and self.app.get("computer_use_enabled"):
                                if stream_reload_ev.is_set():
                                    reloaded = True
                                    break
                                ev = await fast_stream.read_event()
                                if stream_reload_ev.is_set():
                                    reloaded = True
                                    break
                                if ev.get("type") == "unavailable":
                                    continue
                                if (executing_action and not is_game) or human_paused:
                                    continue
                                now_m = time.monotonic()
                                # Scene sampling must not wait behind a slow action response.
                                if gate.interested or control_mode == "game" or gate.due(control_mode, now_m):
                                    if ev.get("type") == "frame" and ev.get("data"):
                                        latest_frame["b64"] = ev["data"]
                                        gate.observe(ev["data"], now_m)
                                    if gate.due(control_mode, now_m):
                                        _spawn_supervisor(ws, "按时间复查可玩状态、菜单和结算")
                                # 办公模式严格 1 帧 1 动作（2.5s 兜底）；游戏极速模式保持 8FPS 连续推流喂满 H20 的 3 帧时序滑窗（绝不饿死视频流）！
                                if control_mode != "game" and in_flight_infer and (now_m - infer_sent_at) < 2.5 and not force_next_frame.is_set():
                                    continue
                                stats["captured"] += 1
                                ev_type = ev.get("type")
                                if awaiting_post_action_frame and control_mode != "game":
                                    if now_m < post_action_min_ts:
                                        continue
                                    # An old cached JPEG is not evidence of a post-action state.
                                    if media.sent or (ev_type == "skip" and now_m >= post_action_fallback_ts):
                                        ev = await fast_stream.fresh_frame(secrets.token_hex(8))
                                        if ev.get("type") != "frame":
                                            continue
                                        if executing_action or human_paused or self._stop_flag or stream_reload_ev.is_set():
                                            continue
                                        ev_type = "frame"
                                        rec["last_fresh_frame"] = {"step":step_count, "seq":ev.get("seq"), "ts_ms":ev.get("ts_ms")}
                                    if ev_type == "frame":
                                        b64 = str(ev.get("data") or "")
                                        if b64:
                                            raw_jpeg = base64.b64decode(b64)
                                            latest_frame["b64"] = b64
                                            latest_frame["mime"] = "image/jpeg"
                                            seq += 1
                                            stats["sent"] += 1
                                            stats["bytes_kb"] += len(raw_jpeg) // 1024
                                            stats["cap_ms"] = int(ev.get("cap_ms") or 0)
                                            awaiting_post_action_frame = False
                                            force_next_frame.clear()
                                            in_flight_infer = True
                                            infer_sent_at = now_m
                                            await _send_binary_jpeg(raw_jpeg, seq, ev, force_infer=True)
                                    else:
                                        stats["skipped"] += 1
                                        continue
                                    saved = int(round((stats["skipped"] / max(1, stats["captured"])) * 100))
                                    await on_event({"phase": "duplex_stats", "fps": cur_fps, "control_mode": control_mode, **stats, "saved_pct": saved})
                                    continue
                                want_force = force_next_frame.is_set()
                                if ev_type == "skip" and not want_force:
                                    stats["skipped"] += 1
                                elif ev_type == "frame":
                                    b64 = str(ev.get("data") or "")
                                    if b64:
                                        raw_jpeg = base64.b64decode(b64)
                                        latest_frame["b64"] = b64
                                        latest_frame["mime"] = "image/jpeg"
                                        seq += 1
                                        stats["sent"] += 1
                                        stats["bytes_kb"] += len(raw_jpeg) // 1024
                                        stats["cap_ms"] = int(ev.get("cap_ms") or 0)
                                        if want_force:
                                            force_next_frame.clear()
                                        in_flight_infer = True
                                        infer_sent_at = now_m
                                        await _send_binary_jpeg(raw_jpeg, seq, ev, force_infer=want_force)
                                elif ev_type == "skip" and want_force and latest_frame["b64"]:
                                    seq += 1
                                    force_next_frame.clear()
                                    ev.update(crop=fast_stream.crop, source=fast_stream.source)
                                    raw_jpeg = base64.b64decode(latest_frame["b64"])
                                    stats["sent"] += 1
                                    in_flight_infer = True
                                    infer_sent_at = now_m
                                    await _send_binary_jpeg(raw_jpeg, seq, ev, force_infer=True)
                                saved = int(round((stats["skipped"] / max(1, stats["captured"])) * 100))
                                await on_event({"phase": "duplex_stats", "fps": cur_fps, "control_mode": control_mode, **stats, "saved_pct": saved})
                        finally:
                            await fast_stream.close()
                        if self._stop_flag or ws.closed or not self.app.get("computer_use_enabled"):
                            return
                        if not reloaded:
                            break

                async def check_startup():
                    nonlocal final_status, final_summary
                    try:
                        await asyncio.wait_for(first_frame.wait(), timeout=8)
                        await asyncio.wait_for(first_reply.wait(), timeout=15)
                    except asyncio.TimeoutError:
                        if ws.closed or self._stop_flag or first_reply.is_set() or human_paused:
                            return
                        final_status = "failed"
                        if resume_note:
                            _handoff(rec, "resume_timeout")
                        if not first_frame.is_set():
                            final_summary = "8 秒内未发出首帧。请检查启动程序的录屏权限及屏幕采集，再重新启动。"
                        else:
                            final_summary = "首帧已发送，15 秒内 H20 未返回动作。请检查 GPU 网关和推理服务。"
                        await ws.close()

                startup_task = asyncio.create_task(check_startup())
                vid_task = asyncio.create_task(push_video_loop())
                try:
                    async for msg in ws:
                        if self._stop_flag or not self.app.get("computer_use_enabled"):
                            final_status = "stopped"
                            final_summary = self._stop_reason or "用户停止了全双工操控。"
                            break
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        d = json.loads(msg.data)
                        if not self._steer_q.empty() or d.get("goal_version", rec.get("goal_version", 1)) != rec.get("goal_version", 1):
                            continue
                        if human_paused:
                            continue
                        kind = d.get("type")
                        if resume_note and not first_frame.is_set() and kind in ("action", "action.emit", "task.done"):
                            continue
                        if kind in ("action", "action.emit", "task.done"):
                            candidate = d.get("action")
                            if isinstance(candidate, dict):
                                candidate = candidate.get("action") or candidate.get("type")
                            if kind == "task.done" or candidate == "done":
                                if media.sent and awaiting_post_action_frame:
                                    continue
                                hist = cu_state.current_history(rec)
                                prior = rec.get("prior_state")
                                if prior and prior.get("window"):
                                    focus = await computer_use.observe_focus(prior["window"])
                                    prior["current"] = focus.get("reference_state", "未知")
                                no_effect = not hist or hist[-1].get("effect") in ("unchanged", "failed", "skipped", "pending")
                                check_original = (prior and prior.get("app") and prior["app"] in rec["goal"]
                                                  and prior.get("observed") == "已最小化"
                                                  and any(w in rec["goal"].lower() for w in ("恢复", "还原", "切回", "restore")))
                                still_hidden = check_original and prior.get("current") in ("已最小化", "未最小化，非前台")
                                if check_original and prior.get("current") == "位于前台":
                                    no_effect = False
                                if prior and (still_hidden or no_effect):
                                    if completion_rechecks >= 1:
                                        final_status, final_summary = "failed", "未核实目标状态，不能确认操作成功。"
                                        break
                                    completion_rechecks += 1
                                    hint = f"本机核实：{prior.get('app','')} 原窗口状态为 {prior.get('current','未知')}。尚未确认完成，请根据目标重新判断，勿重复无效操作。"
                                    in_flight_infer = False
                                    await _sync_system1_context(ws, hint)
                                    force_next_frame.set()
                                    continue
                        if kind in ("ready", "session.ready"):
                            server_model = str(d.get("model") or server_model)
                            await on_event({"phase": "duplex_ready", "model": f"{server_model} (H20 Binary WSS)"})
                        elif kind == "error":
                            final_status = "failed"
                            final_summary = f"H20 服务端错误：{d.get('message') or d.get('error') or d}"
                            break
                        elif kind == "task.state_update":
                            cu_state.update_plan(rec, d.get("subgoals"), str(d.get("note") or ""))
                            await on_event({
                                "phase": "task_state",
                                "task_id": sid,
                                "subgoals": rec.get("subgoals", []),
                                "notes": rec.get("notes", []),
                                "planner": d.get("planner", ""),
                            })
                        elif kind in ("action", "action.emit"):
                            in_flight_infer = False
                            if human_paused or executing_action:
                                continue
                            # 刚跑完 S2-Batch 连招的 0.55s 内，直接丢弃连招前在途返回的过期 H20 动作
                            if batch_done_at and (time.monotonic() - batch_done_at) < 0.55:
                                continue
                            raw_act = d.get("action") if isinstance(d.get("action"), dict) else d
                            norm = _normalize_h20_action(raw_act)
                            act = norm["action"]
                            if not first_reply.is_set() and (not resume_note or act != "wait"):
                                first_reply.set()
                                if resume_note and act not in ("need_human", "fail"):
                                    _handoff(rec, "first_reply")
                                    await hud.update("快脑已响应，继续执行")
                                    await on_event({"phase":"human_resumed", "task_id":sid, "note":resume_note})
                            action_epoch = gate.epoch
                            sent_at = frame_times.get(d["frame_seq"]) if isinstance(d.get("frame_seq"), int) else None
                            frame_age = round((time.monotonic()-sent_at)*1000) if sent_at is not None else None
                            if time.monotonic() < loading.until or resumed_generation != loading.generation:
                                await _skip(d, act, "waiting")
                                continue
                            if (gate.epoch or loading.generation) and (sent_epoch != gate.epoch or (isinstance(d.get("frame_seq"), int) and d["frame_seq"] < mode_seq)):
                                await _skip(d, act, "stale_scene")
                                force_next_frame.set()
                                continue
                            if gate.pending_exit and act in KEY_ACTIONS:
                                await _skip(d, act, "checking_scene")
                                force_next_frame.set()
                                continue
                            zoom_request = cu_zoom.request(raw_act)
                            if zoom_request is not None:
                                if control_mode != "office" or gate.pending_exit:
                                    await _skip(d, act, "zoom_unavailable")
                                    continue
                                async with action_exec_lock:
                                    if action_epoch != gate.epoch or human_paused or self._stop_flag:
                                        continue
                                    executing_action = True
                                    try:
                                        async def observer(frame):
                                            return await cu_zoom.inspect(own_http, url, headers, frame, rec["goal"])
                                        detail_frame, hint = await zoom.look(zoom_request, rec, step_count, on_event, observer)
                                        if self._stop_flag or ws.closed or not self._steer_q.empty():
                                            continue
                                        await ws.send_json({"type":"action_ack", "seq":d.get("seq", step_count),
                                            "action_id":d.get("action_id",""), "action":act, "executed":False,
                                            "goal_version":rec.get("goal_version",1), "ok":bool(detail_frame),
                                            "effect":"observed" if detail_frame else "unavailable"})
                                        await ws.send_json(dict(type="interrupt", hint=hint, text=hint, instruction=hint))
                                    finally:
                                        executing_action = False
                                        force_next_frame.set()
                                continue
                            if act in ("need_human", "fail"):
                                await _enter_human_pause(ws, norm.get("summary") or norm.get("thought") or "AI 遇到阻碍暂停等待你的指示（可直接开口说话指导或点击继续）。")
                                continue
                            if act == "done":
                                final_status = "done"
                                final_summary = norm.get("summary") or norm.get("thought") or "H20 全双工任务已完成。"
                                break
                            if act == "fail":
                                await _enter_human_pause(ws, norm.get("summary") or norm.get("thought") or "AI 无法继续，等待你的下一步指示。")
                                continue
                            if act == "wait":
                                if control_mode == "game":
                                    # Video is already streaming. Never stall the receiver or renew a key here.
                                    rec["game_waits"] = rec.get("game_waits", 0) + 1
                                    await ws.send_json(dict(type="action_ack", seq=d.get("seq",step_count),
                                        action_id=d.get("action_id",""), action=act, ok=True, executed=False,
                                        goal_version=rec.get("goal_version",1), effect="observed", **pad.status()))
                                else:
                                    await asyncio.sleep(0.4)
                                    force_next_frame.set()
                                continue

                            now_m = time.monotonic()
                            media_intent = media.classify(norm) if control_mode == "office" else ""
                            if media_intent == "block":
                                media.blocked += 1
                                rec["blocked_media_repeats"] = media.blocked
                                await _skip(d, act, "media_toggle_already_sent")
                                if media.blocked >= 3:
                                    final_status, final_summary = "stopped", "已阻止重复切换，未能确认暂停状态。"
                                    break
                                hint = "已执行过一次操作，重复切换已拦截。请只核实最新画面，无法确认则交还用户。"
                                await ws.send_json(dict(type="interrupt", hint=hint, text=hint, instruction=hint))
                                if not awaiting_post_action_frame:
                                    force_next_frame.set()
                                continue
                            if media_intent == "toggle" and act == "double_click":
                                norm["action"] = act = "click"
                            # 防下载按钮/同一坐标被 250ms 快脑连点 10 次：若该坐标刚被冷却拦截，直接跳过点击并等慢脑复盘
                            if act == "click" and norm.get("x") is not None and norm.get("y") is not None and blocked_click_spot is not None:
                                bx, by, bexp = blocked_click_spot
                                if now_m < bexp and abs(float(norm["x"]) - bx) <= 90 and abs(float(norm["y"]) - by) <= 70:
                                    await _skip(d, act, "blocked_click")
                                    await asyncio.sleep(0.25)
                                    force_next_frame.set()
                                    continue
                                if now_m >= bexp:
                                    blocked_click_spot = None

                            # 防高危/重复动作双发（如 1.2s 内连按两次 cmd+w 误关多页，或 1.8s 内重复输入完全相同的搜索词）
                            dedup_val = str(norm.get("keys") or "").lower().strip() if act == "hotkey" else (str(norm.get("text") or "").strip() if act == "type" else "")
                            if act == "hotkey" and dedup_val in ("cmd+w", "cmd+q") and last_action_dedup[0] == "hotkey" and last_action_dedup[1] == dedup_val and (now_m - last_action_dedup[2]) < 1.2:
                                await _skip(d, act, "dedup_skipped")
                                force_next_frame.set()
                                continue
                            if act == "type" and len(dedup_val) >= 2 and last_action_dedup[0] == "type" and last_action_dedup[1] == dedup_val and (now_m - last_action_dedup[2]) < 1.8:
                                await _skip(d, act, "dedup_skipped")
                                nudge = f"刚才已经输入过「{dedup_val[:20]}」，不要重复输入，请直接按 Enter 提交或执行下一步。"
                                await ws.send_json({"type": "interrupt", "hint": nudge, "text": nudge, "instruction": nudge})
                                force_next_frame.set()
                                continue

                            # The action belongs to a specific sent frame, even after a backend change.
                            if control_mode == "game" and any(k in norm for k in ("x", "x2")):
                                seq_id = d.get("frame_seq")
                                if seq_id is None:
                                    seq_id = next(reversed(frame_crops), None)
                                if not isinstance(seq_id, int) or seq_id not in frame_crops:
                                    await _skip(d, act, "stale_frame")
                                    continue
                                _map_crop(norm, frame_crops[seq_id])

                            # 防网页按钮加载中连点两下导致“复制2份/双开笔记本”：仅办公模式生效，游戏模式零防抖！
                            if control_mode != "game" and act == "click" and norm.get("x") is not None and norm.get("y") is not None:
                                lx, ly, lts = last_click_pos
                                if (now_m - lts) < 1.2 and abs(float(norm["x"]) - lx) <= 25 and abs(float(norm["y"]) - ly) <= 25:
                                    await _skip(d, act, "click_debounce_skipped")
                                    await asyncio.sleep(0.2)
                                    force_next_frame.set()
                                    continue

                            async with action_exec_lock:
                                if time.monotonic() < loading.until or resumed_generation != loading.generation:
                                    await _skip(d, act, "waiting")
                                    continue
                                if action_epoch != gate.epoch or self._stop_flag or human_paused or (batch_done_at and (time.monotonic() - batch_done_at) < 0.55):
                                    continue
                                step_count += 1
                                if max_steps > 0 and step_count > max_steps:
                                    final_status = "failed"
                                    final_summary = f"已执行满 {max_steps} 步仍未确认完成。"
                                    break

                                lat = d.get("latency_ms") or {}
                                plan_ms = int(round(float(lat.get("e2e_ms") or lat.get("vllm_ms") or d.get("plan_ms") or 0)))
                                brief = norm["target"] or str(norm.get("keys") or norm.get("text") or f"{norm.get('x')},{norm.get('y')}")
                                await hud.update(f"⚡ H20全双工 [第 {step_count} 步 · {plan_ms}ms] · {act} {brief[:22]}")

                                t_ex = time.monotonic()
                                executing_action = True
                                awaiting_post_action_frame = False
                                is_game_dir = False
                                try:
                                    clean_k = str(norm.get("keys") or "").replace("arrow+", "").replace("arrow_", "").strip().lower()
                                    key_norm_map = {
                                        "spacebar": "space", " ": "space", "return": "enter", "esc": "escape", "del": "delete",
                                        "arrowup": "up", "arrowdown": "down", "arrowleft": "left", "arrowright": "right",
                                    }
                                    clean_k = key_norm_map.get(clean_k, clean_k)
                                    if norm.get("keys") and clean_k in ("space", "enter", "escape", "delete", "up", "down", "left", "right"):
                                        norm["keys"] = clean_k
                                    # 防止办公模式把修饰键误发成持续 key_down 导致卡键死循环；游戏模式下允许单独按住 shift！
                                    if control_mode != "game" and act == "key_down" and clean_k in ("enter", "escape", "tab", "backspace", "home", "end"):
                                        norm["action"] = "hotkey"
                                        act = "hotkey"
                                    elif act == "key_down" and clean_k in ("cmd", "command", "ctrl", "control", "alt", "opt", "option") or (
                                        act == "key_down" and clean_k == "shift" and control_mode != "game"
                                    ):
                                        # 修饰键不能单独 key_down，直接拒绝并提醒用组合 hotkey（如 cmd+left）
                                        norm["action"] = "hotkey"
                                        act = "hotkey"
                                        norm["keys"] = ""
                                    if control_mode == "office" and not before and act in ("click", "double_click", "hotkey", "open_app", "open_url"):
                                        before = await computer_use.observe_focus()
                                    game_key = control_mode == "game" and act in KEY_ACTIONS
                                    if game_key:
                                        is_game_dir = True
                                        res = await pad.apply(norm)
                                        loc_tag, exec_args = "GamePad", norm
                                    elif act == "hotkey" and not norm.get("keys"):
                                        res = {"ok": False, "error": "请勿单独按住修饰键(cmd/ctrl/shift)，请直接发送组合键 hotkey 如 cmd+left / cmd+s"}
                                        loc_tag, exec_args = "", {"action": "hotkey"}
                                    else:
                                        if held_keys and act in ("click","type","open_app","open_url"):
                                            await pad.release()
                                        res, loc_tag, exec_args = await self._execute_local_action(norm, latest_frame["b64"], hud, game_crop)
                                    # 仅在真正执行成功后才更新 held_keys，绝不把失败的 key_down 写进 held_keys 误导模型！
                                    if res.get("ok"):
                                        if act == "type":
                                            last_type_ts = time.monotonic()
                                        if act == "click" and exec_args.get("x") is not None and exec_args.get("y") is not None:
                                            last_click_pos = (float(exec_args["x"]), float(exec_args["y"]), time.monotonic())
                                        if not game_key and act == "key_down" and clean_k:
                                            held_keys.add(clean_k)
                                        elif not game_key and act == "key_up":
                                            if not clean_k or clean_k == "all":
                                                held_keys.clear()
                                            else:
                                                held_keys.discard(clean_k)
                                                held_keys.discard("spacebar")
                                    ex_ms = int((time.monotonic() - t_ex) * 1000)
                                    if control_mode == "office" and res.get("ok") and not res.get("skipped"):
                                        media.record(norm, media_intent)
                                    if res.get("ok") and dedup_val:
                                        last_action_dedup = (act, dedup_val, time.monotonic())
                                    # 先发 action_ack 再放开推流锁，确保 H20 永远先收到回执再收到动作后的新帧！
                                    await ws.send_json({
                                        "type": "action_ack",
                                        "seq": d.get("seq", step_count),
                                        "action_id": d.get("action_id", ""),
                                        "action": act,
                                        "ok": bool(res.get("ok")),
                                        "executed": bool(res.get("pressed") or res.get("released")) if game_key else bool(res.get("ok")),
                                        "effect": "skipped" if res.get("skipped") else "pending" if res.get("ok") else "failed",
                                        "goal_version": rec.get("goal_version", 1),
                                        "held_keys": sorted(held_keys),
                                        "control": res if game_key else None,
                                        "px": res.get("px"),
                                        "py": res.get("py"),
                                        "ms": ex_ms,
                                        "error": res.get("error", ""),
                                    })
                                    # 事件驱动推帧：游戏极速模式/游戏方向键/滚屏 0ms 等待；办公模式点击/输入等像素一变立刻推（最多 180ms 兜底）
                                    if control_mode == "game" or is_game_dir or act == "scroll":
                                        awaiting_post_action_frame = False
                                        force_next_frame.set()
                                    else:
                                        t_done = time.monotonic()
                                        post_action_min_ts = t_done + (0.30 if media.sent else 0.045)
                                        post_action_fallback_ts = t_done + (0.35 if act in ("open_app", "open_url") else 0.18)
                                        awaiting_post_action_frame = True
                                        force_next_frame.clear()
                                finally:
                                    executing_action = False
                            if not loc_tag and act in ("click", "double_click", "right_click", "move"):
                                loc_tag = "H20"

                            # 防原地重复点击死循环：若连续 2 次在同一区域 click，自动发 interrupt 提醒模型光标已聚焦，立刻执行下一步（如 type）
                            if act == "click" and exec_args.get("x") is not None and exec_args.get("y") is not None:
                                cx, cy = float(exec_args["x"]), float(exec_args["y"])
                                if recent_clicks and abs(cx - recent_clicks[-1][0]) <= 120 and abs(cy - recent_clicks[-1][1]) <= 80:
                                    recent_clicks.append((cx, cy))
                                else:
                                    recent_clicks[:] = [(cx, cy)]
                            else:
                                recent_clicks.clear()

                            cu_state.append_step(rec, {
                                "step": step_count,
                                "action": act,
                                "ts": time.time(), "frame_seq": d.get("frame_seq"), "frame_age_ms": frame_age,
                                "click_xy": [exec_args.get("x"), exec_args.get("y")] if act in ("click","double_click","right_click") else None,
                                "click_px": [res.get("px"), res.get("py")] if "px" in res else None,
                                "brief": brief[:60],
                                "effect": "skipped" if res.get("skipped") else "pending" if res.get("ok") else "failed",
                                "mode": control_mode, "plan_ms": plan_ms,
                                "control": res if game_key else None,
                                "thought": norm["thought"],
                                "locate": loc_tag,
                                "result": ("已过滤" if res.get("skipped") else "已执行，效果待核实" if res.get("ok") else f"失败:{res.get('error','')}"),
                                "ms": ex_ms,
                            })
                            await on_event({
                                "phase": "step", "control": res if game_key else None,
                                "task_id": sid,
                                "step": step_count,
                                "max_steps": max_steps,
                                "action": act,
                                "brief": brief[:60],
                                "thought": norm["thought"],
                                "locate": loc_tag,
                                "model": f"{server_model}(H20)",
                                "plan_ms": plan_ms,
                                "x": exec_args.get("x"),
                                "y": exec_args.get("y"),
                                "screenshot": f"data:{latest_frame['mime']};base64,{latest_frame['b64']}" if latest_frame["b64"] else "",
                            })
                            if res.get("skipped"):
                                if control_mode == "game":
                                    _spawn_supervisor(ws, "按键已过滤，请检查键位和当前场景")
                                continue
                            if not res.get("ok"):
                                fail_streak += 1
                            else:
                                fail_streak = 0

                            if media.sent:
                                continue
                            if control_mode == "game":
                                if act == "click":
                                    _spawn_supervisor(ws, "检查菜单、焦点或键位")
                                continue

                            # 检测卡点/周期循环/每 10 步全局复盘 → 触发 System 2 全局监督大脑（自主决定 continue / replan 绕路 / need_human 交还用户 / done）
                            sig_brief = f"{int(float(exec_args['x'])//100)},{int(float(exec_args['y'])//100)}" if (act == "click" and exec_args.get("x") is not None and exec_args.get("y") is not None) else brief[:24]
                            recent_sigs.append(f"{act}:{sig_brief}")
                            if len(recent_sigs) > 8:
                                del recent_sigs[:-8]
                            in_cycle = (
                                (len(recent_sigs) >= 6 and recent_sigs[-6:-3] == recent_sigs[-3:])
                                or (len(recent_sigs) >= 6 and recent_sigs[-6:-4] == recent_sigs[-4:-2] == recent_sigs[-2:])
                                or (len(recent_sigs) >= 4 and len(set(recent_sigs[-4:])) == 1)
                            )

                            sup_reason = ""
                            is_game_goal_now = gate.interested
                            sup_interval = 10 if control_mode == "game" else (3 if is_game_goal_now else 8)
                            if in_cycle:
                                sup_reason = "检测到重复动作循环，评估是换策略绕路还是需要人工接管"
                            elif len(recent_clicks) >= 3:
                                sup_reason = "连续多次点击同一区域，检查是否已聚焦或页面只读/需登录"
                            elif fail_streak >= 2:
                                sup_reason = "连续动作执行失败，需要全局重新规划"
                            elif len(cu_state.current_history(rec)) == 1 and not rec.get("subgoals"):
                                sup_reason = "任务开局拆解全局子目标"
                            elif act == "scroll" and (step_count - last_supervised_step >= 3):
                                sup_reason = f"浏览滚动中（第 {step_count} 步），异步摘录当前画面真实信息"
                            elif step_count - last_supervised_step >= sup_interval:
                                sup_reason = f"{'游戏场外教练巡检' if control_mode == 'game' else ('游戏切入检测' if is_game_goal_now else '阶段性异步同步')}（第 {step_count} 步），评估策略与是否需要切换模式"

                            if sup_reason:
                                _spawn_supervisor(ws, sup_reason)
                            elif len(recent_clicks) >= 2:
                                cx_b, cy_b = recent_clicks[-1]
                                blocked_click_spot = (cx_b, cy_b, time.monotonic() + 5.0)
                                _spawn_supervisor(ws, "同一按钮被连续点击2次，检查是否已在下载/加载中，防止重复点击")
                                nudge = "你已经点击过这个位置了！如果是在下载文件/打开页面，请等待不要重复点击下载按钮；如果是在输入框请直接 type。"
                                await ws.send_json({"type": "interrupt", "hint": nudge, "text": nudge, "instruction": nudge})
                                recent_clicks.clear()
                            elif len(recent_sigs) >= 4 and len(set(recent_sigs[-4:])) >= 3:
                                same_spot_replans = 0
                            # 已由事件驱动推帧（awaiting_post_action_frame）在像素变化时第一时间发帧，无需再盲睡 250ms
                        elif kind == "task.done":
                            final_status = "done"
                            final_summary = str(d.get("summary") or "全双工任务已完成。")
                            break
                        elif kind == "task.fail":
                            final_status = "failed"
                            final_summary = str(d.get("summary") or "全双工任务失败。")
                            break
                finally:
                    vid_task.cancel()
                    if wake_timer:
                        wake_timer.cancel()
                    if supervisor_task:
                        supervisor_task.cancel()
                    try:
                        await pad.close()
                    except Exception:
                        pass
                    # 无论正常结束、ESC 退出还是异常，强制松开所有持续按住的按键，防止卡键！
                    if held_keys:
                        try:
                            await computer_use.execute_action({"action": "key_up", "keys": "all"})
                        except Exception:
                            pass
                        held_keys.clear()
                    if supervisor_stop_event.is_set() and supervisor_stop_result["status"]:
                        final_status = supervisor_stop_result["status"]
                        final_summary = supervisor_stop_result["summary"]
                    if supervisor_task and not supervisor_task.done():
                        supervisor_task.cancel()
                    startup_task.cancel()
                    vid_task.cancel()
                    if not ws.closed:
                        try:
                            await ws.send_json({"type": "stop_task", "reason": final_summary or self._stop_reason})
                        except Exception:
                            pass
                    await asyncio.gather(
                        startup_task, vid_task,
                        *([supervisor_task] if supervisor_task else []),
                        return_exceptions=True,
                    )

        if final_status == "done" and before and not self._stop_flag and self._steer_q.empty():
            after = await computer_use.observe_focus(before.get("window", ""))
            item = cu_state.action_state(rec, before, after)
            if item:
                rec["action_state"] = item
                if not rec.get("require_review"):
                    self.last_success = item
                if item.get("app") and item.get("observed") == "已最小化":
                    final_summary = f"本机确认：{item['app']} 原窗口已最小化。"
        return final_status, final_summary or "全双工连接已结束。", step_count

    async def _run_gemini_duplex(
        self,
        rec: dict[str, Any],
        gemini_key: str,
        fps: float,
        max_steps: int,
        hud: computer_use.ControlHud,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> tuple[str, str, int]:
        sid = rec["id"]
        goal = rec["goal"]
        if not gemini_key:
            return "failed", "未配置 GEMINI_API_KEY，无法启动 Gemini 4 Live 全双工模式。", int(rec.get("step") or 0)

        http: aiohttp.ClientSession = self.app["http"]
        latest_frame = {"b64": "", "mime": "image/jpeg"}
        stats = {"captured": 0, "sent": 0, "skipped": 0, "bytes_kb": 0}
        step_count = int(rec.get("step") or 0)
        final_status = "stopped"
        final_summary = ""

        tools = [
            {
                "name": "computer_use",
                "description": (
                    f"在 {self.os_profile.get('name', 'macOS')} 上执行单个桌面动作（{self.os_profile.get('window_controls', '')}；"
                    f"快捷键：{self.os_profile.get('shortcuts', '')}）。点击带文字按钮务必填 target 同时给出估计的 x/y（0~1000）。不要按 escape。"
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "thought": {"type": "STRING", "description": "20字内说明原因"},
                        "action": {"type": "STRING", "description": "click|double_click|right_click|type|hotkey|scroll|open_app|open_url"},
                        "target": {"type": "STRING", "description": "目标按钮文字/应用名/https网址"},
                        "x": {"type": "STRING", "description": "0~1000横坐标"},
                        "y": {"type": "STRING", "description": "0~1000纵坐标"},
                        "text": {"type": "STRING", "description": "要输入的文本"},
                        "keys": {"type": "STRING", "description": "快捷键如 cmd+l / enter"},
                        "delta_y": {"type": "STRING", "description": "滚动行数如 -5"},
                    },
                    "required": ["action"],
                },
            },
            {
                "name": "finish_task",
                "description": "当直播画面确认用户总目标已完成，或确实无法继续时调用。",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "status": {"type": "STRING", "description": "done 或 fail"},
                        "summary": {"type": "STRING", "description": "简短中文总结"},
                    },
                    "required": ["status", "summary"],
                },
            },
        ]

        sys_prompt = (
            f"你是运行在 {self.os_profile.get('name', 'macOS')} 上的全双工实时直播桌面操控代理。"
            "你会持续收到用户桌面的实时视频流帧。请根据实时画面直接连续调用 computer_use 工具推进任务，"
            "每完成一步观察最新直播画面再执行下一步，不要废话；一旦从画面确认总目标已完成，立刻调用 finish_task(status='done', summary='...')。"
            "绝不要按 escape 键。"
        )

        async with connect_peer(http, "gemini", gemini_key) as peer:
            await peer.setup(sys_prompt, {}, tools)
            await on_event({"phase": "duplex_ready", "model": "gemini-4-live (全双工视频流)"})

            # 先推送第 1 帧再发总目标，保证模型一开始就有画面
            first_b64, first_mime = await computer_use.capture_screen_local(max_dim=960)
            if first_b64:
                latest_frame["b64"] = first_b64
                latest_frame["mime"] = first_mime
                stats["captured"] += 1
                stats["sent"] += 1
                cu_inputs.record(rec, "fast.gemini", first_b64)
                await peer.video(first_b64, first_mime)
            await peer.text(f"{cu_state.format_prompt_memory(rec)}\n{rec.get('direction', '')}\n请看着实时桌面画面立刻继续执行下一步。")

            async def push_video_loop():
                fast_stream = computer_use.FastScreenStream(fps=fps, width=960, quality=0.62)
                if await fast_stream.start():
                    try:
                        while not self._stop_flag and self.app.get("computer_use_enabled"):
                            ev = await fast_stream.read_event(timeout=max(3.0, 2.0 / fps))
                            if ev is None:
                                break
                            stats["captured"] += 1
                            if ev.get("type") == "skip":
                                stats["skipped"] += 1
                            elif ev.get("type") == "frame":
                                b64 = str(ev.get("data") or "")
                                if b64:
                                    latest_frame["b64"] = b64
                                    latest_frame["mime"] = "image/jpeg"
                                    stats["sent"] += 1
                                    stats["bytes_kb"] += int(ev.get("bytes") or 0) // 1024
                                    stats["cap_ms"] = int(ev.get("cap_ms") or 0)
                                    cu_inputs.record(rec, "fast.gemini", b64)
                                    await peer.video(b64, "image/jpeg")
                            saved = int(round((stats["skipped"] / max(1, stats["captured"])) * 100))
                            await on_event({"phase": "duplex_stats", "fps": fps, **stats, "saved_pct": saved})
                    finally:
                        await fast_stream.close()
                    if self._stop_flag or not self.app.get("computer_use_enabled"):
                        return

                prev_raw = base64.b64decode(first_b64) if first_b64 else b""
                last_key_at = time.monotonic()
                interval = 1.0 / fps
                while not self._stop_flag and self.app.get("computer_use_enabled"):
                    t0 = time.monotonic()
                    b64, mime = await computer_use.capture_screen_local(max_dim=960)
                    if b64:
                        stats["captured"] += 1
                        raw = base64.b64decode(b64)
                        latest_frame["b64"] = b64
                        latest_frame["mime"] = mime
                        diff = _temporal_diff_ratio(prev_raw, raw)
                        now = time.monotonic()
                        is_key = (not prev_raw) or (now - last_key_at >= 6.0)
                        if is_key or diff >= 0.015:
                            prev_raw = raw
                            if is_key:
                                last_key_at = now
                            stats["sent"] += 1
                            stats["bytes_kb"] += len(raw) // 1024
                            cu_inputs.record(rec, "fast.gemini", b64)
                            await peer.video(b64, mime)
                        else:
                            stats["skipped"] += 1
                        saved = int(round((stats["skipped"] / max(1, stats["captured"])) * 100))
                        await on_event({"phase": "duplex_stats", "fps": fps, **stats, "saved_pct": saved})
                    dt = time.monotonic() - t0
                    await asyncio.sleep(max(0.05, interval - dt))

            vid_task = asyncio.create_task(push_video_loop())
            last_action_at = time.monotonic()
            try:
                async for data in peer.events():
                    if self._stop_flag or not self.app.get("computer_use_enabled"):
                        final_status = "stopped"
                        final_summary = self._stop_reason or "用户停止了全双工操控。"
                        break
                    calls = (data.get("toolCall") or {}).get("functionCalls") or []
                    for fc in calls:
                        name, call_id = fc["name"], fc["id"]
                        args = fc.get("args") or {}
                        if name == "finish_task":
                            st = str(args.get("status") or "done").lower()
                            final_status = "done" if st == "done" else "failed"
                            final_summary = str(args.get("summary") or ("任务已完成" if final_status == "done" else "任务失败"))
                            await peer.tool_result(call_id, name, {"ok": True})
                            return final_status, final_summary, step_count
                        if name == "computer_use":
                            step_count += 1
                            if max_steps > 0 and step_count > max_steps:
                                final_status = "failed"
                                final_summary = f"已执行满 {max_steps} 步仍未确认完成。"
                                return final_status, final_summary, step_count
                            plan_ms = int((time.monotonic() - last_action_at) * 1000)
                            act = str(args.get("action") or "")
                            brief = str(args.get("target") or args.get("keys") or args.get("text") or f"{args.get('x')},{args.get('y')}")
                            await hud.update(f"⚡ Gemini全双工 [第 {step_count} 步] · {act} {brief[:24]}")
                            res, loc_tag, exec_args = await self._execute_local_action(args, latest_frame["b64"], hud)
                            cu_state.append_step(rec, {
                                "step": step_count,
                                "action": act,
                                "brief": brief[:60],
                                "thought": str(args.get("thought") or ""),
                                "locate": loc_tag,
                                "result": "已执行，效果待核实" if res.get("ok") else f"失败:{res.get('error','')}",
                            })
                            await on_event({
                                "phase": "step",
                                "task_id": sid,
                                "step": step_count,
                                "max_steps": max_steps,
                                "action": act,
                                "brief": brief[:60],
                                "thought": str(args.get("thought") or ""),
                                "locate": loc_tag,
                                "model": "gemini-4-live(全双工)",
                                "plan_ms": plan_ms,
                                "x": exec_args.get("x"),
                                "y": exec_args.get("y"),
                                "screenshot": f"data:{latest_frame['mime']};base64,{latest_frame['b64']}" if latest_frame["b64"] else "",
                            })
                            await asyncio.sleep(0.35)
                            last_action_at = time.monotonic()
                            await peer.tool_result(call_id, name, res)
            finally:
                vid_task.cancel()
                await asyncio.gather(vid_task, return_exceptions=True)

        return final_status, final_summary or "全双工连接已结束。", step_count

    async def _run_deepseek_duplex(
        self,
        rec: dict[str, Any],
        openrouter_key: str,
        fps: float,
        max_steps: int,
        hud: computer_use.ControlHud,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        openai_key: str = "",
        aliyun_key: str = "",
        dacall_key: str = "",
    ) -> tuple[str, str, int]:
        """使用 OpenRouter deepseek/deepseek-v4.1-flash 作为 System 1 快脑的全双工直播流（配 6~8FPS GPU 采集 + 0.1ms daemon + System 2 慢脑 + 办公/游戏双模式）。"""
        or_key = (openrouter_key or os.getenv("OPENROUTER_API_KEY") or "").strip()
        if not or_key:
            return "failed", "未配置 OpenRouter API Key（credentials/openrouter.key），无法使用 DeepSeek V4.1 Flash 快脑。", int(rec.get("step") or 0)

        sid = rec["id"]
        model_id = "deepseek/deepseek-v4.1-flash"
        url = "https://openrouter.ai/api/v1/chat/completions"
        step_count = int(rec.get("step") or 0)
        final_status = "stopped"
        final_summary = ""
        latest_frame = {"b64": "", "mime": "image/jpeg"}
        frame_ring: list[str] = []
        frame_ready = asyncio.Event()
        stats = {"captured": 0, "sent": 0, "skipped": 0, "bytes_kb": 0, "cap_ms": 0}
        held_keys: set[str] = set()
        pad = GamePad(computer_use.execute_action, held_keys)
        gate = SceneGate(rec)
        zoom = cu_zoom.Zoom()
        loading = LoadingWait()
        control_mode = "office"
        game_crop: tuple[float, float, float, float] | None = None
        game_controls = ""
        stream_reload_ev = asyncio.Event()
        human_paused = self._waiting_for_human = False
        steer_notes: list[str] = []
        last_supervised_step = 0
        supervisor_task: asyncio.Task | None = None
        last_type_ts = 0.0

        await on_event({"phase": "duplex_ready", "model": f"{model_id} (OpenRouter 快脑)"})

        async def _capture_loop():
            display = await computer_use.check_status()
            screen = (display.get("screen_width"), display.get("screen_height"))
            while not self._stop_flag and self.app.get("computer_use_enabled"):
                stream_reload_ev.clear()
                is_game = (control_mode == "game")
                fs = computer_use.ModeScreenStream(is_game, fps, game_crop, screen, rec)
                cur_fps = fs.fps
                reloaded = False
                try:
                    while not self._stop_flag and self.app.get("computer_use_enabled"):
                        if stream_reload_ev.is_set():
                            reloaded = True
                            break
                        ev = await fs.read_event()
                        if stream_reload_ev.is_set():
                            reloaded = True
                            break
                        if ev.get("type") == "unavailable":
                            continue
                        stats["captured"] += 1
                        if ev.get("type") == "frame":
                            b64 = str(ev.get("data") or "")
                            if b64:
                                latest_frame["b64"] = b64
                                latest_frame["mime"] = "image/jpeg"
                                latest_frame["crop"] = ev.get("crop")
                                frame_ring.append(b64)
                                if len(frame_ring) > 3:
                                    del frame_ring[:-3]
                                stats["sent"] += 1
                                stats["bytes_kb"] += len(b64) * 3 // 4096
                                stats["cap_ms"] = int(ev.get("cap_ms") or 0)
                                frame_ready.set()
                        else:
                            stats["skipped"] += 1
                        now = time.monotonic()
                        gate.observe(latest_frame["b64"], now)
                        if gate.due(control_mode, now):
                            _spawn_s2("按画面复查游戏阶段")
                        saved = int(round((stats["skipped"] / max(1, stats["captured"])) * 100))
                        await on_event({"phase": "duplex_stats", "fps": cur_fps, "control_mode": control_mode, **stats, "saved_pct": saved})
                finally:
                    await fs.close()
                if not reloaded:
                    break

        async def _resume_loop():
            nonlocal human_paused
            while not self._stop_flag:
                note = await self._resume_q.get()
                if human_paused:
                    human_paused = self._waiting_for_human = False
                    await hud.clear_ask()
                    steer_notes.append(f"用户已人工接管完毕：{note}")
                    await on_event({"phase": "human_resumed", "task_id": sid, "note": note})

        def _spawn_s2(reason: str) -> None:
            nonlocal supervisor_task, last_supervised_step
            if supervisor_task and not supervisor_task.done():
                return
            sampled = time.monotonic()
            if not latest_frame["b64"] or human_paused:
                return
            if (gate.interested or control_mode == "game") and not gate.due(control_mode, sampled):
                return
            gate.last_request = sampled
            epoch = gate.epoch
            last_supervised_step = step_count
            snap_b64 = latest_frame["b64"]
            previous = gate.previous(snap_b64, sampled)
            if not snap_b64:
                return
            is_gg = gate.interested

            async def _bg():
                nonlocal control_mode, game_crop, game_controls, human_paused
                try:
                    sup = await cu_supervisor.supervise_task(
                        self.app["http"], rec, snap_b64, "image/jpeg",
                        trigger_reason=f"[当前模式:{control_mode}] {reason}" + (f" 当前按键 {pad.status()}" if control_mode == "game" else ""),
                        os_name=self.os_profile.get("name", "macOS"),
                        openai_key=openai_key, aliyun_key=aliyun_key, dacall_key=dacall_key,
                        fast_game_mode=(control_mode == "game" or is_gg), previous_frame=previous,
                    )
                    if not sup or self._stop_flag or human_paused or epoch != gate.epoch:
                        return
                    msw = gate.decide(control_mode, sup, sampled, time.monotonic())
                    if rec["scene_log"][-1]["stale"] and (is_gg or control_mode == "game"):
                        return
                    now = time.monotonic()
                    started_wait = loading.update(sup, rec.get("goal_version", 1), now)
                    rec["scene_log"][-1]["wait_ms"] = max(0, round((loading.until - now) * 1000))
                    if gate.pending_exit or msw or started_wait:
                        await pad.release()
                    if msw:
                        latest_frame["b64"] = ""
                        frame_ring.clear()
                        frame_ready.clear()
                    directive = str(sup.get("directive") or "").strip()
                    analysis = str(sup.get("analysis") or "").strip()
                    cu_state.update_plan(rec, sup.get("subgoals"), str(sup.get("note") or ""), facts=sup.get("extracted_facts"), draft=str(sup.get("draft") or ""), direction=directive or analysis)
                    new_gc = str(sup.get("game_controls") or "").strip()
                    if new_gc and (msw == "game" or control_mode == "game"):
                        game_controls = new_gc[:180]
                    if msw == "game" and control_mode != "game":
                        raw_c = sup.get("game_crop")
                        clean_c = None
                        if isinstance(raw_c, (list, tuple)) and len(raw_c) == 4:
                            try:
                                x1, y1, x2, y2 = [max(0.0, min(1000.0, float(v))) for v in raw_c]
                                if x2 > x1 + 80 and y2 > y1 + 80:
                                    clean_c = (x1, y1, x2, y2)
                            except (TypeError, ValueError):
                                pass
                        control_mode = "game"
                        game_crop = clean_c
                        stream_reload_ev.set()
                        await hud.show_ai_say(f"🎮 DeepSeek 快脑已切入游戏极速模式（480px · {'裁剪窗口' if clean_c else '全屏'}）")
                    elif msw == "office" and control_mode == "game":
                        if held_keys:
                            await computer_use.execute_action({"action": "key_up", "keys": "all"})
                            held_keys.clear()
                        control_mode = "office"
                        game_crop = None
                        game_controls = ""
                        stream_reload_ev.set()
                        await hud.show_ai_say("💼 DeepSeek 快脑已切回办公模式（960px 全屏）")
                    if directive and sup.get("scene") != "loading" and sup.get("decision") != "wait":
                        steer_notes.append(f"慢脑指导：{directive}")
                        if len(steer_notes) > 3:
                            del steer_notes[:-3]
                        if control_mode == "game":
                            await hud.show_ai_say(f"🧠 慢脑教练指挥：{directive}")
                    await on_event({
                        "phase": "supervisor", "scene_info": rec["scene_log"][-1], "task_id": sid, "step": step_count, "reason": reason,
                        "decision": "pending_review" if rec.get("require_review") and sup.get("decision") == "done" else sup.get("decision", "continue"), "analysis": analysis, "directive": directive,
                        "model": sup.get("_model", ""), "ms": sup.get("_ms", 0),
                    })
                except Exception as exc:
                    rec["supervisor_error"] = type(exc).__name__

            supervisor_task = asyncio.create_task(_bg())

        zoom_view = None
        cap_task = asyncio.create_task(_capture_loop())
        resume_task = asyncio.create_task(_resume_loop())
        try:
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=8, keepalive_timeout=60)) as ds_http:
                while not self._stop_flag and self.app.get("computer_use_enabled"):
                    if human_paused:
                        await asyncio.sleep(0.25)
                        continue
                    if not latest_frame["b64"] or control_mode == "game":
                        try:
                            await asyncio.wait_for(frame_ready.wait(), timeout=3.0)
                        except asyncio.TimeoutError:
                            continue
                    frame_ready.clear()
                    request_epoch = gate.epoch
                    request_crop = latest_frame.get("crop")
                    request_generation = loading.generation
                    if not latest_frame["b64"] or gate.pending_exit or time.monotonic() < loading.until:
                        await asyncio.sleep(.08)
                        continue

                    # 仅在游戏模式附上前一时刻的画面。
                    hist = cu_state.current_history(rec)
                    hist_lines = [f"- #{h.get('step')} {h.get('action')}({h.get('brief','')})->{h.get('result','')}" for h in hist[-6:]]
                    held_str = ",".join(sorted(held_keys)) if held_keys else "无"
                    steer_str = ("；".join(steer_notes[-2:])) if steer_notes else ""
                    if control_mode == "game":
                        sys_p = pad.prompt(rec["goal"], game_controls) + "只输出一个动作JSON，坐标0~1000。"
                        u_txt = f"阶段建议 {rec.get('direction','')}。状态 {pad.status()}。{steer_str}。最近动作：" + "\n".join(hist_lines[-4:])
                        imgs = frame_ring[-3::2] if len(frame_ring) >= 3 else [latest_frame["b64"]]
                    else:
                        sys_p = (
                            "你是 macOS 桌面全双工操作快脑。严格只输出一个 JSON 对象：\n"
                            "{\"action\":\"click|double_click|right_click|type|hotkey|scroll|drag|key_down|key_up|open_app|open_url|zoom|wait|need_human|done\","
                            "\"x\":500,\"y\":500,\"x2\":0,\"y2\":0,\"text\":\"\",\"keys\":\"\",\"press_enter\":false,\"reason\":\"20字内\"}\n"
                            "规则：坐标 0~1000；macOS 快捷键用 cmd+l/cmd+t/cmd+w/cmd+a/cmd+c/cmd+v/cmd+m/cmd+s；输入框点一次即聚焦勿连点；关闭标签页只关1个。"
                        )
                        u_txt = f"{cu_state.format_system1_context(rec)}\n已按住键：{held_str}\n{steer_str}"
                        imgs = [latest_frame["b64"]]

                    if control_mode == "office":
                        sys_p += cu_zoom.PROMPT
                        if zoom_view and zoom_view[:2] == (request_epoch, request_generation):
                            _, _, crop, hint = zoom_view
                            u_txt += "\n第一张为全屏。" + hint
                            if crop:
                                imgs.append(crop["data"])
                    zoom_view = None
                    content: list[dict[str, Any]] = [{"type": "text", "text": u_txt}]
                    for pos, im in enumerate(imgs):
                        cu_inputs.record(rec, "fast.deepseek", im, position=pos, count=len(imgs), mode=control_mode)
                        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{im}", "detail": "low" if control_mode == "game" else "auto"}})

                    t0 = time.monotonic()
                    try:
                        async with ds_http.post(
                            url,
                            headers={"Authorization": f"Bearer {or_key}", "Content-Type": "application/json"},
                            json={
                                "model": model_id,
                                "messages": [{"role": "system", "content": sys_p}, {"role": "user", "content": content}],
                                "max_tokens": 120 if control_mode == "game" else 220,
                                "temperature": 0.1,
                                "reasoning": {"enabled": False},
                                "provider": {"order": ["BaseTen", "Together"], "allow_fallbacks": True, "sort": "latency"},
                            },
                            timeout=aiohttp.ClientTimeout(total=15),
                        ) as r:
                            if r.status != 200:
                                err_txt = (await r.text())[:160]
                                final_status = "failed"
                                final_summary = f"DeepSeek V4.1 Flash 接口报错 ({r.status})：{err_txt}"
                                break
                            data = await r.json()
                    except Exception as exc:
                        final_status = "failed"
                        final_summary = f"DeepSeek V4.1 Flash 请求异常：{exc}"
                        break

                    plan_ms = int((time.monotonic() - t0) * 1000)
                    if request_epoch != gate.epoch or gate.pending_exit or request_generation != loading.generation:
                        continue
                    raw_txt = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
                    parsed = cu_supervisor._extract_json(raw_txt)
                    if not parsed:
                        await asyncio.sleep(0.2)
                        continue

                    act = str(parsed.get("action") or "").strip().lower()
                    zoom_request = cu_zoom.request(parsed)
                    if zoom_request is not None:
                        if control_mode == "office":
                            crop, hint = await zoom.look(zoom_request, rec, step_count, on_event)
                            zoom_view = (request_epoch, request_generation, crop, hint)
                            frame_ready.set()
                        continue
                    if act == "done":
                        final_status = "done"
                        final_summary = str(parsed.get("summary") or parsed.get("reason") or "DeepSeek V4.1 Flash 任务已完成。")
                        break
                    if act in ("need_human", "fail"):
                        await pad.release()
                        human_paused = self._waiting_for_human = True
                        msg_t = str(parsed.get("summary") or parsed.get("reason") or "需要你人工接管，处理完点「继续」即可。")
                        await hud.show_ask(msg_t)
                        await on_event({"phase": "need_human", "task_id": sid, "step": step_count, "message": msg_t})
                        continue
                    if act == "wait":
                        if control_mode == "game":
                            rec["game_waits"] = rec.get("game_waits", 0) + 1
                            frame_ready.clear()
                        else:
                            await pad.release()
                            await asyncio.sleep(0.35)
                        continue

                    # 归一化动作与裁剪坐标映射
                    norm: dict[str, Any] = {
                        "action": act,
                        "thought": str(parsed.get("reason") or parsed.get("thought") or ""),
                        "target": str(parsed.get("target") or parsed.get("app") or parsed.get("url") or ""),
                    }
                    for k in ("x", "y", "x2", "y2", "text", "keys", "delta_x", "delta_y", "duration_ms", "press_enter"):
                        if parsed.get(k) is not None and parsed.get(k) != "":
                            norm[k] = parsed[k]
                    if isinstance(norm.get("keys"), list):
                        norm["keys"] = "+".join(str(k).strip().lower() for k in norm["keys"] if str(k).strip())
                    if control_mode == "game":
                        _map_crop(norm, request_crop)
                    clean_k = str(norm.get("keys") or "").strip().lower()
                    step_count += 1
                    if max_steps > 0 and step_count > max_steps:
                        final_status = "failed"
                        final_summary = f"已执行满 {max_steps} 步仍未确认完成。"
                        break

                    brief = norm["target"] or str(norm.get("keys") or norm.get("text") or f"{norm.get('x')},{norm.get('y')}")
                    await hud.update(f"⚡ DeepSeek快脑 [第 {step_count} 步 · {plan_ms}ms] · {act} {brief[:20]}")
                    t_ex = time.monotonic()
                    if request_epoch != gate.epoch or gate.pending_exit or request_generation != loading.generation:
                        continue
                    game_key = control_mode == "game" and act in KEY_ACTIONS
                    if game_key:
                        res, loc_tag, exec_args = await pad.apply(norm), "GamePad", norm
                    else:
                        if held_keys and act in ("click","type","open_app","open_url"):
                            await pad.release()
                        res, loc_tag, exec_args = await self._execute_local_action(norm, latest_frame["b64"], hud, request_crop)
                    ex_ms = int((time.monotonic() - t_ex) * 1000)
                    if res.get("ok") and not game_key:
                        if act == "key_down" and clean_k:
                            held_keys.add(clean_k)
                        elif act == "key_up":
                            held_keys.clear() if (not clean_k or clean_k == "all") else held_keys.discard(clean_k)

                    cu_state.append_step(rec, {
                        "step": step_count, "action": act, "brief": brief[:60], "thought": norm["thought"],
                        "mode":control_mode, "control":res if game_key else None, "plan_ms":plan_ms,
                        "locate": loc_tag or "DeepSeek", "result": "已过滤" if res.get("skipped") else "已执行，效果待核实" if res.get("ok") else f"失败:{res.get('error','')}", "ms": ex_ms,
                    })
                    await on_event({
                        "phase": "step", "task_id": sid, "step": step_count, "max_steps": max_steps,
                        "action": act, "brief": brief[:60], "thought": norm["thought"], "locate": loc_tag or "DeepSeek",
                        "control": res if game_key else None, "model": "deepseek-v4.1-flash(快脑)", "plan_ms": plan_ms,
                        "x": exec_args.get("x"), "y": exec_args.get("y"),
                        "screenshot": f"data:{latest_frame['mime']};base64,{latest_frame['b64']}" if latest_frame["b64"] else "",
                    })
                    is_gg_now = gate.interested
                    s2_int = 10 if control_mode == "game" else (3 if is_gg_now else 6)
                    if step_count == 1 or (step_count - last_supervised_step >= s2_int):
                        _spawn_s2(f"阶段同步（第 {step_count} 步）")
                    if control_mode != "game":
                        await asyncio.sleep(0.12)
        finally:
            cap_task.cancel()
            if supervisor_task:
                supervisor_task.cancel()
            try:
                await pad.close()
            except Exception:
                pass
            if held_keys:
                try:
                    await computer_use.execute_action({"action": "key_up", "keys": "all"})
                except Exception:
                    pass
                held_keys.clear()
            cap_task.cancel()
            resume_task.cancel()
            if supervisor_task and not supervisor_task.done():
                supervisor_task.cancel()
            await asyncio.gather(cap_task, resume_task, *([supervisor_task] if supervisor_task else []), return_exceptions=True)

        return final_status, final_summary or "DeepSeek 全双工会话已结束。", step_count
