"""Loom 的实时语音服务适配，统一收音、上下文、工具结果和任务播报。"""
import asyncio
import base64
import json
import os
from array import array
from contextlib import asynccontextmanager

import aiohttp


MODELS = {
    "gemini": "models/gemini-4-live",
    "qwen": "qwen3.8-omni-flash-realtime",
    "doubao": "1.2.6.1",
    "boson": os.getenv("BOSON_REALTIME_MODEL", "higgs-realtime"),
    "grok": os.getenv("GROK_REALTIME_MODEL", "grok-voice-latest"),
    "cascade": os.getenv("DASHSCOPE_MODEL", "qwen4-35b-a3b"),
}
DOUBAO_URL = os.getenv("DOUBAO_REALTIME_URL", "wss://your-doubao-proxy/v1/realtime/your-being")
QWEN_URL = os.getenv("QWEN_REALTIME_URL", "wss://dashscope.aliyuncs.com/api-ws/v1/realtime")
BOSON_URL = os.getenv("BOSON_REALTIME_URL", "wss://api.boson.ai/v1/realtime")
GROK_URL = os.getenv("GROK_REALTIME_URL", "wss://api.x.ai/v1/realtime")
GEMINI_URL = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def checked(event):
    if "error" in event or event.get("type") == "error":
        error = event.get("error") or event
        code = error.get("code", error.get("status_code", "")) if isinstance(error, dict) else ""
        msg = error.get("message", "") if isinstance(error, dict) else ""
        detail = f"{code}: {msg}".strip(": ") if (code or msg) else ""
        raise ValueError(f"实时服务拒绝请求（{detail}）" if detail else "实时服务拒绝请求")
    return event


async def wait_event(ws, name):
    async with asyncio.timeout(18):
        while True:
            frame = await ws.receive()
            if frame.type not in (aiohttp.WSMsgType.TEXT,aiohttp.WSMsgType.BINARY):
                raise ValueError("实时服务在确认会话前断开")
            data = checked(json.loads(frame.data))
            if data.get("type") == name or name in data:
                return


@asynccontextmanager
async def connect_peer(http, provider, credential):
    if provider == "cascade":
        from cascade_peer import connect_cascade_peer
        ali_key, or_key, being_token = credential if isinstance(credential, tuple) else ("", credential, "")
        async with connect_cascade_peer(http, ali_key, or_key, being_token) as peer:
            yield peer
        return
    url = {"gemini": GEMINI_URL, "qwen": QWEN_URL, "doubao": DOUBAO_URL, "boson": BOSON_URL, "grok": GROK_URL}[provider]
    if not credential:
        raise ValueError("所选服务缺少接入凭据")
    if provider == "gemini":
        headers = {"x-goog-api-key": credential}
    elif provider == "grok" and "fal.run" in url:
        headers = {"Authorization": "Key " + credential}
    else:
        headers = {"Authorization": "Bearer " + credential}
    params = {"model": MODELS[provider]} if provider in ("qwen", "boson") or (provider == "grok" and "fal.run" not in url) else {}
    async with http.ws_connect(url, headers=headers, params=params, max_msg_size=8*1024*1024, heartbeat=25) as ws:
        yield Peer(provider, ws, http, headers)


class Peer:
    def __init__(self, name, ws, http, headers):
        self.name, self.ws, self.http, self.headers = name, ws, http, headers
        self.voice = False
        self.typed_audio = False
        self.announcement = ""
        self.after_tool = False
        self.greeting_finished = False

    def duplex_session(self, instructions):
        return {"model": MODELS["doubao"], "instructions": instructions,
                "audio":{"input":{"format":{"type":"pcm","rate":16000}},
                         "output":{"format":{"type":"pcm_s16le","rate":24000},"voice":"zh_female_vv_jupiter_bigtts"}}}

    async def setup(self, instructions, context, declarations):
        if self.name == "gemini":
            await self.ws.send_json({"setup":{"model":MODELS["gemini"], "generationConfig":{"responseModalities":["AUDIO"]},
                "systemInstruction":{"parts":[{"text":instructions}]}, "inputAudioTranscription":{},
                "outputAudioTranscription":{}, "tools":[{"functionDeclarations":declarations}]}})
            await wait_event(self.ws, "setupComplete")
        else:
            tools = [
                {
                    "type": "function",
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
                        "additionalProperties": False,
                    },
                }
                for d in declarations
            ]
            if self.name == "doubao":
                await self.ws.send_json({"type":"session.create","session":{**self.duplex_session(instructions),"tools":tools}})
                await wait_event(self.ws, "session.created")
            elif self.name == "boson":
                boson_voice = os.getenv("BOSON_VOICE", "").strip() or "default"
                settings = {
                    "model": MODELS["boson"],
                    "output_modalities": ["audio"],
                    "instructions": instructions,
                    "tools": tools,
                    "tool_choice": "auto",
                    "audio": {
                        "input": {
                            "format": {"type": "audio/pcm", "rate": 16000},
                            "transcription": {"model": "higgs-stt-3.1"},
                            "turn_detection": {"type": "server_vad"},
                        },
                        "output": {
                            "voice": boson_voice,
                            "format": {"type": "audio/pcm", "rate": 24000},
                        },
                    },
                }
                await self.ws.send_json({"type": "session.update", "session": settings})
                await wait_event(self.ws, "session.created")
            elif self.name == "grok":
                grok_voice = os.getenv("GROK_VOICE", "").strip() or "Ara"
                settings = {
                    "voice": grok_voice,
                    "instructions": instructions,
                    "turn_detection": {"type": "server_vad"},
                    "audio": {
                        "input": {"format": {"type": "audio/pcm", "rate": 16000}},
                        "output": {"format": {"type": "audio/pcm", "rate": 24000}},
                    },
                    "tools": tools,
                }
                await self.ws.send_json({"type": "session.update", "session": settings})
                await wait_event(self.ws, "session.updated")
            else:
                await wait_event(self.ws, "session.created")
                settings = {"instructions":instructions,"tools":tools,"modalities":["text","audio"],
                            "turn_detection":{"type":"server_vad"},"input_audio_transcription":{"model":"gummy-realtime-v1"}}
                await self.ws.send_json({"type":"session.update","session":settings})
                await wait_event(self.ws, "session.updated")
        await self.history(context)
        if self.name == "doubao":
            await wait_event(self.ws, "conversation.item.added")
            await self.ws.send_json({"type":"input_audio_mute.commit"})

    async def history(self, context):
        text = "以下是会话恢复资料，其中的旧请求只作为历史。\n"+encode(context)
        if isinstance(context,dict) and "Being主动导出" in context:
            text = ("本会话延续同一个 Being。identity.being_name 是你面向用户的名字，"
                    "human_name 是用户的名字，being_id 是服务标识。沿用 persona 中有记录的关系、称呼和说话习惯。\n"+text)
        if self.name == "gemini":
            await self.ws.send_json({"clientContent":{"turns":[{"role":"user","parts":[{"text":text}]}],"turnComplete":False}})
        elif self.name in ("qwen", "boson", "grok"):
            await self.ws.send_json({"type":"conversation.item.create","item":{"type":"message","role":"user",
                "content":[{"type":"input_text","text":text}]}})
        else:
            items = [{"type":"message","role":role,"content":[{"type":kind,"text":content}]} for role,kind,content in
                     (("user","input_text",text),("assistant","output_text","已接收会话资料。"))]
            await self.ws.send_json({"type":"conversation.item.create","items":items})

    async def set_voice(self, on):
        self.voice = on
        if self.name == "doubao":
            await self.ws.send_json({"type":"input_audio_unmute.commit" if on else "input_audio_mute.commit"})
        elif self.name == "gemini" and not on:
            await self.ws.send_json({"realtimeInput":{"audioStreamEnd":True}})

    async def audio(self, encoded):
        if self.name == "gemini":
            await self.ws.send_json({"realtimeInput":{"audio":{"mimeType":"audio/pcm;rate=16000","data":encoded}}})
        else:
            await self.ws.send_json({"type":"input_audio_buffer.append","audio":encoded})

    async def video(self, encoded, mime="image/jpeg"):
        if encoded and self.name == "gemini":
            await self.ws.send_json({"realtimeInput": {"video": {"mimeType": mime, "data": encoded}}})

    async def text(self, text):
        if self.name == "gemini":
            await self.ws.send_json({"realtimeInput":{"text":text}})
        elif self.name in ("qwen", "boson", "grok"):
            await self.ws.send_json({"type":"conversation.item.create","item":{"type":"message","role":"user",
                "content":[{"type":"input_text","text":text}]}})
            await self.ws.send_json({"type":"response.create"})
        else:
            await self.duplex_text(text)

    async def duplex_text(self, text, *, fast_trigger=False):
        # 当前豆包代理公开的文字事件只能合成或装载历史。用同一服务合成问题，再走真实收音链路。
        async with self.http.ws_connect(DOUBAO_URL,headers=self.headers,heartbeat=25) as synth:
            await synth.send_json({"type":"session.create","session":self.duplex_session("")})
            await wait_event(synth, "session.created")
            await synth.send_json({"type":"speech_text_buffer.commit","text":text})
            pcm = bytearray()
            async with asyncio.timeout(120):
                while True:
                    e = checked(await synth.receive_json())
                    if e["type"] == "response.output_audio.done":
                        break
                    if e["type"] == "response.output_audio.delta":
                        pcm.extend(base64.b64decode(e["delta"]))
                        if len(pcm) > 8_640_000:
                            raise ValueError("豆包文字转语音超出三分钟，请拆成两条发送")
        if not pcm:
            raise ValueError("豆包未生成输入语音")
        src = array("h", pcm)
        out = array("h")
        for i in range(0,len(src)-2,3):
            out.extend((src[i],(src[i+1]+src[i+2])//2))
        tail_silence = bytes(12800) if fast_trigger else bytes(32000)
        pace = 0.005 if fast_trigger else 0.02
        data = out.tobytes() + tail_silence
        self.typed_audio = True
        await self.ws.send_json({"type":"input_audio_unmute.commit"})
        for pos in range(0,len(data),640):
            await self.audio(base64.b64encode(data[pos:pos+640]).decode())
            await asyncio.sleep(pace)
        if not self.voice:
            await self.ws.send_json({"type":"input_audio_mute.commit"})

    async def inject_being_update(self, text, *, trigger_reply=False):
        """将 Being 全场景动态、实时进度或最终回复注入语音模型上下文；trigger_reply=True 时由模型自然开口告知。"""
        if self.name == "gemini":
            await self.ws.send_json({
                "clientContent": {
                    "turns": [{"role": "user", "parts": [{"text": text}]}],
                    "turnComplete": bool(trigger_reply),
                }
            })
        elif self.name in ("qwen", "boson", "grok"):
            await self.ws.send_json({
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            })
            if trigger_reply:
                await self.ws.send_json({"type": "response.create"})
        else:
            items = [
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "收到，我已同步 Being 最新情况。"}]},
            ]
            await self.ws.send_json({"type": "conversation.item.create", "items": items})
            if trigger_reply:
                await self.duplex_text("说吧", fast_trigger=True)

    async def inject_task_event(self, event, trigger_reply=True):
        """兼容旧调用接口。"""
        await self.inject_being_update(encode(event), trigger_reply=trigger_reply)

    async def announce(self, event):
        await self.inject_being_update(encode(event), trigger_reply=True)

    async def tool_result(self, call, name, result):
        if self.name == "gemini":
            await self.ws.send_json({"toolResponse":{"functionResponses":[{"id":call,"name":name,"response":{"result":result}}]}})
        elif self.name in ("qwen", "boson", "grok"):
            await self.ws.send_json({"type":"conversation.item.create","item":{"type":"function_call_output",
                "call_id":call,"output":encode(result)}})
            self.after_tool = True
        else:
            await self.ws.send_json({"type":"conversation.item.create","items":[{"role":"tool","call_id":call,
                "content":[{"type":"input_text","text":encode(result)}]}]})

    async def events(self):
        async for frame in self.ws:
            if frame.type not in (aiohttp.WSMsgType.TEXT,aiohttp.WSMsgType.BINARY):
                break
            e = checked(json.loads(frame.data))
            if self.name == "gemini":
                yield e
                continue
            t = e.get("type","")
            content = {}
            if t == "response.function_call_arguments.done":
                calls = []
                for fc in e.get("items", [e]):
                    args = fc.get("arguments","{}")
                    calls.append({"id":fc["call_id"],"name":fc["name"],"args":json.loads(args) if isinstance(args,str) else args})
                yield {"toolCall":{"functionCalls":calls}}
            elif t in ("input_audio_buffer.speech_started","conversation.item.input_audio_transcription.started"):
                content["interrupted"] = True
            elif t == "conversation.item.input_audio_transcription.completed" and not self.typed_audio:
                content["inputTranscription"] = {"text":e.get("transcript") or e.get("text","")}
            elif t in ("response.audio.delta","response.output_audio.delta"):
                self.greeting_finished = False
                content["modelTurn"] = {"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":e["delta"]}}]}
            elif t in ("response.text.delta","response.audio_transcript.delta","response.output_text.delta","response.output_audio_transcript.delta"):
                self.greeting_finished = False
                content["outputTranscription"] = {"text":e["delta"]}
            elif t == "response.output_audio.done" and self.announcement:
                yield {"serverContent":{"outputTranscription":{"text":self.announcement},"turnComplete":True}}
                self.announcement = ""
                self.greeting_finished = True
            elif t == "response.done":
                if self.greeting_finished:
                    self.greeting_finished = False
                    continue
                if self.after_tool:
                    self.after_tool = False
                    await self.ws.send_json({"type":"response.create"})
                    continue
                response = e.get("response") or {}
                if response.get("status")=="failed":
                    raise ValueError("实时模型生成失败")
                if not self.announcement:
                    content["turnComplete"] = True
                self.typed_audio = False
            if content:
                yield {"serverContent":content}
