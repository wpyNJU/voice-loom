# Voice Loom

**一个 Being，两种模型。** 前台用低延迟语音模型听你说话、当场回应，后台用擅长推理的大模型（thinking 模型）深入思考、写入记忆和执行任务。两者都是 Being。Voice Loom 解决的是分工之后的两个问题：怎么让两边记得同一件事？什么时候应该让后台接手，而前台仍然知道事情做到了哪一步？

假设你在通话里说：「以后开会首选 204，帮我订今天下午的会议室。」前台要听出这是两个需求：记住一个长期偏好，完成一次预订。它可以马上接话，但不能把「听懂了」说成「订好了」。后台执行期间，你仍然能交谈或追问进度；拿到真实结果后，前台再告诉你订到了哪间。这个例子说明分工，不代表本仓库自带日历工具；实际能做什么取决于接入的 Being。

## 设计思想与当前实现

### 1. 共享记忆：模型的上下文各自独立，用户不用讲两遍

**后台 → 前台。** 建立语音会话时，Loom 把 Being 的身份、状态、近期历史、跨场景动态和前台最近的对话一起交给语音模型。通话中又有新进展，就继续补进前台上下文。因此从文字切到语音，不必从自我介绍开始。

**前台 → 后台。** 语音里说过的话不能只留在这一通电话。当前实现会在一轮结束时检查未同步量：默认达到 40 条消息或 20,000 字符，且距上次自动触发至少 300 秒，就按批写回。关闭语音或明确要求同步也能触发。每批最多 24 条，保留原文和说话人，并标明「只作为背景」，以免把引用过的指令再执行一次。

这里的共享是**主动交换上下文**，不是两份模型记忆天然一致。当前传的是对话原文，不是模型压缩后的摘要；在后台历史中查到这一批，只代表已送达。像「以后首选 204」这样的长期记忆写入，是另一个需要后台执行的请求。[同步实现](server_code/gemini_live.py#L228-L286) · [会话上下文](server_code/gemini_live.py#L338-L355)

### 2. 前台判断、后台执行：进展随时可问，不必事事插播

- **什么时候自己答？** 闲聊、一般解释、已有上下文明确涵盖的问题，前台直接回答。需要复杂推理、查原始记录、写长期记忆或实际操作时，前台调用 `query_being`，通过 `POST /api/chat/stream` 把完整需求交给后台，同时接收流式输出。[前台路由规则](server_code/gemini_live.py#L24-L37)
- **怎么知道后台在做什么？** 当前请求沿同一条 SSE 流接收进展；监视器用 `GET /api/history` 增量补历史，没有本地直连查询时还用 `GET /api/stream/active` 探测其他活跃流。前台因此可以根据已收到的事件回答「查到哪了」，不必等最终答案，也不需要猜。[监视器](being_monitor.py#L280-L390)
- **什么时候开口？** 工具进展、正文片段和其他场景的新消息默认静默进入上下文；当前请求完成或出错，等用户说完、前台空闲再主动告知。目标是尽快知情，不是逐条朗读，也不是承诺零延迟。打断播报只影响对话，明确要求停止后台执行才取消工作。[播报逻辑](server_code/gemini_live.py#L629-L682)

本仓库提供语音桌面、上下文同步和后台连接，不包含 Being 服务或模型权重。麦克风和可选的数字人是交互入口，不改变上述分工。

## 先跑起本地桌面

需要 Git、Python **3.11 或更新版本**（实时连接用到 `asyncio.timeout`）和浏览器。前端是静态 HTML、CSS 和 JavaScript，不需要 Node.js 构建。先启动页面，再配置要用的服务；不必一次申请所有厂商的密钥。

```sh
git clone https://github.com/wpyNJU/voice-loom.git
cd voice-loom
```

**macOS / Linux**（确认 `python3 --version` 至少为 3.11）：

```sh
python3 -m venv venv
./venv/bin/python -m pip install aiohttp cryptography
cp .env.example .env
bash start_desktop.sh
```

**Windows / PowerShell**（已安装 Python 3.11；如使用更新版本，请替换版本号）：

```powershell
py -3.11 -m venv venv
.\venv\Scripts\python.exe -m pip install aiohttp cryptography
Copy-Item .env.example .env
.\venv\Scripts\python.exe desktop_server.py
```

首次安装时复制 `.env` 即可，升级时不要覆盖已有配置。打开 **<http://127.0.0.1:8783/>**，应看到 **Loom Desktop**、实时模型选择框和左侧的「上下文检视」。访问 <http://127.0.0.1:8783/health>，预期返回 `{"ok": true, "mode": "desktop"}`。这只表示本地服务已启动，不表示 Being、语音模型或数字人已经连通。

## 接通第一次通话

1. **连接自己的 Being。** 在 `.env` 中设置 `BEING_BASE_URL`（包含 Being 路径的服务地址）、`BEING_TOKEN` 和 `LOOM_ACCOUNT`。模板里的 `your-hearth-host/your-being` 是占位符。Token 也可以在页面右上角的「配置与密钥」中填写；含 token 的完整链接同样是凭证，不要分享。
2. **选一个语音服务。** 按下表配置其中一行，重启 `desktop_server.py`，在「实时模型」中选对应项。不使用的服务可以留空。
3. **试一次往返。** 点击「语音通话」，允许浏览器使用麦克风，说一句短问候。听到回复后，再让它查询一条你有权访问的历史记录；通过「全会话流」和回复内容分别检查语音连接与后台查询。

| 想用的功能 | 需要配置什么 |
| --- | --- |
| Gemini 4 Live | `GEMINI_API_KEY`，或 `credentials/gemini.key` |
| Qwen3.8 Omni Flash | `ALIYUN_API_KEY`，或 `credentials/aliyun.key`；端点由 `QWEN_REALTIME_URL` 指定 |
| 豆包 Seeduplex | 可用的兼容代理 `DOUBAO_REALTIME_URL` 及其接入凭据；模板中的代理地址不是可用服务 |
| Vidu S3 数字人（可选） | 在语音服务之外配置 `VIDU_API_KEY`、对应区域的 `VIDU_HOST` 和形象图片；也可以从「配置与密钥」选择本地图，音色 `VIDU_VOICE` 可选 |

完整变量见 [`.env.example`](.env.example)。通话使用外部服务，需有对应模型或产品的访问权限，可能产生费用。

## 通话时能看到什么

- **会话与上下文：** 左侧可在「全会话流」「身份设定」「Being 历史」「完整上下文」之间切换，按关键词筛选。查某项工作的进度时看会话流；想知道语音助手拿到了哪些背景时看上下文。
- **打断与停止：** 不想继续听当前回答时可以打断播报。如果要取消正在执行的后台工作，请明确说「停止后台任务」。停止听它说话和停止 Being 执行是两件事。
- **数字人视频：** 选好实时模型和形象后，点击「视频通话 · Vidu」。语音模型生成回答，Vidu 组件接收音频、字幕和打断信号并渲染画面，浏览器通过阿里云 RTC 播放。只需要语音时，不必启用 Vidu。

## 代码从哪里读

| 入口 | 用途 |
| --- | --- |
| [`desktop_server.py`](desktop_server.py)、[`web/`](web/) | 本地 HTTP 服务、配置、浏览器界面与音视频控件 |
| [`being_monitor.py`](being_monitor.py) | 增量获取 Being 历史，监听活动状态，提交查询并消费流式结果 |
| [`server_code/gemini_live.py`](server_code/gemini_live.py)、[`realtime_peers.py`](server_code/realtime_peers.py) | 通话上下文、后台工具调用，以及 Gemini、Qwen、豆包三种实时协议的适配 |
| [`vidu_bridge.py`](vidu_bridge.py) | 把模型输出的 24 kHz 单声道 PCM、字幕和打断事件转给 Vidu |
| [`server_code/server.py`](server_code/server.py) | 独立的移动网页服务入口，包含受信设备和 TLS 逻辑；启动本地桌面不用单独运行它 |

## 常见问题

- **启动脚本找不到 Python：** `start_desktop.sh` 固定使用仓库里的 `venv/bin/python`。如果虚拟环境叫 `.venv`，请用该环境的 Python 直接运行 `desktop_server.py`。
- **页面能开，但没有 Being 历史：** 先核对 `BEING_BASE_URL` 的路径和 Token 是否对应同一个 Being，再刷新「上下文检视」。换语音模型不会修复 Being 连接。
- **能看历史，但不能通话：** 检查浏览器麦克风权限、当前所选模型的凭据，以及本机到对应 WebSocket 端点的连接。若只有数字人没有画面，再检查 Vidu 区域、头像和页面里的「信令日志」。

**隐私与部署：** 桌面服务默认只监听 `127.0.0.1`，建议保持这个设置，不直接暴露到公网。本地启动并不等于数据不出机：语音和会话上下文会发往所选模型，启用数字人还涉及 Vidu 和 RTC 服务。不要提交 `.env`、`credentials/`、`state/`，也不要公开含身份记录、通话内容或凭证的导出文件与日志。
