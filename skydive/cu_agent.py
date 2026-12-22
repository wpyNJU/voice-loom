"""多步桌面任务后台执行引擎（gpt-6.1-terra 规划 + AX/OCR/坐标混合执行 + 完整状态追踪）。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import time
from typing import Any, Awaitable, Callable

import aiohttp

import computer_use
import cu_state


def _extract_json(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    s = text.strip()
    # 剥离 ```json ... ``` 包裹
    m_fence = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", s)
    if m_fence:
        s = m_fence.group(1)
    else:
        start = s.find("{")
        end = s.rfind("}")
        if start >= 0 and end > start:
            s = s[start : end + 1]
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


async def _plan_next_step(
    http: aiohttp.ClientSession,
    goal: str,
    history: list[dict[str, Any]],
    img_b64: str,
    mime: str,
    os_profile: dict[str, str],
    dacall_key: str = "",
    openai_key: str = "",
    aliyun_key: str = "",
    backend: str = "auto",
) -> tuple[dict[str, Any] | None, str]:
    """把任务目标 + 历史步骤 + 当前屏幕截图发给视觉规划模型，返回 (动作JSON, 错误说明)。"""
    hist_lines = []
    for item in history[-10:]:
        hist_lines.append(
            f"- 第{item['step']}步: {item['action']}({item.get('brief', '')}) -> {item.get('result', '')}"
        )
    hist_block = "\n".join(hist_lines) if hist_lines else "（尚未执行任何步骤）"

    sys_prompt = (
        f"你是运行在 {os_profile.get('name', 'macOS')} 上的自主桌面操作代理（Computer Use Agent）。\n"
        f"系统特性：{os_profile.get('window_controls', '')}；常用快捷键：{os_profile.get('shortcuts', '')}。\n"
        "根据用户的【总目标】、【已执行步骤历史】和【当前最新屏幕截图】，决定下一步要执行的**单个原子动作**。\n"
        "严格只输出一个 JSON 对象，不要输出任何额外文字或解释：\n"
        "{\n"
        '  "thought": "25字以内，说明当前画面状态和下一步原因",\n'
        '  "action": "click | double_click | right_click | type | hotkey | scroll | open_app | open_url | wait | done | fail",\n'
        '  "target": "click类填目标元素的清晰文字/外观描述；open_app填应用名(如Chrome/飞书/终端)；open_url填https网址",\n'
        '  "x": 0到1000整数(click类同时给出你看到的归一化横坐标作为兜底),\n'
        '  "y": 0到1000整数(click类同时给出你看到的归一化纵坐标作为兜底),\n'
        '  "text": "action=type时填要输入的文本",\n'
        '  "keys": "action=hotkey时填快捷键如 cmd+l / enter / cmd+m",\n'
        '  "delta_y": -5,\n'
        '  "summary": "仅在 action=done 或 fail 时填写，给用户的简短中文结果总结"\n'
        "}\n"
        "规则：\n"
        "1. 【充分自主执行授权】用户已授权你自主操作这台电脑：若目标所需的软件、CLI 工具或依赖未安装，主动通过终端（brew / pip / npm）或官网下载安装；需要写脚本、建文件、调配置直接推进，不要轻易放弃（仅在需要管理员密码/登录/扫码/验证码/支付时才停止提示用户）。\n"
        "2. 优先用高效动作（打开网页直接 open_url、打开软件直接 open_app、地址栏/提交用 hotkey）。\n"
        "3. 点击带文字的按钮时务必把按钮上的准确文字写进 target，并同时提供你估计的 x/y 坐标。\n"
        "4. 如果从当前截图确认总目标已经达成，立刻输出 action=done 并写好 summary；不要多余操作。\n"
        "5. 如果上一动作执行后画面无变化，绝不要重复执行同一动作，请改用快捷键、open_url 或换其他位置；连续受阻请输出 fail。\n"
        "6. 不要发送 escape 快捷键（ESC 键保留给用户随时退出控制）。"
    )
    user_text = f"【总目标】{goal}\n\n【已执行步骤】\n{hist_block}\n\n请根据当前屏幕截图输出下一步 JSON："

    # 构造按优先级排序的候选后端（主选失败自动平滑回退，并记录真实报错）
    candidates: list[tuple[str, str, str, dict[str, Any]]] = []
    dc_base = (os.getenv("DACALL_BASE_URL") or "https://api.dacall.ai/v1").strip().rstrip("/")
    dc_model = (os.getenv("DACALL_VISION_MODEL") or "gpt-6.1-terra").strip()
    ds_base = os.getenv("DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/")
    ds_model = os.getenv("VISION_BRIDGE_MODEL") or os.getenv("DASHSCOPE_MODEL", "qwen4-35b-a3b")
    ds_cua_model = (os.getenv("DASHSCOPE_CUA_MODEL") or "gui-plus").strip()

    msgs_auto = [
        {"role": "system", "content": sys_prompt},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{img_b64}", "detail": "auto"}},
            ],
        },
    ]

    def _add_gpt54():
        if openai_key:
            candidates.append((
                "openai/gpt-5.4-mini(priority)",
                "https://api.openai.com/v1/chat/completions",
                openai_key,
                {
                    "model": "gpt-5.4-mini",
                    "reasoning_effort": "none",
                    "service_tier": "priority",
                    "response_format": {"type": "json_object"},
                    "messages": msgs_auto,
                    "max_completion_tokens": 400,
                },
            ))

    def _add_openai_terra(priority: bool = True):
        if openai_key:
            p: dict[str, Any] = {
                "model": "gpt-6.1-terra",
                "reasoning_effort": "none",
                "response_format": {"type": "json_object"},
                "messages": msgs_auto,
                "max_completion_tokens": 400,
            }
            if priority:
                p["service_tier"] = "priority"
            candidates.append((
                "openai/gpt-6.1-terra" + ("(priority)" if priority else ""),
                "https://api.openai.com/v1/chat/completions",
                openai_key,
                p,
            ))

    def _add_dacall():
        if dacall_key:
            candidates.append((
                f"dacall/{dc_model}",
                f"{dc_base}/chat/completions",
                dacall_key,
                {
                    "model": dc_model,
                    "reasoning_effort": "none",
                    "response_format": {"type": "json_object"},
                    "messages": msgs_auto,
                    "max_completion_tokens": 400,
                },
            ))

    def _add_qwen_cua():
        if aliyun_key:
            candidates.append((
                f"dashscope/{ds_cua_model}",
                f"{ds_base}/chat/completions",
                aliyun_key,
                {
                    "model": ds_cua_model,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": user_text},
                                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{img_b64}"}},
                            ],
                        },
                    ],
                    "max_tokens": 400,
                    "temperature": 0.1,
                },
            ))

    def _add_qwen4_max():
        if aliyun_key:
            candidates.append((
                "dashscope/qwen4-max",
                f"{ds_base}/chat/completions",
                aliyun_key,
                {
                    "model": "qwen4-max",
                    "enable_thinking": False,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": user_text},
                                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{img_b64}"}},
                            ],
                        },
                    ],
                    "max_tokens": 400,
                },
            ))

    def _add_aliyun():
        if aliyun_key:
            candidates.append((
                f"dashscope/{ds_model}",
                f"{ds_base}/chat/completions",
                aliyun_key,
                {
                    "model": ds_model,
                    "enable_thinking": False,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": user_text},
                                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{img_b64}"}},
                            ],
                        },
                    ],
                    "max_tokens": 400,
                },
            ))

    if backend == "qwen_cua":
        _add_qwen_cua(); _add_qwen4_max(); _add_openai_terra(True); _add_dacall(); _add_aliyun()
    elif backend == "qwen4_max":
        _add_qwen4_max(); _add_qwen_cua(); _add_openai_terra(True); _add_dacall()
    elif backend == "gpt54_mini":
        _add_gpt54(); _add_openai_terra(True); _add_dacall(); _add_aliyun()
    elif backend in ("openai_priority", "openai"):
        _add_openai_terra(backend == "openai_priority"); _add_dacall(); _add_aliyun()
    elif backend == "dacall":
        _add_dacall(); _add_openai_terra(True); _add_aliyun()
    elif backend == "aliyun":
        _add_aliyun(); _add_openai_terra(True); _add_dacall()
    else:
        _add_dacall(); _add_openai_terra(True); _add_aliyun()

    errors: list[str] = []
    for label, url, api_key, payload in candidates:
        try:
            async with http.post(
                url,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=payload,
                timeout=aiohttp.ClientTimeout(total=25),
            ) as res:
                raw_text = await res.text()
                if res.status != 200:
                    errors.append(f"{label} HTTP {res.status}: {raw_text[:120]}")
                    continue
                data = json.loads(raw_text)
                txt = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
                parsed = _extract_json(txt)
                if parsed:
                    parsed["_model"] = label
                    return parsed, ""
                errors.append(f"{label} 非法JSON: {txt[:100]}")
        except Exception as exc:
            errors.append(f"{label} 异常: {type(exc).__name__}: {str(exc)[:100]}")

    return None, " | ".join(errors) if errors else "未配置任何视觉模型 API Key"


class ComputerTaskRunner:
    """管理单个实时会话内的后台多步桌面操控任务（带状态记录与随时打断）。"""

    def __init__(self, app: dict[str, Any], os_profile: dict[str, str]):
        self.app = app
        self.os_profile = os_profile
        self.current: dict[str, Any] | None = None
        self.history_archive: list[dict[str, Any]] = []
        self._task: asyncio.Task | None = None
        self._stop_flag = False

    def status_snapshot(self) -> dict[str, Any]:
        if not self.current:
            return {"active": False, "recent": self.history_archive[-3:]}
        return {
            "active": self.current["status"] == "running",
            "task": {
                "id": self.current["id"],
                "goal": self.current["goal"],
                "status": self.current["status"],
                "step": self.current["step"],
                "max_steps": self.current["max_steps"],
                "summary": self.current.get("summary", ""),
                "history": self.current["history"][-6:],
            },
        }

    def stop(self, reason: str = "用户主动停止") -> dict[str, Any]:
        self._stop_flag = True
        if self._task and not self._task.done():
            self._task.cancel()
        if self.current and self.current["status"] == "running":
            self.current["status"] = "stopped"
            self.current["summary"] = reason
            self.current["updated_at"] = time.time()
            return {"stopped": True, "task_id": self.current["id"], "step": self.current["step"], "reason": reason}
        return {"stopped": False, "note": "当前没有正在运行的多步桌面任务。"}

    def start(
        self,
        goal: str,
        capture_fn: Callable[[], Awaitable[tuple[str, str]]],
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        on_done: Callable[[dict[str, Any]], Awaitable[None]],
        dacall_key: str = "",
        openai_key: str = "",
        aliyun_key: str = "",
        max_steps: int = 0,
        backend: str = "auto",
        include_screenshots: bool = False,
        resume_task_id: str = "",
    ) -> dict[str, Any]:
        if self._task and not self._task.done():
            self.stop("被新任务替换")

        self._stop_flag = False
        loaded = cu_state.load_task(resume_task_id) if resume_task_id else None
        if loaded:
            loaded["status"] = "running"
            if goal:
                loaded["goal"] = goal
            loaded["max_steps"] = max(0, int(max_steps))
            cu_state.save_task(loaded)
            record = loaded
        else:
            record = cu_state.create_task(goal=goal, mode=f"rest/{backend}", max_steps=max_steps)
        tid = record["id"]
        self.current = record
        self._task = asyncio.create_task(
            self._loop(
                record, capture_fn, on_event, on_done,
                dacall_key, openai_key, aliyun_key, backend, include_screenshots,
            )
        )
        return {
            "started": True,
            "task_id": tid,
            "goal": goal,
            "max_steps": record["max_steps"],
            "note": "已在后台启动多步桌面任务执行，过程中你可以继续正常对话；任务完成或需要协助时会自动播报。",
        }

    async def _loop(
        self,
        record: dict[str, Any],
        capture_fn: Callable[[], Awaitable[tuple[str, str]]],
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        on_done: Callable[[dict[str, Any]], Awaitable[None]],
        dacall_key: str,
        openai_key: str,
        aliyun_key: str,
        backend: str = "auto",
        include_screenshots: bool = False,
    ) -> None:
        http = self.app["http"]
        hud = computer_use.ControlHud()
        last_img_hash = ""
        unchanged_streak = 0
        try:
            await hud.start(
                f"AI 正在操控电脑 [准备中] · 按 ESC 立即退出控制",
                on_stop=lambda reason: self.stop(reason),
            )
            await on_event({"phase": "started", "task_id": record["id"], "goal": record["goal"], "step": 0, "max_steps": record["max_steps"]})

            step_idx = int(record.get("step") or 0)
            while True:
                step_idx += 1
                if record["max_steps"] > 0 and step_idx > record["max_steps"]:
                    record["status"] = "failed"
                    record["summary"] = f"已执行满 {record['max_steps']} 步仍未确认完成，已自动停止。"
                    break
                if self._stop_flag or not self.app.get("computer_use_enabled"):
                    record["status"] = "stopped"
                    record["summary"] = record.get("summary") or "任务已停止（用户取消或关闭了操控电脑开关）。"
                    break

                record["step"] = step_idx
                record["updated_at"] = time.time()
                t_step = time.monotonic()
                step_tag = f"第 {step_idx}/{record['max_steps']} 步" if record["max_steps"] > 0 else f"第 {step_idx} 步"
                await hud.update(f"AI 正在操控电脑 [{step_tag}] · 正在看屏规划…")

                img_b64, mime = await capture_fn()
                if not img_b64:
                    record["status"] = "failed"
                    record["summary"] = "无法获取屏幕画面，任务中止。"
                    break

                img_hash = hashlib.sha1(img_b64.encode("ascii", "ignore")).hexdigest()[:12]
                if img_hash == last_img_hash:
                    unchanged_streak += 1
                    if unchanged_streak >= 2 and record["history"]:
                        record["history"][-1]["result"] += "（警告：画面未变化，请换方法或直接 done/fail）"
                else:
                    unchanged_streak = 0
                last_img_hash = img_hash

                t_plan = time.monotonic()
                plan, plan_err = await _plan_next_step(
                    http,
                    record["goal"],
                    record["history"],
                    img_b64,
                    mime,
                    self.os_profile,
                    dacall_key=dacall_key,
                    openai_key=openai_key,
                    aliyun_key=aliyun_key,
                    backend=backend,
                )
                plan_ms = int((time.monotonic() - t_plan) * 1000)
                if not plan:
                    record["status"] = "failed"
                    record["summary"] = f"视觉规划失败：{plan_err}"
                    break

                act = str(plan.get("action") or "").strip().lower()
                thought = str(plan.get("thought") or "").strip()
                target = str(plan.get("target") or "").strip()

                if act == "done":
                    record["status"] = "done"
                    record["summary"] = str(plan.get("summary") or thought or "多步任务已完成。")
                    break
                if act == "fail":
                    record["status"] = "failed"
                    record["summary"] = str(plan.get("summary") or thought or "任务无法继续。")
                    break

                if act == "wait":
                    await on_event({"phase": "step", "task_id": record["id"], "step": step_idx, "max_steps": record["max_steps"], "action": "wait", "thought": thought or "等待界面加载"})
                    record["history"].append({"step": step_idx, "action": "wait", "brief": thought, "result": "等待 1 秒"})
                    await asyncio.sleep(1.0)
                    continue

                # 构造执行参数；点击类优先用本地 AX / Vision OCR 精修坐标，未命中则直接复用 Terra 自己给出的 (x, y)
                exec_args: dict[str, Any] = {"action": act}
                locate_tag = ""
                if target:
                    exec_args["target"] = target
                if plan.get("x") is not None:
                    exec_args["x"] = plan["x"]
                if plan.get("y") is not None:
                    exec_args["y"] = plan["y"]
                if plan.get("text") is not None:
                    exec_args["text"] = plan["text"]
                if plan.get("keys") is not None:
                    exec_args["keys"] = plan["keys"]
                if plan.get("delta_y") is not None:
                    exec_args["delta_y"] = plan["delta_y"]

                if act in ("click", "double_click", "right_click", "move") and target:
                    ax_loc = await computer_use.find_ax_target(target)
                    if ax_loc and ax_loc.get("found"):
                        exec_args["x"] = ax_loc["x"]
                        exec_args["y"] = ax_loc["y"]
                        locate_tag = f"AX({ax_loc.get('ms', 0)}ms)"
                    else:
                        ocr_loc = await computer_use.find_ocr_target(img_b64, target)
                        if ocr_loc and ocr_loc.get("found"):
                            exec_args["x"] = ocr_loc["x"]
                            exec_args["y"] = ocr_loc["y"]
                            locate_tag = f"OCR({ocr_loc.get('ms', 0)}ms)"
                        else:
                            locate_tag = "Terra"

                brief = target or str(plan.get("keys") or plan.get("text") or f"{exec_args.get('x')},{exec_args.get('y')}")
                await hud.update(f"AI 正在操控电脑 [{step_tag}] · {act} {brief[:24]}")
                step_ev: dict[str, Any] = {
                    "phase": "step",
                    "task_id": record["id"],
                    "step": step_idx,
                    "max_steps": record["max_steps"],
                    "action": act,
                    "brief": brief[:60],
                    "thought": thought,
                    "locate": locate_tag,
                    "model": plan.get("_model", ""),
                    "plan_ms": plan_ms,
                    "x": exec_args.get("x"),
                    "y": exec_args.get("y"),
                }
                if include_screenshots:
                    step_ev["screenshot"] = f"data:{mime};base64,{img_b64}"
                await on_event(step_ev)

                if act in ("click", "double_click", "right_click", "move") and exec_args.get("x") is not None and exec_args.get("y") is not None:
                    await hud.show_click(float(exec_args["x"]), float(exec_args["y"]), act)

                res = await computer_use.execute_action(exec_args)
                ok = bool(res.get("ok"))
                step_ms = int((time.monotonic() - t_step) * 1000)
                res_str = f"成功({locate_tag})" if ok and locate_tag else ("成功" if ok else f"失败:{res.get('error', '')}")
                cu_state.append_step(record, {
                    "step": step_idx,
                    "action": act,
                    "brief": brief[:60],
                    "thought": thought,
                    "locate": locate_tag,
                    "result": res_str,
                    "ms": step_ms,
                })

                # 给界面一点渲染时间再截下一帧
                await asyncio.sleep(0.5 if act in ("open_app", "open_url") else 0.35)

        except asyncio.CancelledError:
            record["status"] = "stopped"
            record["summary"] = record.get("summary") or "任务已中止。"
        except Exception as exc:
            record["status"] = "failed"
            record["summary"] = f"执行异常：{exc}"
        finally:
            await hud.close()
            cu_state.save_task(record)
            self.history_archive.append({
                "id": record["id"],
                "goal": record["goal"],
                "status": record["status"],
                "steps": record["step"],
                "summary": record["summary"],
            })
            if len(self.history_archive) > 20:
                self.history_archive = self.history_archive[-20:]
            try:
                await on_event({
                    "phase": record["status"],
                    "task_id": record["id"],
                    "goal": record["goal"],
                    "step": record["step"],
                    "max_steps": record["max_steps"],
                    "summary": record["summary"],
                })
                await on_done(record)
            except Exception:
                pass
