"""Local game control. All deadlines use the host monotonic clock."""
import asyncio
import json
import math
import time

GAME_SUPERVISOR_TIMEOUT = 10.0
KEY_ACTIONS = {"hotkey", "key_down", "key_up", "key_hold", "drive"}
PLATFORM_GAMES = ("超级玛丽", "马里奥", "马力欧", "mario", "平台跳跃")
GAMES = (*PLATFORM_GAMES, "游戏", "赛车", "poki", "game", "racing", "卡丁车", "贪吃蛇", "2048", "赛道")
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
    return ALIASES.get(name, name)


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

    def observe(self, frame, now):
        if frame and (not self.frames or frame != self.frames[-1][1]):
            self.frames.append((now, frame))
            del self.frames[:-5]

    def previous(self, current, now):
        return next((im for ts, im in reversed(self.frames)
                     if im != current and .18 <= now-ts <= 1.2), "")

    def due(self, mode, now):
        delay = .45 if self.candidate else (1.4 if mode == "game" else 1.0)
        return (mode == "game" or self.interested) and now-self.last_request >= delay

    def decide(self, mode, sup, sample, now):
        phase = str(sup.get("scene") or "unknown").lower()
        score = number(sup.get("confidence"), 0, 1, .65)
        evidence = str(sup.get("evidence") or "")[:100]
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
        self.cooldown_until = 0
        self.cooldown = 3
        self.last_turn = ""
        self.turn_count = 0
        self.turn_until = 0
        self.bind = {}
        self.platform = False
        self.worker = None
        self.error = ""

    def configure(self, sup, goal):
        kind = str(sup.get("game_type") or "unknown").lower()
        racing = kind == "racing" or (kind == "unknown" and any(s in goal.lower() for s in ("赛车","racing","卡丁车")))
        self.bind = {}
        self.last_turn, self.turn_count, self.cooldown_until = "", 0, 0
        self.platform = not racing and (kind == "platform" or any(
            word in goal.lower() for word in PLATFORM_GAMES))
        if not racing:
            return
        mapping = sup.get("controls")
        mapping = mapping if isinstance(mapping, dict) else {}
        defaults = dict(accelerate="w", brake="s", left="a", right="d")
        if key(mapping.get("accelerate")) == "up":
            defaults = dict(accelerate="up", brake="down", left="left", right="right")
        for role in (*defaults, "boost"):
            value = mapping.get(role, defaults.get(role))
            if isinstance(value, dict):
                value = value.get("key")
            k = key(value)
            if k in ALLOWED and k not in self.bind.values():
                self.bind[role] = k
        self.cooldown = number(sup.get("boost_cooldown_ms"), 1000, 15000, 3000)/1000

    def learn_boost(self, sup):
        mapping = sup.get("controls")
        if not self.bind or not isinstance(mapping, dict) or sup.get("scene") != "playing":
            return
        boost = key(mapping.get("boost"))
        if boost in ALLOWED and boost not in self.bind.values() and number(sup.get("confidence"),0,1,0) >= .88:
            self.bind["boost"] = boost
            self.cooldown = number(sup.get("boost_cooldown_ms"),1000,15000,3000)/1000

    def prompt(self, goal, guide):
        base = f"[GAME MODE] 目标：{goal[:100]}。玩法：{guide[:180]}。根据连续帧判断运动，菜单或结算不要继续驾驶。"
        if self.platform:
            return base + (
                '按画面确认跳跃键。持续移动用 key_down right 或 left，最长3秒，同向再次按下续时。'
                '移动中跳跃只需另按跳跃键，保持方向。长跳用 key_hold 加 duration_ms，如确认空格跳跃时'
                '{"action":"key_hold","keys":"space","duration_ms":350}。'
                'wait 仅观察，不续时。停止用 key_up 指定键或 all。')
        if not self.bind:
            return base + "按本关实际键位操作，使用 key_down/key_up/hotkey/click/wait。"
        return base + "键位：" + json.dumps(self.bind, ensure_ascii=False) + (
            '。优先输出 {"action":"drive","throttle":1,"steering":0,"brake":0,"boost":false,"duration_ms":250}。'
            '转向 -1 左至 1 右，直行 0。无 boost 键禁用氮气，冷却中不要重复。若仅支持按键，用对应键位，直行保持油门。')

    def status(self):
        return dict(held_keys=sorted(self.held), boost_ready_in_ms=max(0,round((self.cooldown_until-self.clock())*1000)))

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
            self.last_turn, self.turn_count = "", 0

    async def close(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        await self.release()

    def _plan(self, cmd, now):
        act = cmd["action"]
        wanted = {k:t for k,t in self.deadlines.items() if t > now}
        keys = {key(k) for k in str(cmd.get("keys","")).split("+") if k.strip()}
        b = self.bind
        if act == "key_up":
            return {} if not keys or "all" in keys else {k:t for k,t in wanted.items() if k not in keys}, ""
        if act == "drive":
            if not b:
                return wanted, "not_racing"
            wanted = {k:t for k,t in wanted.items() if k == b.get("boost")}
            duration = number(cmd.get("duration_ms"), 70, 500, 250)/1000
            turn = number(cmd.get("steering"), -1, 1, 0)
            brake = number(cmd.get("brake"), 0, 1, 0)
            gas = number(cmd.get("throttle"), 0, 1, 0)
            if brake > 0 and "brake" in b:
                wanted[b["brake"]] = now + duration*brake
            elif gas > 0 and "accelerate" in b:
                wanted[b["accelerate"]] = now + (max(.55, duration) if gas == 1 else duration*gas)
            side = "left" if turn < 0 else "right"
            if abs(turn) > .06 and side in b:
                wanted[b[side]] = now + max(.05, duration*abs(turn))
            keys = {b["boost"]} if cmd.get("boost") is True and "boost" in b else set()
        elif not keys or not keys <= ALLOWED:
            return wanted, "unsupported_game_keys"
        if not b:
            if not self.platform:
                duration = 1.2 if act == "key_down" else number(cmd.get("duration_ms"),50,800,80)/1000
                for k in keys:
                    wanted[k] = now + duration
                return wanted, ""
            for left, right in (("left","right"), ("a","d")):
                if {left, right} <= keys:
                    return wanted, "opposite_directions"
                if left in keys or right in keys:
                    wanted.pop(right if left in keys else left, None)
            for k in keys:
                horizontal = k in ("left","right","a","d")
                if act == "key_down":
                    default = 3000 if horizontal else 1200
                elif act == "key_hold":
                    default = 1000 if horizontal else 350
                else:
                    default = 250 if k in ("space","up","w") else 80
                duration = number(cmd.get("duration_ms"), 50, 3000, default)
                # A jump chord must never shorten a movement already being held.
                wanted[k] = max(wanted.get(k, now), now + duration / 1000)
            return wanted, ""
        reason = ""
        if act != "drive":
            if keys - set(b.values()):
                reason = "unmapped_key"
            if b.get("brake") in keys:
                wanted.pop(b.get("accelerate"), None)
                wanted[b["brake"]] = now+.24
            elif b.get("accelerate") in keys:
                wanted.pop(b.get("brake"), None)
                wanted[b["accelerate"]] = now+.85
            for side, other in (("left","right"),("right","left")):
                if b.get(side) in keys:
                    wanted.pop(b.get(other), None)
                    self.turn_count = min(4,self.turn_count+1) if self.last_turn == side and now < self.turn_until else 1
                    self.turn_until, self.last_turn = now+.45, side
                    ms = number(cmd.get("duration_ms"),50,350,45+self.turn_count*40)
                    wanted[b[side]] = now+ms/1000
                    if b.get("accelerate") in wanted:
                        wanted[b["accelerate"]] = now+.85
        if b.get("boost") in keys:
            if now >= self.cooldown_until:
                self.cooldown_until = now+self.cooldown
                wanted[b["boost"]] = now+.085
            else:
                reason = "boost_cooldown"
        return wanted, reason

    async def apply(self, cmd):
        async with self.lock:
            if self.error:
                raise RuntimeError(self.error)
            wanted, reason = self._plan(cmd, self.clock())
            old = self.deadlines
            up = set(self.held)-set(wanted)
            down = set(wanted)-self.held
            self.deadlines = wanted
            await self._send(False, up)
            await self._send(True, down)
            if self.worker is None:
                self.worker = asyncio.create_task(self._run())
            skipped = bool(reason and wanted == old and not up and not down and cmd["action"] != "drive")
            return dict(ok=not skipped, skipped=skipped, error=reason if skipped else "",
                        filtered=reason, pressed=sorted(down), released=sorted(up),
                        remaining_ms={k:max(0,round(1000*(t-self.clock()))) for k,t in wanted.items()},
                        **self.status())
