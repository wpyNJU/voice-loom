"""macOS 本地 Computer Use 执行器（鼠标/键盘/应用打开，安全开关与辅助功能校验）。"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT_DIR = Path(__file__).resolve().parent.parent
SWIFT_SRC = Path(__file__).resolve().parent / "native" / "loom_cu.swift"
HELPER_BIN = ROOT_DIR / "state" / "loom-cu"
HUD_SRC = Path(__file__).resolve().parent / "native" / "loom_hud.swift"
HUD_BIN = ROOT_DIR / "state" / "loom-hud"
CAP_SRC = Path(__file__).resolve().parent / "native" / "loom_cap.swift"
CAP_BIN = ROOT_DIR / "state" / "loom-cap"

SUPPORTED_ACTIONS = {
    "click",
    "double_click",
    "right_click",
    "move",
    "scroll",
    "drag",
    "swipe",
    "draw_path",
    "type",
    "hotkey",
    "key_hold",
    "hold",
    "key_down",
    "key_up",
    "open_app",
    "open_url",
}


def ensure_helper_built() -> Path:
    HELPER_BIN.parent.mkdir(parents=True, exist_ok=True)
    need_build = (
        not HELPER_BIN.is_file()
        or HELPER_BIN.stat().st_mtime < SWIFT_SRC.stat().st_mtime
    )
    if need_build:
        proc = subprocess.run(
            ["swiftc", "-O", str(SWIFT_SRC), "-o", str(HELPER_BIN)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"编译 loom-cu 失败：{proc.stderr.strip()[:300]}")
        os.chmod(HELPER_BIN, 0o755)
    return HELPER_BIN


def ensure_hud_built() -> Path:
    HUD_BIN.parent.mkdir(parents=True, exist_ok=True)
    need_build = (
        not HUD_BIN.is_file()
        or HUD_BIN.stat().st_mtime < HUD_SRC.stat().st_mtime
    )
    if need_build:
        proc = subprocess.run(
            ["swiftc", "-O", str(HUD_SRC), "-o", str(HUD_BIN)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"编译 loom-hud 失败：{proc.stderr.strip()[:300]}")
        os.chmod(HUD_BIN, 0o755)
    return HUD_BIN


def ensure_cap_built() -> Path:
    CAP_BIN.parent.mkdir(parents=True, exist_ok=True)
    need_build = (
        not CAP_BIN.is_file()
        or CAP_BIN.stat().st_mtime < CAP_SRC.stat().st_mtime
    )
    if need_build:
        proc = subprocess.run(
            ["swiftc", "-O", str(CAP_SRC), "-o", str(CAP_BIN)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"编译 loom-cap 失败：{proc.stderr.strip()[:300]}")
        os.chmod(CAP_BIN, 0o755)
    return CAP_BIN


class FastScreenStream:
    """常驻 ScreenCaptureKit GPU 硬件采集流（零磁盘 I/O + 原始像素帧差 + GPU 窗口裁剪 + 内存 JPEG 编码）。"""

    def __init__(
        self,
        fps: float = 2.0,
        width: int = 960,
        quality: float = 0.62,
        crop: tuple[float, float, float, float] | None = None,
        diff_thresh: float = 0.012,
    ) -> None:
        self.fps = fps
        self.width = width
        self.quality = quality
        self.crop = crop
        self.diff_thresh = diff_thresh
        self._proc: asyncio.subprocess.Process | None = None

    async def start(self) -> bool:
        try:
            binary = await asyncio.to_thread(ensure_cap_built)
            cmd = [
                str(binary),
                "--fps", str(self.fps),
                "--width", str(self.width),
                "--quality", str(self.quality),
                "--diff", str(self.diff_thresh),
            ]
            if self.crop and len(self.crop) == 4:
                x1, y1, x2, y2 = self.crop
                cmd.extend(["--crop", f"{x1:.1f},{y1:.1f},{x2:.1f},{y2:.1f}"])
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=4 * 1024 * 1024,
            )
            return True
        except Exception:
            self._proc = None
            return False

    async def fresh_frame(self, marker: str):
        proc = self._proc
        if not proc or not proc.stdin or proc.returncode is not None:
            return None
        try:
            async with asyncio.timeout(1.5):
                proc.stdin.write(f"FRAME {marker}\n".encode("ascii"))
                await proc.stdin.drain()
                while True:
                    event = await self.read_event()
                    if event is None:
                        return None
                    if event.get("type") == "frame" and event.get("requested") == marker and event.get("data"):
                        return event
        except (TimeoutError, OSError):
            return None

    async def read_event(self, timeout: float = 5.0) -> dict[str, Any] | None:
        if not self._proc or not self._proc.stdout:
            return None
        try:
            line = await asyncio.wait_for(self._proc.stdout.readline(), timeout=timeout)
            if not line:
                self.read_error = "eof"
                return None
            return json.loads(line.decode("utf-8", "replace"))
        except Exception as exc:
            self.read_error = "timeout" if isinstance(exc, TimeoutError) else type(exc).__name__
            return None

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc and proc.returncode is None:
            try:
                if proc.stdin:
                    proc.stdin.write(b"QUIT\n")
                    await proc.stdin.drain()
                    proc.stdin.close()
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass


class ModeScreenStream:
    """Keep one coordinate space through native stalls, fallback and recovery."""

    def __init__(self, game, fps, crop, screen, rec):
        self.game = game
        self.fps = 8.0 if game else max(6.0, fps)
        self.width = 480 if game else 960
        self.crop = crop if game else None
        self.screen = screen
        self.rec = rec
        self.stream = None
        self.retry_at = self.next_frame = 0.
        self.misses = 0
        self.source = ""
        self.started = False

    def _log(self, source, reason=""):
        if self.source == source:
            return
        self.source = source
        log = self.rec.setdefault("capture_log", [])
        log.append(dict(ts=time.time(), step=self.rec.get("step", 0), source=source,
                        game=self.game, fps=self.fps, crop=self.crop, reason=reason))
        del log[:-80]

    async def close(self):
        if self.stream:
            stream, self.stream = self.stream, None
            await stream.close()

    async def _fallback(self, reason):
        self._log("screencapture", reason)
        now = time.monotonic()
        if self.next_frame > now:
            await asyncio.sleep(self.next_frame - now)
        self.next_frame = time.monotonic() + 1 / self.fps
        if self.crop:
            sw, sh = self.screen
            if not sw or not sh:
                return {"type": "unavailable"}
            x, y, right, bottom = [round(v * size / 1000) for v, size in
                                   zip(self.crop, (sw, sh, sw, sh))]
            data, _ = await capture_screen_local(self.width, region=(x, y, right-x, bottom-y))
        else:
            data, _ = await capture_screen_local(max_dim=self.width)
        if not data:
            return {"type": "unavailable"}
        return dict(type="frame", data=data, source=self.source, crop=self.crop)

    async def read_event(self):
        if not self.stream and time.monotonic() >= self.retry_at:
            stream = FastScreenStream(fps=self.fps, width=self.width, crop=self.crop,
                                      quality=.52 if self.game else .62,
                                      diff_thresh=0.0 if self.game else .012)
            if await stream.start():
                self.stream = stream
                self.started = False
                self.misses = 0
            else:
                self.retry_at = time.monotonic() + 2
        if not self.stream:
            return await self._fallback("native_start")
        ev = await self.stream.read_event(timeout=.5 if self.started else 2.)
        if ev is not None:
            self.started = True
            self.misses = 0
            if ev.get("type") == "frame":
                if self.game and ev.get("w", 0) > self.width:
                    await self.close()
                    self.retry_at = time.monotonic() + 2
                    return await self._fallback("unexpected_width")
                self._log("sck")
                ev.update(source=self.source, crop=self.crop)
            return ev
        self.misses += 1
        reason = getattr(self.stream, "read_error", "") or "native_read"
        if self.misses >= 3 or reason != "timeout":
            await self.close()
            self.retry_at = time.monotonic() + 2
        return await self._fallback(reason)

    async def fresh_frame(self, marker):
        if self.stream:
            ev = await self.stream.fresh_frame(marker)
            if ev:
                self._log("sck")
                ev.update(source=self.source, crop=self.crop)
                return ev
        return await self._fallback("fresh_frame")


class ControlHud:
    """屏幕顶部红色「AI 正在操控电脑」常驻悬浮条 + 全局 ESC 退出监听。"""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._watch_task: asyncio.Task | None = None

    async def start(self, initial_text: str, on_stop, on_resume=None) -> None:
        try:
            binary = await asyncio.to_thread(ensure_hud_built)
            self._proc = await asyncio.create_subprocess_exec(
                str(binary),
                initial_text,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            async def _watch():
                try:
                    if not self._proc or not self._proc.stdout:
                        return
                    while True:
                        line = await self._proc.stdout.readline()
                        if not line:
                            break
                        s = line.decode("utf-8", "replace").strip()
                        if s.startswith("STOP:"):
                            reason = "用户按 ESC 退出控制" if "esc" in s else "用户点击屏幕悬浮条退出控制"
                            on_stop(reason)
                            break
                        if s == "RESUME" and on_resume is not None:
                            on_resume("用户在屏幕悬浮卡片点击了继续")
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            self._watch_task = asyncio.create_task(_watch())
        except Exception:
            self._proc = None

    async def update(self, text: str) -> None:
        if self._proc and self._proc.stdin and self._proc.returncode is None:
            try:
                self._proc.stdin.write((text.replace("\n", " ") + "\n").encode("utf-8"))
                await self._proc.stdin.drain()
            except Exception:
                pass

    async def move_ai_cursor(self, x: float, y: float) -> None:
        if self._proc and self._proc.stdin and self._proc.returncode is None:
            try:
                line = f"CURSOR:{float(x):.1f}:{float(y):.1f}\n"
                self._proc.stdin.write(line.encode("utf-8"))
                await self._proc.stdin.drain()
            except Exception:
                pass

    async def show_click(self, x: float, y: float, action: str = "click") -> None:
        if self._proc and self._proc.stdin and self._proc.returncode is None:
            try:
                line = f"CLICK:{float(x):.1f}:{float(y):.1f}:{action}\n"
                self._proc.stdin.write(line.encode("utf-8"))
                await self._proc.stdin.drain()
            except Exception:
                pass

    async def show_ask(self, message: str) -> None:
        if self._proc and self._proc.stdin and self._proc.returncode is None:
            try:
                clean = (message or "需要你人工接管，处理完后点击继续。").replace("\n", "\\n")
                self._proc.stdin.write(f"ASK:{clean}\n".encode("utf-8"))
                await self._proc.stdin.drain()
            except Exception:
                pass

    async def clear_ask(self) -> None:
        if self._proc and self._proc.stdin and self._proc.returncode is None:
            try:
                self._proc.stdin.write(b"CLEAR_ASK\n")
                await self._proc.stdin.drain()
            except Exception:
                pass

    async def show_subtitle(self, text: str) -> None:
        if self._proc and self._proc.stdin and self._proc.returncode is None:
            try:
                clean = (text or "").replace("\n", " ").strip()
                if clean:
                    self._proc.stdin.write(f"SUB:{clean}\n".encode("utf-8"))
                    await self._proc.stdin.drain()
            except Exception:
                pass

    async def show_ai_say(self, text: str) -> None:
        if self._proc and self._proc.stdin and self._proc.returncode is None:
            try:
                clean = (text or "").replace("\r", "").replace("\n", "\\n").strip()
                if clean:
                    self._proc.stdin.write(f"SAY:{clean[:360]}\n".encode("utf-8"))
                    await self._proc.stdin.drain()
            except Exception:
                pass

    async def close(self) -> None:
        if self._watch_task and not self._watch_task.done():
            self._watch_task.cancel()
        proc = self._proc
        self._proc = None
        if proc and proc.returncode is None:
            try:
                if proc.stdin:
                    proc.stdin.write(b"QUIT\n")
                    await proc.stdin.drain()
                    proc.stdin.close()
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass


class _CuDaemon:
    """常驻 loom-cu --daemon 管道执行器：省去每次 60~100ms 的子进程冷启动，key_down/key_up 降至 < 5ms！"""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    async def _ensure_running(self) -> asyncio.subprocess.Process:
        if self._proc and self._proc.returncode is None and self._proc.stdin and self._proc.stdout:
            return self._proc
        binary = await asyncio.to_thread(ensure_helper_built)
        self._proc = await asyncio.create_subprocess_exec(
            str(binary),
            "--daemon",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=2 * 1024 * 1024,
        )
        return self._proc

    async def call(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._lock:
            for attempt in range(2):
                try:
                    proc = await self._ensure_running()
                    assert proc.stdin and proc.stdout
                    proc.stdin.write(raw_line)
                    await proc.stdin.drain()
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=15)
                    if not line:
                        raise RuntimeError("daemon_eof")
                    return json.loads(line.decode("utf-8", "replace").strip())
                except Exception as exc:
                    if self._proc and self._proc.returncode is None:
                        try:
                            self._proc.kill()
                        except Exception:
                            pass
                    self._proc = None
                    if attempt == 1:
                        return {"ok": False, "error": f"daemon_error: {exc}"}
        return {"ok": False, "error": "daemon_unavailable"}


_CU_DAEMON = _CuDaemon()


async def _run_helper(args: list[str], stdin_obj: dict[str, Any] | None = None) -> dict[str, Any]:
    # 无额外 CLI 参数的常规动作走常驻 daemon（< 5ms），--check 等仍走单次进程保证权限实时性
    if not args and stdin_obj is not None:
        return await _CU_DAEMON.call(stdin_obj)
    binary = await asyncio.to_thread(ensure_helper_built)
    proc = await asyncio.create_subprocess_exec(
        str(binary),
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    raw_in = json.dumps(stdin_obj, ensure_ascii=False).encode("utf-8") if stdin_obj is not None else b""
    stdout, stderr = await asyncio.wait_for(proc.communicate(raw_in), timeout=15)
    txt = stdout.decode("utf-8", "replace").strip()
    if not txt:
        return {"ok": False, "error": stderr.decode("utf-8", "replace").strip() or "helper_no_output"}
    try:
        return json.loads(txt)
    except ValueError:
        return {"ok": False, "error": f"helper_invalid_json: {txt[:200]}"}


async def check_status() -> dict[str, Any]:
    try:
        return await _run_helper(["--check"])
    except Exception as exc:
        return {"ok": False, "trusted": False, "error": str(exc)}


async def capture_screen_local(max_dim: int = 1024, *, region=None) -> tuple[str, str]:
    """在服务端直接调用 macOS screencapture 截屏并压缩为 JPEG（供独立 Demo 使用）。"""
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f:
            tmp_path = f.name
        p1 = await asyncio.create_subprocess_exec(
            "screencapture", "-x", "-t", "jpg",
            *(["-R" + ",".join(map(str, region))] if region else ["-m"]), tmp_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(p1.wait(), timeout=5)
        if p1.returncode != 0 or not os.path.isfile(tmp_path):
            return "", "image/jpeg"
        p2 = await asyncio.create_subprocess_exec(
            "sips", "--resampleWidth" if region else "-Z", str(max_dim),
            "-s", "formatOptions", "65", tmp_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(p2.wait(), timeout=5)
        if p2.returncode:
            return "", "image/jpeg"
        raw = Path(tmp_path).read_bytes()
        return base64.b64encode(raw).decode("ascii"), "image/jpeg"
    except Exception:
        return "", "image/jpeg"
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


async def find_ax_target(query: str) -> dict[str, Any]:
    """Tier 1: macOS 原生 Accessibility Tree 毫秒级定位（< 30ms，0px 误差）。"""
    q = (query or "").strip()
    if not q:
        return {"ok": True, "found": False, "method": "ax"}
    try:
        return await _run_helper([], stdin_obj={"action": "find_ax", "text": q})
    except Exception as exc:
        return {"ok": False, "found": False, "method": "ax", "error": str(exc)}


async def find_ocr_target(image_b64: str, query: str) -> dict[str, Any]:
    """Tier 2: macOS 本地 Apple Vision OCR 极速文字定位（~100ms，支持游戏与远程桌面）。"""
    q = (query or "").strip()
    if not q or not image_b64:
        return {"ok": True, "found": False, "method": "ocr"}
    tmp_path = ""
    try:
        raw = base64.b64decode(image_b64)
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f:
            f.write(raw)
            tmp_path = f.name
        return await _run_helper([], stdin_obj={"action": "find_ocr", "image_path": tmp_path, "text": q})
    except Exception as exc:
        return {"ok": False, "found": False, "method": "ocr", "error": str(exc)}
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


async def open_accessibility_settings() -> None:
    proc = await asyncio.create_subprocess_exec(
        "open",
        "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    )
    await proc.wait()


def _parse_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_int(val: Any, default: int = -5) -> int:
    if val is None or val == "":
        return default
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return default


APP_ALIASES = {
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "谷歌浏览器": "Google Chrome",
    "浏览器": "Google Chrome",
    "safari": "Safari",
    "vscode": "Visual Studio Code",
    "vs code": "Visual Studio Code",
    "code": "Visual Studio Code",
    "cursor": "Cursor",
    "wechat": "WeChat",
    "微信": "WeChat",
    "feishu": "Feishu",
    "lark": "Feishu",
    "飞书": "Feishu",
    "terminal": "Terminal",
    "终端": "Terminal",
    "iterm": "iTerm",
    "finder": "Finder",
    "访达": "Finder",
    "settings": "System Settings",
    "system settings": "System Settings",
    "系统设置": "System Settings",
    "设置": "System Settings",
    "notes": "Notes",
    "备忘录": "Notes",
    "uu远程": "UURemote",
    "uu": "UURemote",
    "wps": "wpsoffice",
    "xcode": "Xcode",
}


def _resolve_mac_app(raw_name: str) -> str:
    name = raw_name.strip()
    low = name.lower().replace(" ", "")
    if name.lower() in APP_ALIASES:
        return APP_ALIASES[name.lower()]
    if low in APP_ALIASES:
        return APP_ALIASES[low]
    # 扫描 /Applications 与 /System/Applications 做不区分大小写的包含匹配
    candidates: list[str] = []
    for base in (Path("/Applications"), Path("/System/Applications"), Path.home() / "Applications"):
        if not base.is_dir():
            continue
        try:
            for item in base.iterdir():
                if item.suffix == ".app":
                    stem = item.stem
                    stem_low = stem.lower().replace(" ", "")
                    if stem_low == low:
                        return stem
                    if low in stem_low or stem_low in low:
                        candidates.append(stem)
        except OSError:
            pass
    if candidates:
        candidates.sort(key=len)
        return candidates[0]
    return name


async def execute_action(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "").strip().lower()
    if action not in SUPPORTED_ACTIONS:
        return {"error": f"不支持的动作：{action}（支持：{', '.join(sorted(SUPPORTED_ACTIONS))}）"}

    if action == "open_app":
        raw_target = str(args.get("target") or args.get("text") or "").strip()
        if not raw_target or len(raw_target) > 120 or any(ch in raw_target for ch in ("\n", "\r", "\x00")):
            return {"error": "请提供有效的应用名称（如 Google Chrome / Safari / Finder / Visual Studio Code）"}
        resolved = _resolve_mac_app(raw_target)
        proc = await asyncio.create_subprocess_exec(
            "open", "-a", resolved,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
        if proc.returncode != 0 and resolved != raw_target:
            proc = await asyncio.create_subprocess_exec(
                "open", "-a", raw_target,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
        if proc.returncode != 0:
            return {"error": f"打开应用失败：{stderr.decode('utf-8', 'replace').strip() or resolved}"}
        return {"ok": True, "action": "open_app", "target": resolved}

    if action == "open_url":
        target = str(args.get("target") or args.get("text") or "").strip()
        parsed = urlparse(target)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return {"error": "open_url 仅支持 http/https 网址"}
        proc = await asyncio.create_subprocess_exec(
            "open", target,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
        if proc.returncode != 0:
            return {"error": f"打开网址失败：{stderr.decode('utf-8', 'replace').strip()}"}
        return {"ok": True, "action": "open_url", "target": target}

    payload: dict[str, Any] = {"action": action}
    if action in ("click", "double_click", "right_click", "move", "scroll", "drag", "swipe"):
        x = _parse_float(args.get("x"))
        y = _parse_float(args.get("y"))
        if action != "scroll" and (x is None or y is None):
            return {"error": f"{action} 需要提供 0~1000 的归一化坐标 x 和 y"}
        payload["x"] = 500.0 if x is None else max(0.0, min(1000.0, x))
        payload["y"] = 500.0 if y is None else max(0.0, min(1000.0, y))
    if action in ("drag", "swipe"):
        x2 = _parse_float(args.get("x2") if args.get("x2") is not None else args.get("end_x"))
        y2 = _parse_float(args.get("y2") if args.get("y2") is not None else args.get("end_y"))
        if x2 is None or y2 is None:
            return {"error": f"{action} 需要提供终点坐标 x2 和 y2"}
        payload["action"] = "drag"
        payload["x2"] = max(0.0, min(1000.0, x2))
        payload["y2"] = max(0.0, min(1000.0, y2))
        if args.get("duration_ms") is not None:
            payload["duration_ms"] = max(120, min(2000, _parse_int(args.get("duration_ms"), 320)))
    if action == "draw_path":
        raw_pts = args.get("points")
        if not isinstance(raw_pts, list) or len(raw_pts) < 2:
            return {"error": "draw_path 需要提供至少 2 个坐标点 points: [[x,y], ...]"}
        pts: list[list[float]] = []
        for pt in raw_pts[:80]:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                px = _parse_float(pt[0])
                py = _parse_float(pt[1])
                if px is not None and py is not None:
                    pts.append([max(0.0, min(1000.0, px)), max(0.0, min(1000.0, py))])
        if len(pts) < 2:
            return {"error": "draw_path 有效坐标点不足 2 个"}
        payload["points"] = pts
        if args.get("duration_ms") is not None:
            payload["duration_ms"] = max(120, min(2500, _parse_int(args.get("duration_ms"), 360)))
    if action == "scroll":
        dx = _parse_int(args.get("delta_x"), 0)
        dy_default = 0 if dx != 0 else -5
        payload["delta_x"] = max(-30, min(30, dx))
        payload["delta_y"] = max(-30, min(30, _parse_int(args.get("delta_y"), dy_default)))
    if action == "type":
        text = str(args.get("text") or "")
        if not text:
            return {"error": "type 动作需要提供 text"}
        payload["text"] = text[:4000]
    if action in ("hotkey", "key_hold", "hold", "key_down", "key_up"):
        raw_keys = args.get("keys") or args.get("text") or ("all" if action == "key_up" else "")
        if isinstance(raw_keys, list):
            keys = "+".join(str(k).strip().lower() for k in raw_keys if str(k).strip())
        else:
            keys = str(raw_keys).strip()
        if not keys:
            return {"error": f"{action} 动作需要提供 keys（如 up / up+left / w / cmd+l）"}
        payload["keys"] = keys[:60]
        if action in ("key_hold", "hold"):
            payload["action"] = "key_hold"
            dur = _parse_int(args.get("duration_ms"), 600)
            payload["duration_ms"] = max(50, min(5000, dur))

    res = await _run_helper([], stdin_obj=payload)
    if not res.get("ok"):
        if res.get("error") == "protected_system_menu":
            raise RuntimeError("已拦截苹果菜单或系统电源选项，未执行点击。")
        if res.get("error") == "need_accessibility":
            return {
                "error": "macOS 尚未授予「辅助功能」权限，请在「系统设置 → 隐私与安全性 → 辅助功能」中开启运行本服务的终端/Python 或 Loom Desktop。"
            }
        return {"error": f"桌面操作失败：{res.get('error')}"}
    return res


async def observe_focus(reference=""):
    """Collect a small, read-only application/window observation."""
    try:
        result = await _run_helper([], {"action": "observe_focus", "text": reference})
        return result if result.get("ok") else {}
    except Exception:
        return {}
