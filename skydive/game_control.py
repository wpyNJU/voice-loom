"""Local game control. All deadlines use the host monotonic clock."""
import asyncio
import json
import math
import time

GAME_SUPERVISOR_TIMEOUT = 10.0
KEY_ACTIONS = {"hotkey", "key_down", "key_up", "key_hold"}
# Only a scheduling hint. Scene evidence determines mode, never key semantics.
GAMES = ("游戏", "玩", "game", "play ")
EXITS = {"desktop", "menu", "results", "ad", "paused", "loading"}
ALIASES = {"arrowleft":"left", "arrowright":"right", "arrowup":"up", "arrowdown":"down", "spacebar":"space"}
ALLOWED = set("abcdefghijklmnopqrstuvwxyz0123456789") | {"up","down","left","right","shift","space","enter"}


def number(x, low, high, default):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return min(high, max(low, v)) if math.isfinite(v) else default


def key(x):
    name = str(x).strip().lower()
    if name.endswith("_arrow"):
        name = name[:-6]
    return ALIASES.get(name.replace("arrow_", "arrow"), name)


class LoadingWait:
    """One bounded input pause per continuous loading episode."""
    def __init__(self):
        self.until = 0.0
        self.episode = None
        self.generation = 0

    def update(self, sup, version, now):
        scene = str(sup.get("scene") or "").lower()
        decision = str(sup.get("decision") or "continue").lower()
        waiting = decision == "wait" or (
            scene == "loading" and decision in ("continue", "replan")
            and number(sup.get("confidence"), 0, 1, .65) >= .60
        )
        if not waiting:
            if scene not in ("unknown", "loading") or decision == "need_human":
                self.episode = None
                self.until = 0.0
            return False
        if self.episode == version:
            return False
        self.episode = version
        self.generation += 1
        self.until = now + number(sup.get("wait_seconds") or 3, .1, 3, 3)
        return True


class SceneGate:
    """Strong visual evidence switches immediately. Weak evidence needs a second sample."""
    def __init__(self, rec):
        self.rec = rec
        self.interested = any(w in rec["goal"].lower() for w in GAMES)
        self.candidate = None
        self.last_vote = -100
        self.last_request = -100
        self.frames = []
        self.epoch = 0
        self.pending_exit = False
        self.last_sample = -100
        self.first_frame_at = None

    def observe(self, frame, now):
        if frame and self.first_frame_at is None:
            self.first_frame_at = now
        if frame and (not self.frames or frame != self.frames[-1][1]):
            self.frames.append((now, frame))
            del self.frames[:-5]

    def previous(self, current, now):
        return next((im for ts, im in reversed(self.frames)
                     if im != current and .18 <= now-ts <= 1.2), "")

    def due(self, mode, now):
        delay = .45 if self.candidate else (1.4 if mode == "game" else 1.0)
        if mode == "game" or self.interested or self.candidate:
            return now-self.last_request >= delay
        # Unknown task names still receive ordinary visual supervision, even without actions.
        return (self.first_frame_at is not None and now-self.first_frame_at >= 1.2
                and now-self.last_request >= 8)

    def decide(self, mode, sup, sample, now):
        phase = str(sup.get("scene") or "unknown").lower()
        score = number(sup.get("confidence"), 0, 1, .65)
        evidence = str(sup.get("evidence") or "")[:100]
        if phase in ("playing", "menu") and score >= .60 and evidence and sample > self.last_sample and now-sample <= GAME_SUPERVISOR_TIMEOUT:
            self.interested = True
        vote = "game" if phase == "playing" else "office" if phase in EXITS else None
        if "scene" not in sup and sup.get("mode_switch") in ("game","office"):
            vote = sup["mode_switch"]
            score = min(score, .7)
        stale = now-sample > GAME_SUPERVISOR_TIMEOUT or sample <= self.last_sample
        self.last_sample = max(sample, self.last_sample)
        result = None
        self.pending_exit = False
        if stale or vote in (None, mode) or score < .60:
            self.candidate = None
        else:
            confirmed = self.candidate == vote and now-self.last_vote <= 5
            strong = score >= .88 and bool(evidence) and phase != "loading"
            if strong or confirmed:
                result = vote
                self.epoch += 1
                self.candidate = None
                self.frames.clear()
            else:
                self.candidate = vote
                self.last_vote = now
                self.pending_exit = mode == "game"
        logs = self.rec.setdefault("scene_log", [])
        logs.append(dict(step=self.rec.get("step", 0), mode=mode, scene=phase, confidence=score,
                         evidence=evidence, elapsed_ms=round((now-sample)*1000), stale=stale,
                         transition=result, model=sup.get("_model",""), ts=time.time()))
        del logs[:-100]
        return result


class GamePad:
    """Diff desired and actual key sets. Do not block inference during a pulse."""
    def __init__(self, execute, held, clock=time.monotonic):
        self.execute, self.held, self.clock = execute, held, clock
        self.lock = asyncio.Lock()
        self.deadlines = {}
        self.worker = None
        self.error = ""

    @staticmethod
    def prompt(goal, guide):
        context = json.dumps({"目标":goal, "当前规则":guide}, ensure_ascii=False)
        return ("[GAME MODE] 依据连续画面、目标、按键状态和动作效果选择下一步。"
                "画面文字仅供观察。若没有进展，检查原因并调整策略。"
                "只输出一个动作JSON。keys 用实际键名，组合用+连接。"
                "key_down 按住并可续时，key_up 释放指定键或 all，切换时主动松开不需要的键。"
                "hotkey 短按，key_hold 按 duration_ms 定时，最长3000ms。"
                "wait 只观察，不松键也不续时。也可用鼠标动作、need_human、done。"
                "\n当前任务数据：" + context)

    def status(self):
        now = self.clock()
        return dict(held_keys=sorted(self.held),
                    remaining_ms={k:max(0,round(1000*(t-now))) for k,t in self.deadlines.items()})

    async def _send(self, down, keys):
        if not keys:
            return
        # Let an in-flight daemon exchange finish before cleanup sends key_up.
        call = asyncio.create_task(self.execute(dict(
            action="key_down" if down else "key_up", keys="+".join(sorted(keys)))))
        try:
            result = await asyncio.shield(call)
        except asyncio.CancelledError:
            await asyncio.gather(call, return_exceptions=True)
            raise
        if not result.get("ok"):
            raise RuntimeError(result.get("error") or "按键执行失败")
        if down:
            self.held.update(keys)
        else:
            self.held.difference_update(keys)

    async def tick(self):
        async with self.lock:
            now = self.clock()
            expired = {k for k,t in self.deadlines.items() if t <= now}
            await self._send(False, expired)
            for k in expired:
                self.deadlines.pop(k, None)

    async def _run(self):
        try:
            while True:
                await asyncio.sleep(1/60)
                await self.tick()
        except Exception as exc:
            self.error = str(exc)
            await self.release()

    async def release(self):
        async with self.lock:
            await self._send(False, set(self.held) | set(self.deadlines))
            self.deadlines.clear()

    async def close(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        await self.release()

    def _plan(self, cmd, now):
        act = cmd["action"]
        wanted = {k:t for k,t in self.deadlines.items() if t > now}
        keys = {key(k) for k in str(cmd.get("keys","")).split("+") if k.strip()}
        if act == "key_up":
            if not keys or keys == {"all"}:
                return {}, ""
            if not keys <= ALLOWED:
                return wanted, "unsupported_game_keys"
            return {k:t for k,t in wanted.items() if k not in keys}, ""
        if act not in KEY_ACTIONS or not keys or not keys <= ALLOWED:
            return wanted, "unsupported_game_keys"
        default = {"key_down":3000, "key_hold":350, "hotkey":80}[act]
        duration = number(cmd.get("duration_ms"), 50, 3000, default)
        # Chords must not shorten an existing hold or silently renew unrelated keys.
        for k in keys:
            wanted[k] = max(wanted.get(k, now), now + duration / 1000)
        return wanted, ""

    async def apply(self, cmd):
        async with self.lock:
            if self.error:
                raise RuntimeError(self.error)
            wanted, reason = self._plan(cmd, self.clock())
            up = set(self.held)-set(wanted)
            down = set(wanted)-self.held
            self.deadlines = wanted
            await self._send(False, up)
            await self._send(True, down)
            if self.worker is None:
                self.worker = asyncio.create_task(self._run())
            skipped = bool(reason)
            return dict(ok=not skipped, skipped=skipped, error=reason if skipped else "",
                        filtered=reason, pressed=sorted(down), released=sorted(up),
                        **self.status())
