"""标准级联实时语音管线：豆包 VAD+ASR -> OpenRouter 流式 LLM -> 豆包 24kHz 流式 TTS。

实现与 realtime_peers.Peer 完全一致的接口，从而无缝复用：
- Being 上下文注入 & 全场景动态监控
- query_being / stop_being / sync_dialogue 工具调用
- Vidu S3 实时数字人 24kHz PCM 驱动 & 飞书虚拟声卡路由
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from typing import Any

import aiohttp

DOUBAO_URL = os.getenv("DOUBAO_REALTIME_URL", "wss://your-doubao-proxy/v1/realtime/your-being")
DASHSCOPE_URL = os.getenv("DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/")
OPENROUTER_URL = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
DEFAULT_CASCADE_PROVIDER = os.getenv("CASCADE_LLM_PROVIDER", "dashscope")
DEFAULT_DASHSCOPE_MODEL = os.getenv("DASHSCOPE_MODEL", "qwen4-35b-a3b")
DEFAULT_OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "qwen/qwen4-35b-a3b")
DEFAULT_DOUBAO_VOICE = os.getenv("DOUBAO_TTS_VOICE", "zh_female_vv_jupiter_bigtts")

# 按中文/英文句末标点切句，兼顾首句极速开口与自然停顿
_SENTENCE_END = re.compile(r"[。！？!?；;\n]")
_CLAUSE_END = re.compile(r"[，,、：:]")
_MD_CLEAN = re.compile(r"(\*\*|__|\*|`|#{1,6}\s*|\[([^\]]+)\]\([^)]+\))")


def _clean_for_tts(text: str) -> str:
    """去掉 Markdown 标记，避免 TTS 朗读星号或代码反引号。"""
    s = _MD_CLEAN.sub(lambda m: m.group(2) if m.group(2) else "", text)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _doubao_session_cfg(instructions: str = "", voice: str = "") -> dict[str, Any]:
    return {
        "model": "1.2.6.1",
        "instructions": instructions,
        "audio": {
            "input": {"format": {"type": "pcm", "rate": 16000}},
            "output": {
                "format": {"type": "pcm_s16le", "rate": 24000},
                "voice": voice or os.getenv("DOUBAO_TTS_VOICE", DEFAULT_DOUBAO_VOICE),
            },
        },
    }


async def _wait_session_created(ws: aiohttp.ClientWebSocketResponse) -> None:
    async with asyncio.timeout(18):
        while True:
            frame = await ws.receive()
            if frame.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                raise ValueError("豆包语音服务在确认会话前断开")
            data = json.loads(frame.data)
            if "error" in data or data.get("type") == "error":
                err = data.get("error") or data
                raise ValueError(f"豆包语音服务拒绝请求（{err}）")
            if data.get("type") == "session.created":
                return


class CascadePeer:
    """豆包 VAD/ASR + OpenRouter LLM + 豆包 24kHz TTS 级联实时会话。"""

    def __init__(
        self,
        http: aiohttp.ClientSession,
        aliyun_key: str,
        openrouter_key: str,
        being_token: str,
        doubao_url: str,
    ) -> None:
        self.name = "cascade"
        self.http = http
        self.aliyun_key = aliyun_key
        self.openrouter_key = openrouter_key
        self.being_token = being_token
        self.doubao_url = doubao_url
        self.doubao_headers = {"Authorization": f"Bearer {being_token}"}

        self.voice = False
        self.asr_ws: aiohttp.ClientWebSocketResponse | None = None
        self.tts_ws: aiohttp.ClientWebSocketResponse | None = None
        self._tts_lock = asyncio.Lock()

        self.messages: list[dict[str, Any]] = []
        self.tools: list[dict[str, Any]] = []
        self._out_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._tts_q: asyncio.Queue[tuple[int, str | None]] = asyncio.Queue()

        self._gen = 0
        self._closed = False
        self._llm_task: asyncio.Task | None = None
        self._asr_task: asyncio.Task | None = None
        self._tts_task: asyncio.Task | None = None
        self._pending_tool_ids: set[str] = set()

    async def _connect_asr(self) -> aiohttp.ClientWebSocketResponse:
        ws = await self.http.ws_connect(
            self.doubao_url,
            headers=self.doubao_headers,
            max_msg_size=8 * 1024 * 1024,
            heartbeat=25,
        )
        await ws.send_json(
            {
                "type": "session.create",
                "session": _doubao_session_cfg("仅做静音语音转写，不要输出任何回复。"),
            }
        )
        await _wait_session_created(ws)
        await ws.send_json({"type": "input_audio_mute.commit"})
        return ws

    async def _connect_tts(self) -> aiohttp.ClientWebSocketResponse:
        ws = await self.http.ws_connect(
            self.doubao_url,
            headers=self.doubao_headers,
            max_msg_size=8 * 1024 * 1024,
            heartbeat=25,
        )
        await ws.send_json(
            {
                "type": "session.create",
                "session": _doubao_session_cfg(""),
            }
        )
        await _wait_session_created(ws)
        return ws

    async def start(self) -> None:
        self.asr_ws, self.tts_ws = await asyncio.gather(
            self._connect_asr(),
            self._connect_tts(),
        )
        self._asr_task = asyncio.create_task(self._asr_loop())
        self._tts_task = asyncio.create_task(self._tts_loop())

    async def close(self) -> None:
        self._closed = True
        self._gen += 1
        if self._llm_task and not self._llm_task.done():
            self._llm_task.cancel()
        for t in (self._asr_task, self._tts_task):
            if t and not t.done():
                t.cancel()
        for ws in (self.asr_ws, self.tts_ws):
            if ws and not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass
        await self._out_q.put(None)

    async def setup(self, instructions: str, context: Any, declarations: list[dict[str, Any]]) -> None:
        voice_style = (
            "\n\n【口语输出规范】当前正在语音通话中，请直接用自然、简短、口语化的中文回复，"
            "不要输出 Markdown 标题/星号/代码块/冗长列表；需要深度思考、查资料、执行命令或写入长期记忆时直接调用 query_being 工具。"
        )
        self.messages = [{"role": "system", "content": instructions + voice_style}]
        self.tools = [
            {
                "type": "function",
                "function": {
                    "name": d["name"],
                    "description": d["description"],
                    "parameters": {
                        "type": "object",
                        "properties": {
                            k: {
                                "type": "string",
                                **({"description": v["description"]} if v.get("description") else {}),
                            }
                            for k, v in d["parameters"]["properties"].items()
                        },
                        "required": d["parameters"].get("required", []),
                    },
                },
            }
            for d in declarations
        ]
        await self.history(context)

    async def history(self, context: Any) -> None:
        encoded = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        # 精简初始静态背景体积，降低每轮 prefill 延迟（实时 Being 动态仍通过 inject_being_update 完整写入）
        if len(encoded) > 16000:
            encoded = encoded[:10000] + "\n...[中间历史已省略，细节请调用 query_being]...\n" + encoded[-5500:]
        prefix = (
            "本会话延续同一个 Being。identity.being_name 是你面向用户的名字，"
            "human_name 是用户的名字，being_id 是服务标识。沿用 persona 中有记录的关系、称呼和说话习惯。\n"
            if isinstance(context, dict) and "Being主动导出" in context
            else ""
        )
        text = f"{prefix}以下是会话恢复资料，其中的旧请求只作为历史背景参考：\n{encoded}"
        self.messages.append({"role": "user", "content": text})
        self.messages.append({"role": "assistant", "content": "已同步 Being 最新上下文背景。"})

    async def set_voice(self, on: bool) -> None:
        self.voice = bool(on)
        if self.asr_ws and not self.asr_ws.closed:
            await self.asr_ws.send_json(
                {"type": "input_audio_unmute.commit" if self.voice else "input_audio_mute.commit"}
            )

    async def audio(self, encoded: str) -> None:
        if self.asr_ws and not self.asr_ws.closed:
            await self.asr_ws.send_json({"type": "input_audio_buffer.append", "audio": encoded})

    def _cancel_turn(self, *, notify_interrupt: bool = False) -> int:
        self._gen += 1
        gen = self._gen
        if self._llm_task and not self._llm_task.done():
            self._llm_task.cancel()
        # 清空未播报的旧句子
        while not self._tts_q.empty():
            try:
                self._tts_q.get_nowait()
            except asyncio.QueueEmpty:
                break
        if notify_interrupt:
            self._out_q.put_nowait({"serverContent": {"interrupted": True}})
        return gen

    async def text(self, text: str) -> None:
        gen = self._cancel_turn(notify_interrupt=False)
        self.messages.append({"role": "user", "content": text})
        self._trim_history()
        self._llm_task = asyncio.create_task(self._run_llm(gen))

    async def inject_being_update(self, text: str, *, trigger_reply: bool = False) -> None:
        if not trigger_reply:
            self.messages.append({"role": "user", "content": text})
            self.messages.append({"role": "assistant", "content": "收到，我已静默同步。"})
            self._trim_history()
            return
        gen = self._cancel_turn(notify_interrupt=False)
        self.messages.append({"role": "user", "content": text})
        self._trim_history()
        self._llm_task = asyncio.create_task(self._run_llm(gen))

    async def inject_task_event(self, event: Any, trigger_reply: bool = True) -> None:
        await self.inject_being_update(json.dumps(event, ensure_ascii=False), trigger_reply=trigger_reply)

    async def announce(self, event: Any) -> None:
        await self.inject_being_update(json.dumps(event, ensure_ascii=False), trigger_reply=True)

    async def tool_result(self, call: str, name: str, result: Any) -> None:
        self.messages.append(
            {
                "role": "tool",
                "tool_call_id": call,
                "name": name,
                "content": json.dumps(result, ensure_ascii=False, separators=(",", ":")),
            }
        )
        self._pending_tool_ids.discard(call)
        if not self._pending_tool_ids:
            gen = self._gen
            self._llm_task = asyncio.create_task(self._run_llm(gen))

    def _trim_history(self) -> None:
        # 保留 system + 初始 Being 上下文（前 3 条）+ 最近 36 条消息
        if len(self.messages) > 42:
            self.messages = self.messages[:3] + self.messages[-36:]

    async def _asr_loop(self) -> None:
        """监听豆包 ASR WebSocket：只消费 VAD 打断事件与最终语音转写。"""
        while not self._closed:
            if not self.asr_ws or self.asr_ws.closed:
                try:
                    self.asr_ws = await self._connect_asr()
                    if self.voice:
                        await self.asr_ws.send_json({"type": "input_audio_unmute.commit"})
                except Exception:
                    await asyncio.sleep(1.5)
                    continue
            try:
                async for frame in self.asr_ws:
                    if frame.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                        break
                    e = json.loads(frame.data)
                    t = e.get("type", "")
                    if t in ("input_audio_buffer.speech_started", "conversation.item.input_audio_transcription.started"):
                        if self.voice:
                            self._cancel_turn(notify_interrupt=True)
                    elif t == "conversation.item.input_audio_transcription.completed":
                        transcript = (e.get("transcript") or e.get("text") or "").strip()
                        if transcript and self.voice:
                            await self._out_q.put(
                                {"serverContent": {"inputTranscription": {"text": transcript}}}
                            )
                            gen = self._cancel_turn(notify_interrupt=False)
                            self.messages.append({"role": "user", "content": transcript})
                            self._trim_history()
                            self._llm_task = asyncio.create_task(self._run_llm(gen))
            except asyncio.CancelledError:
                return
            except Exception:
                await asyncio.sleep(1.0)

    async def _run_llm(self, gen: int) -> None:
        """调用百炼直连（默认）或 OpenRouter 流式对话，边吐字边按句切分送入豆包 TTS。"""
        llm_provider = os.getenv("CASCADE_LLM_PROVIDER", DEFAULT_CASCADE_PROVIDER).strip().lower() or "dashscope"
        if llm_provider == "openrouter":
            api_key = self.openrouter_key
            base_url = os.getenv("OPENROUTER_BASE_URL", OPENROUTER_URL).rstrip("/")
            model = os.getenv("OPENROUTER_MODEL", DEFAULT_OPENROUTER_MODEL).strip() or DEFAULT_OPENROUTER_MODEL
            payload: dict[str, Any] = {
                "model": model,
                "messages": self.messages,
                "stream": True,
                "reasoning": {"effort": "none", "exclude": True},
                "provider": {"sort": "latency"},
            }
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "http://127.0.0.1:8783",
                "X-Title": "Loom Desktop",
            }
        else:
            api_key = self.aliyun_key
            base_url = os.getenv("DASHSCOPE_BASE_URL", DASHSCOPE_URL).rstrip("/")
            model = os.getenv("DASHSCOPE_MODEL", DEFAULT_DASHSCOPE_MODEL).strip() or DEFAULT_DASHSCOPE_MODEL
            payload = {
                "model": model,
                "messages": self.messages,
                "stream": True,
                "enable_thinking": False,
            }
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }

        if self.tools:
            payload["tools"] = self.tools
            payload["tool_choice"] = "auto"

        full_text = ""
        sent_buf = ""
        first_sentence = True
        tool_calls_map: dict[int, dict[str, Any]] = {}

        try:
            async with self.http.post(
                f"{base_url}/chat/completions",
                headers=headers,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=90, sock_read=45),
            ) as resp:
                if resp.status >= 400:
                    err_txt = (await resp.text())[:300]
                    raise ValueError(f"LLM 请求失败（{llm_provider} HTTP {resp.status}）：{err_txt}")

                async for raw in resp.content:
                    if gen != self._gen or self._closed:
                        return
                    line = raw.decode("utf-8", errors="ignore").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if "error" in chunk:
                        raise ValueError(f"LLM 错误：{chunk['error']}")

                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}

                    # 1. 处理工具调用流
                    for tc in delta.get("tool_calls") or []:
                        idx = int(tc.get("index", 0))
                        entry = tool_calls_map.setdefault(
                            idx,
                            {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                        )
                        if tc.get("id"):
                            entry["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            entry["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            entry["function"]["arguments"] += fn["arguments"]

                    # 2. 处理正文流 -> 实时显示 + 极速切句喂豆包 TTS
                    piece = delta.get("content") or ""
                    if piece:
                        full_text += piece
                        sent_buf += piece
                        await self._out_q.put({"serverContent": {"outputTranscription": {"text": piece}}})

                        # 首句满 6 字遇任意标点立刻切出以极速开口；后续句按句末或 >=20 字遇逗号切出
                        should_flush = False
                        if _SENTENCE_END.search(sent_buf):
                            should_flush = True
                        elif first_sentence and len(sent_buf) >= 6 and _CLAUSE_END.search(sent_buf):
                            should_flush = True
                        elif len(sent_buf) >= 20 and _CLAUSE_END.search(sent_buf):
                            should_flush = True

                        if should_flush:
                            clean = _clean_for_tts(sent_buf)
                            sent_buf = ""
                            if clean and self.voice:
                                first_sentence = False
                                await self._tts_q.put((gen, clean))

            if gen != self._gen or self._closed:
                return

            # 冲刷残留句尾
            if sent_buf.strip():
                clean = _clean_for_tts(sent_buf)
                sent_buf = ""
                if clean and self.voice:
                    await self._tts_q.put((gen, clean))

            # 若产生了工具调用：写入 assistant tool_calls 消息并交由 gemini_live.py 执行
            if tool_calls_map:
                ordered = [tool_calls_map[i] for i in sorted(tool_calls_map)]
                assistant_msg: dict[str, Any] = {"role": "assistant", "tool_calls": ordered}
                if full_text:
                    assistant_msg["content"] = full_text
                self.messages.append(assistant_msg)
                calls = []
                self._pending_tool_ids = set()
                for tc in ordered:
                    cid = tc["id"] or f"call_{len(calls)}"
                    self._pending_tool_ids.add(cid)
                    raw_args = tc["function"].get("arguments") or "{}"
                    try:
                        parsed = json.loads(raw_args)
                    except json.JSONDecodeError:
                        parsed = {}
                    calls.append({"id": cid, "name": tc["function"]["name"], "args": parsed})
                await self._out_q.put({"toolCall": {"functionCalls": calls}})
                return

            if full_text:
                self.messages.append({"role": "assistant", "content": full_text})
                self._trim_history()

            # 通知 TTS 队列本轮结束（由 TTS 播完最后一句后再发 turnComplete）
            if self.voice:
                await self._tts_q.put((gen, None))
            else:
                await self._out_q.put({"serverContent": {"turnComplete": True}})

        except asyncio.CancelledError:
            return
        except Exception as exc:
            if gen == self._gen and not self._closed:
                await self._out_q.put(
                    {"serverContent": {"outputTranscription": {"text": f"（OpenRouter 调用出错：{exc}）"}, "turnComplete": True}}
                )

    async def _tts_loop(self) -> None:
        """串行消费句子队列，通过豆包持久 WebSocket 流式合成 24kHz PCM16。"""
        while not self._closed:
            try:
                gen, sentence = await self._tts_q.get()
            except asyncio.CancelledError:
                return
            if gen != self._gen:
                continue
            if sentence is None:
                if gen == self._gen:
                    await self._out_q.put({"serverContent": {"turnComplete": True}})
                continue

            try:
                await self._synthesize_sentence(gen, sentence)
            except asyncio.CancelledError:
                return
            except Exception:
                # 若豆包 TTS 偶发断连，自动重连一次重试
                try:
                    if self.tts_ws and not self.tts_ws.closed:
                        await self.tts_ws.close()
                    self.tts_ws = await self._connect_tts()
                    if gen == self._gen:
                        await self._synthesize_sentence(gen, sentence)
                except Exception:
                    pass

    async def _synthesize_sentence(self, gen: int, sentence: str) -> None:
        async with self._tts_lock:
            if not self.tts_ws or self.tts_ws.closed:
                self.tts_ws = await self._connect_tts()
            await self.tts_ws.send_json({"type": "speech_text_buffer.commit", "text": sentence})
            async with asyncio.timeout(35):
                while True:
                    frame = await self.tts_ws.receive()
                    if frame.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                        raise ConnectionError("豆包 TTS 连接已关闭")
                    e = json.loads(frame.data)
                    t = e.get("type", "")
                    if t == "response.output_audio.delta":
                        if gen == self._gen and not self._closed:
                            await self._out_q.put(
                                {
                                    "serverContent": {
                                        "modelTurn": {
                                            "parts": [
                                                {
                                                    "inlineData": {
                                                        "mimeType": "audio/pcm;rate=24000",
                                                        "data": e["delta"],
                                                    }
                                                }
                                            ]
                                        }
                                    }
                                }
                            )
                    elif t == "response.output_audio.done":
                        return
                    elif t == "error":
                        raise ValueError(f"豆包 TTS 错误：{e}")

    async def events(self):
        while True:
            item = await self._out_q.get()
            if item is None:
                break
            yield item


@asynccontextmanager
async def connect_cascade_peer(
    http: aiohttp.ClientSession,
    aliyun_key: str,
    openrouter_key: str,
    being_token: str,
):
    llm_provider = os.getenv("CASCADE_LLM_PROVIDER", DEFAULT_CASCADE_PROVIDER).strip().lower() or "dashscope"
    if llm_provider == "openrouter" and not openrouter_key:
        raise ValueError("缺少 OpenRouter API Key（请放到 credentials/openrouter.key 或在设置中填写）")
    if llm_provider != "openrouter" and not aliyun_key:
        raise ValueError("缺少阿里云百炼 API Key（credentials/aliyun.key）")
    if not being_token:
        raise ValueError("缺少 Being Token（豆包 ASR/TTS 需要 Being Token 鉴权）")
    doubao_url = os.getenv("DOUBAO_REALTIME_URL", DOUBAO_URL)
    peer = CascadePeer(http, aliyun_key, openrouter_key, being_token, doubao_url)
    await peer.start()
    try:
        yield peer
    finally:
        await peer.close()
