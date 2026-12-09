"""Vidu S3 组件版（External Lives）音频驱动桥接器。

把 Loom 实时语音模型（Gemini 4 Live / Qwen3.8 Omni / 豆包 Seeduplex）
输出的 24kHz 单声道 pcm_s16le 裸音频、回复字幕与打断信号实时转发到：
  wss://{host}/live/v1/external-lives/{live_id}/stream
由 Vidu 实时渲染数字人画面并通过托管 AliRTC 推送给浏览器。
"""
import asyncio
import base64
import json
import secrets
import time
from urllib.parse import urlparse

import aiohttp


class ViduComponentBridge:
    def __init__(self, http: aiohttp.ClientSession, host: str, api_key: str, live_id: str, client_secret: str):
        self.http = http
        self.host = host.rstrip("/")
        self.api_key = api_key
        self.live_id = str(live_id)
        self.client_secret = client_secret
        self.conn_id = "loom-" + secrets.token_hex(6)

        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.ready = False
        self.closed = False
        self.seq_id = 0
        self.bytes_sent = 0
        self.last_error = ""
        self._lock = asyncio.Lock()
        self._reader_task: asyncio.Task | None = None
        self._ready_evt = asyncio.Event()

    def _ws_url(self) -> str:
        parsed = urlparse(self.host)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        q = f"conn_id={self.conn_id}"
        if self.client_secret:
            q += f"&client_secret={self.client_secret}"
        return f"{scheme}://{parsed.netloc}/live/v1/external-lives/{self.live_id}/stream?{q}"

    async def connect(self, timeout_secs: float = 20.0) -> None:
        url = self._ws_url()
        headers = {"Authorization": f"Token {self.api_key}"} if self.api_key else {}
        self.ws = await self.http.ws_connect(url, headers=headers, heartbeat=15, max_msg_size=16 * 1024 * 1024)
        self._reader_task = asyncio.create_task(self._read_loop())

        # 发送 conn_init (type=1) 并在 NOT_READY 时短暂重试
        deadline = time.monotonic() + timeout_secs
        while not self.ready and not self.closed and time.monotonic() < deadline:
            await self._send_signal(1, {"conn_init": {"version": 1}})
            try:
                await asyncio.wait_for(self._ready_evt.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                continue
        if not self.ready:
            raise RuntimeError(self.last_error or "Vidu Component WS 初始化超时")

    async def _read_loop(self) -> None:
        assert self.ws is not None
        try:
            async for msg in self.ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except ValueError:
                        continue
                    t = data.get("type")
                    if t == 2:
                        ack = (data.get("payload") or {}).get("conn_init_ack") or {}
                        if ack.get("success"):
                            self.ready = True
                            self._ready_evt.set()
                    elif t == 6:
                        self.last_error = f"Vidu 服务端强制挂断: {data.get('payload')}"
                        break
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = str(exc)
        finally:
            self.closed = True
            self.ready = False
            self._ready_evt.set()

    async def _send_signal(self, msg_type: int, payload: dict) -> None:
        if not self.ws or self.ws.closed:
            return
        async with self._lock:
            self.seq_id += 1
            frame = {
                "type": msg_type,
                "live_id": self.live_id,
                "seq_id": self.seq_id,
                "payload": payload,
            }
            await self.ws.send_json(frame)

    async def send_pcm_b64(self, b64_pcm: str) -> None:
        """将模型输出的 24kHz s16le 单声道 Base64 PCM 解码为裸字节帧推送给 Vidu。"""
        if not self.ready or self.closed or not self.ws or self.ws.closed or not b64_pcm:
            return
        raw = base64.b64decode(b64_pcm)
        if not raw:
            return
        # 按 4800B (100ms @ 24kHz 16-bit mono) 切片推送，保证流畅低延迟
        chunk_size = 4800
        async with self._lock:
            if not self.ws or self.ws.closed:
                return
            for pos in range(0, len(raw), chunk_size):
                piece = raw[pos : pos + chunk_size]
                await self.ws.send_bytes(piece)
                self.bytes_sent += len(piece)

    async def send_reply_text(self, text: str) -> None:
        """同步模型回复文本（type=10），辅助表情/动作渲染。"""
        if not self.ready or self.closed or not text.strip():
            return
        await self._send_signal(10, {"text": text.strip()})

    async def send_interrupt(self) -> None:
        """用户打断时立即通知 Vidu 停止当前数字人播报（type=7）。"""
        if not self.ready or self.closed:
            return
        await self._send_signal(7, {"audio_interrupted": {}})

    async def close(self) -> None:
        if self.closed and (not self.ws or self.ws.closed):
            return
        try:
            if self.ws and not self.ws.closed:
                await self._send_signal(5, {"call_hangup": {}})
                await self.ws.close()
        except Exception:
            pass
        self.closed = True
        self.ready = False
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
