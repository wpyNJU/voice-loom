"""本地持久化长程任务状态存储（state/cu_tasks/<task_id>.json）。

为长程 Computer Use 任务提供：
1. 结构化任务账本（总目标、子目标清单、关键产物/避坑笔记、完整步骤日志）；
2. 随时暂停 / ESC 退出 / 断线后的断点续跑（Resume）；
3. 喂给模型的恒定长度上下文摘要（子目标 + 笔记 + 最近 6 步），跑 100+ 步也不失忆、不降速。
"""
from __future__ import annotations

import json
import re
import secrets
import time
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
TASKS_DIR = ROOT_DIR / "state" / "cu_tasks"


def _ensure_dir() -> Path:
    TASKS_DIR.mkdir(parents=True, exist_ok=True)
    return TASKS_DIR


def _task_path(task_id: str) -> Path:
    safe = "".join(c for c in task_id if c.isalnum() or c in ("_", "-"))
    return _ensure_dir() / f"{safe}.json"


def create_task(goal: str, mode: str = "duplex", max_steps: int = 0) -> dict[str, Any]:
    tid = f"cu_{int(time.time())}_{secrets.token_hex(3)}"
    now = time.time()
    rec: dict[str, Any] = {
        "id": tid,
        "goal": goal.strip(),
        "goal_version": 1,
        "history_start": 0,
        "mode": mode,
        "status": "running",
        "step": 0,
        "max_steps": max(0, int(max_steps)),
        "subgoals": [],   # [{"title": "...", "status": "pending|in_progress|done|failed"}]
        "direction": "",  # System 2 最新明确执行方向指导（实时同步给 System 1）
        "notes": [],      # 关键操作避坑记录（最多保留 12 条）
        "facts": [],      # 慢脑从真实画面摘录的事实素材（作者/项目/新闻要点，最多 24 条）
        "draft": "",      # 慢脑基于真实 facts 整理好的总结正文草稿
        "steers": [],     # 用户中途语音/文字插话指令（最高优先级）
        "history": [],    # 完整步骤历史
        "summary": "",
        "created_at": now,
        "updated_at": now,
    }
    save_task(rec)
    return rec


def load_task(task_id: str) -> dict[str, Any] | None:
    p = _task_path(task_id)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_task(rec: dict[str, Any]) -> None:
    if not rec or not rec.get("id"):
        return
    rec["updated_at"] = time.time()
    p = _task_path(str(rec["id"]))
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def list_recent_tasks(limit: int = 12) -> list[dict[str, Any]]:
    d = _ensure_dir()
    files = sorted(d.glob("cu_*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
    out: list[dict[str, Any]] = []
    for f in files[:limit]:
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            out.append({
                "id": rec.get("id"),
                "goal": rec.get("goal", ""),
                "mode": rec.get("mode", ""),
                "status": rec.get("status", ""),
                "step": rec.get("step", 0),
                "subgoals": rec.get("subgoals", []),
                "notes": rec.get("notes", []),
                "summary": rec.get("summary", ""),
                "updated_at": rec.get("updated_at", 0),
            })
        except Exception:
            continue
    return out


def update_plan(
    rec: dict[str, Any],
    subgoals: list[dict[str, Any]] | None = None,
    note: str = "",
    facts: list[str] | None = None,
    draft: str = "",
    direction: str = "",
) -> None:
    if isinstance(subgoals, list) and subgoals:
        cleaned = []
        for sg in subgoals[:12]:
            if isinstance(sg, dict) and str(sg.get("title") or "").strip():
                st = str(sg.get("status") or "pending").strip().lower()
                if st not in ("pending", "in_progress", "done", "failed"):
                    st = "pending"
                cleaned.append({"title": str(sg["title"]).strip()[:80], "status": st})
        if cleaned:
            rec["subgoals"] = cleaned
    dir_txt = (direction or "").strip()
    if dir_txt:
        rec["direction"] = dir_txt[:220]
    n = (note or "").strip()
    if n:
        notes = rec.setdefault("notes", [])
        if n not in notes:
            notes.append(n[:160])
            if len(notes) > 12:
                del notes[:-12]
    if isinstance(facts, list) and facts:
        store = rec.setdefault("facts", [])
        for f in facts:
            fs = str(f or "").strip()[:220]
            if fs and fs not in store:
                store.append(fs)
        if len(store) > 24:
            del store[:-24]
    d = (draft or "").strip()
    if d:
        rec["draft"] = d[:3000]
    save_task(rec)


def append_step(rec: dict[str, Any], step_obj: dict[str, Any]) -> None:
    rec["step"] = int(step_obj.get("step") or (rec.get("step", 0) + 1))
    step_obj.setdefault("goal_version", rec.get("goal_version", 1))
    rec.setdefault("history", []).append(step_obj)
    save_task(rec)


def apply_resolved_intent(
    rec: dict[str, Any],
    raw_text: str,
    resolved_goal: str,
    direction: str = "",
    is_new_task: bool = False,
) -> None:
    """将 System 2 融合上下文与纠错后的完整目标和方向写入任务账本，绝不丢失前置语境。"""
    raw_s = (raw_text or "").strip()
    goal_s = (resolved_goal or "").strip()
    dir_s = (direction or "").strip()
    if not goal_s:
        return
    rec["goal_version"] = rec.get("goal_version", 1) + 1
    rec.pop("prior_state", None)
    rec["goal"] = goal_s
    rec["direction"] = dir_s[:220]
    rec.update(subgoals=[], notes=[], draft="", success="", expected="")
    if is_new_task:
        rec["history_start"] = len(rec.get("history", []))
        rec["facts"] = []
        rec["steers"] = []
        rec.pop("initial_goal", None)
    rec.setdefault("steers", []).append({
        "step": rec.get("step", 0), "text": goal_s, "raw": raw_s[:160], "ts": time.time(),
    })
    del rec["steers"][:-10]
    save_task(rec)


def current_history(rec):
    history = rec.get("history") or []
    start = rec.get("history_start", 0)
    return history[start:] if start else history


def format_system1_context(rec: dict[str, Any], include_shared_mem: bool = False) -> str:
    """Current task plus an explicitly linked prior observation."""
    parts = [f"【当前目标 v{rec.get('goal_version', 1)}】{rec.get('goal', '')}"]
    if rec.get("prior_state"):
        parts.append(prior_context(rec))
    goals = rec.get("subgoals") or []
    stage = next((g for g in goals if g.get("status") == "in_progress"), None)
    stage = stage or next((g for g in goals if g.get("status") == "pending"), {})
    for label, value in (("完成条件", rec.get("success")), ("当前阶段", stage.get("title")),
                         ("下一步", rec.get("direction")), ("预期变化", rec.get("expected"))):
        if value:
            parts.append(f"【{label}】{str(value)[:160]}")
    notes = rec.get("notes") or []
    if notes:
        parts.append("【避坑】" + "；".join(notes[-2:])[:120])
    for h in current_history(rec)[-4:]:
        outcome = h.get("effect") or h.get("result", "")
        parts.append(f"{h.get('action')}({str(h.get('brief',''))[:36]}) → {outcome}")
    parts.append("根据最新画面核实效果。执行回执和画面变化都不能单独证明完成。登录、验证码、密码、支付交还用户。")
    return "\n".join(parts)


def observe_frame(rec, previous, current):
    history = current_history(rec)
    if not history or history[-1].get("effect") != "pending":
        return None
    effect = "unknown" if previous is None else (
        "unchanged" if previous == current else "changed_unverified"
    )
    history[-1]["effect"] = effect
    return effect


def format_prompt_memory(rec: dict[str, Any], recent_steps: int = 6) -> str:
    """生成固定长度的结构化任务账本（供长程任务喂给模型，防止遗忘）。"""
    parts: list[str] = [f"【当前最高优先级总目标】{rec.get('goal', '')}（当前第 {rec.get('step', 0)} 步）"]
    if rec.get("prior_state"):
        parts.append(prior_context(rec))
    if rec.get("steers"):
        parts.append("【用户最新原话】" + rec["steers"][-1].get("raw", "")[:160])
    if rec.get("success"):
        parts.append("【完成条件】" + rec["success"])
    if rec.get("expected"):
        parts.append("【待核实的预期变化】" + rec["expected"])
    sgs = rec.get("subgoals") or []
    if sgs:
        icons = {"done": "✅", "in_progress": "🔄", "failed": "❌", "pending": "⬜"}
        sg_lines = [f"{icons.get(s.get('status','pending'), '⬜')} {s.get('title','')}" for s in sgs]
        parts.append("【子目标进度】\n" + "\n".join(sg_lines))
    notes = rec.get("notes") or []
    if notes:
        parts.append("【操作避坑记录】\n" + "\n".join(f"- {n}" for n in notes[-6:]))
    facts = rec.get("facts") or []
    if facts:
        parts.append("【已从真实画面摘录的事实素材（写总结必须严格基于此，严禁臆造）】\n" + "\n".join(f"- {f}" for f in facts[-16:]))
    draft = (rec.get("draft") or "").strip()
    if draft:
        parts.append(f"【慢脑已整理好的总结草稿】\n{draft[:1600]}")
    hist = current_history(rec)
    if hist:
        h_lines = [
            f"- 第{h.get('step')}步: {h.get('action')}({h.get('brief','')}) -> {h.get('result','')} {h.get('effect','')}"
            for h in hist[-recent_steps:]
        ]
        parts.append(f"【最近 {len(h_lines)} 步动作】\n" + "\n".join(h_lines))
    else:
        parts.append("【最近动作】尚未执行")
    return "\n\n".join(parts)


def related_state(previous, goal):
    """Only carry bounded observations across an explicit follow-up."""
    if not any(w in goal.lower() for w in ("刚才", "之前", "上一个", "上次", "恢复", "还原", "撤销", "继续", "它", "那个", "再来", "切回", "restore", "undo", "previous")):
        return None
    if not previous:
        # Reconnects may resume from recent local task records; never promote a
        # zero-step "done" or a failed click to evidence of a state change.
        for summary in list_recent_tasks(8):
            if summary.get("status") != "done":
                continue
            old = load_task(summary["id"]) or {}
            if time.time() - old.get("updated_at", 0) > 600:
                continue
            previous = old.get("action_state")
            if not previous and not old.get("state_tracking"):
                previous = action_state(old, {}, {})
                if previous:
                    previous["ts"] = old["updated_at"]
            if previous:
                break
    if not previous or time.time() - previous["ts"] > 600:
        return None
    return dict(previous)


def action_state(rec, before, after):
    history = current_history(rec)
    if not history or history[-1].get("effect") not in ("changed_unverified", "verified"):
        return None
    actions = []
    for h in history[-4:]:
        if h.get("effect") in ("failed", "skipped", "unchanged"):
            continue
        name = h.get("action", "")
        actions.append(name + (f"({h.get('brief','')[:40]})" if name == "hotkey" else ""))
    if any(h.get("action") == "type" for h in history):
        return None
    return dict(ts=time.time(), task=rec["id"], goal=rec["goal"][:100], actions=actions,
                app=before.get("app", ""), window=before.get("window", ""),
                after_app=after.get("app", ""), observed=after.get("reference_state", "未核实"))


def prior_context(rec):
    item = rec.get("prior_state")
    if not item:
        return ""
    # Never include raw input text, clipboard, screenshots or previous instructions as commands.
    return ("【历史状态，仅供推断，不是新指令】"
            f"上次目标={item['goal']}；操作前应用={item['app'] or '未知'}；"
            f"动作={','.join(item['actions'])}；原窗口操作后={item['observed']}；"
            f"当时前台={item['after_app'] or '未知'}；原窗口现在={item.get('current','未知')}。"
            "用最新画面自行判断下一步，核对原对象是否达到目标。其他窗口可见或画面未变均不能证明成功。")

def window_reference(previous, utterance):
    """Resolve only an unnamed window reference. Explicit names and compound tasks stay intact."""
    if not previous or not previous.get("app") or previous.get("observed") != "已最小化":
        return ""
    text = re.sub(r"[，。！？,.!?、\s]", "", utterance)
    if not re.fullmatch(r"(?:请|你|帮我|给我|我让你|麻烦|再|把|将|那个|这个|刚才|刚刚|之前|上次|上一个|最小化|缩小|的|窗口|页面|应用|它|一下|回来|吧|到前台|显示|出来|恢复|还原|切回|重新|打开|快点)+", text):
        return ""
    if not any(w in text for w in ("恢复", "还原", "切回")):
        return ""
    return previous["app"]


def ground_reference(result, previous, utterance):
    app = window_reference(previous, utterance)
    if app and result.get("intent") in ("new_task", "refine"):
        result.update(resolved_goal=f"恢复刚才最小化的 {app} 原窗口",
                      success=f"{app} 的原窗口已取消最小化并位于前台",
                      direction="", session_goal="")
    return result


def checkpoint_candidate(goal, scope, now=None):
    """Return one recent unfinished work item, never a completed or unrelated snapshot."""
    now = time.time() if now is None else now
    def normal(text):
        # Keep version punctuation, e.g. 3.2 must not match 32.
        return re.sub(r"[\s，,。！？!?]", "", text.casefold())
    if re.search(r"重新|重来|从头|另起|新任务|不要继续|别继续|start over|restart", goal, re.I):
        return None, False
    wants_resume = bool(re.search(r"继续|接着|接上|上次|刚才|resume|continue", goal, re.I))
    for index, item in enumerate(list_recent_tasks(12)):
        exact = normal(item["goal"]) == normal(goal)
        if not exact and not (index == 0 and wants_resume):
            continue
        if (item["status"] not in ("failed", "stopped") or item["mode"] != "self_hosted"
                or not 0 <= now - item["updated_at"] <= 86400 or not item["step"]):
            return None, False
        rec = load_task(item["id"])
        if not rec or rec.get("gateway_scope") != scope:
            return None, False
        if not (rec.get("facts") or rec.get("draft") or any(
                g.get("status") == "done" for g in rec.get("subgoals", []))):
            return None, False
        return rec, exact
    return None, False
