# Voice Loom · 全双工 Computer Use

在 macOS 上，Voice Loom 可以一边看屏幕、操作键鼠，一边听你修改指令。比如先说「打开备忘录，列出周末采购清单」，写到一半再说「只留早餐食材」。你可以在同一个页面查看它理解的目标、执行过的动作和慢脑给出的下一步建议。

[部署与网关协议](docs/computer-use.md) · [控制页面源码](skydive/web/cu-demo.html) · [普通语音通话](#接通第一次通话) · [Electron 悬浮窗](#electron-桌面悬浮窗设计macos)

## 快速启动 Computer Use

需要 **macOS、Python 3.11+ 和 Xcode Command Line Tools**。默认选中的自部署模式需要另行提供兼容的推理网关。想先看页面，可以保留默认配置，桌面控制此时处于关闭状态。

```bash
git clone -b feature/full-duplex-computer-use https://github.com/wpyNJU/voice-loom.git
cd voice-loom
python3 -m venv venv
./venv/bin/python -m pip install aiohttp cryptography
cp -n .env.example .env
```

编辑 `.env`，按需要选择服务。修改配置后重启桌面服务。

| 要使用的功能 | 需要配置的内容 |
| --- | --- |
| 允许操作桌面 | 设置 `COMPUTER_USE_ENABLED=1`，给启动程序授予 macOS 辅助功能和屏幕录制权限 |
| 自部署全双工快脑 | 填入 `SELF_CUA_WS_URL`，网关要求鉴权时再填 `SELF_CUA_API_KEY` |
| 直接使用云端快脑 | 页面选择 Gemini Live 或 DeepSeek，分别配置 `GEMINI_API_KEY` 或 `OPENROUTER_API_KEY` |
| 慢脑规划、语音意图和场景判断 | 为兼容的视觉模型配置 `ALIYUN_API_KEY`、`OPENAI_API_KEY` 或 `DACALL_API_KEY` 之一 |
| 持续语音插话 | 配置 `BEING_TOKEN` 和 `DOUBAO_REALTIME_URL`，并允许麦克风访问。纯文字任务可跳过 |

```bash
bash start_desktop.sh
```

打开 **[本机控制页](http://127.0.0.1:8783/cu-demo)**，也可以从桌面首页点击 **Computer Use**。首次启用会编译原生组件。

> 屏幕画面和任务内容会发送到所选模型服务，开启语音后音频会发送到语音服务。请只连接可信服务，先关闭敏感窗口。任务记录保存在本机 `state/cu_tasks/`。

### 第一次试用

1. 打开一个空白文本窗口，给任务设置较小的步数上限，输入「在当前窗口写三行早餐清单」，点击「开始执行」。
2. 执行中在「插话纠偏」输入「改成两人份」，或开启「持续语音插话」直接说出修改要求。持续语音也可以从空闲状态直接发起任务，无需预填总目标。
3. 查看执行记录，核对屏幕上的实际结果。需要接管时按 **Esc** 或点击「紧急停止」。如果持续语音仍在待命，单独关闭监听。

## 快脑和慢脑如何协作

[Skydive 模块](skydive/) 同时支持一键命令和持续语音。一键全双工命令由慢脑验收。快脑报告完成后，慢脑结合最新截图和操作记录决定通过、补做或交还用户。验收超时不会判为成功。

以下以自部署全双工模式为例。屏幕帧持续发送，慢脑在后台判断目标和进度，快脑根据最新画面选择具体动作。

| 组件 | 负责什么 |
| --- | --- |
| [语音与页面入口](skydive/cu_demo.py) | 接收文字和语音转写。新语音会话从空目标开始，结合近期对话和当前截图解析指令，允许后续修改长期目标 |
| [慢脑](skydive/cu_supervisor.py) | 判断当前阶段、完成条件和场景，遇到重复操作或画面无变化时提出新策略 |
| [快脑上下文](skydive/cu_state.py) | 组装当前版本的目标、完成条件、当前阶段、下一步和预期变化，再附上最近 2 条注意事项与当前任务最近 4 步的动作和结果 |
| [全双工引擎](skydive/cu_duplex.py) | 通过 WebSocket 发送任务上下文和屏幕帧，接收动作并反馈结果。用户改口后，丢弃带有旧目标版本的动作 |
| [本地执行器](skydive/computer_use.py) | 调用 macOS 原生组件采集屏幕、定位控件、执行键鼠动作并显示状态 |

快脑不会收到所有历史任务的完整记录。举例来说，点击「保存」后，执行器能确认点击已发出。即使下一帧出现变化，也可能只是弹出了文件名对话框。此时仍需对照完成条件，确认文件确实保存成功。

### 如何恢复任务

自部署全双工模式下，遇到登录等需要人工处理的步骤，系统会关闭旧的快脑连接。处理完后点击「我处理好了，继续执行」，系统将根据原目标、进度、资料、草稿和新截图恢复。可在任务 JSON 的 `handoff_log` 中核对接管、重连、首帧和回复。

- 同一网关最近 12 条记录中，24 小时内停止或失败、且有资料、草稿或已完成子目标的同一任务，可通过再次输入相同目标续跑。明确说「从头开始」会新建任务。
- 对「继续」「接着」等改写请求，慢脑只比较最近一条候选任务的目标和当前指令。模型不可用或无法确认时不自动继承。旧版记录可从「最近任务」手动选择「断点续跑」。
- 最近一个任务的模型输入图片保存在本机 `state/cu_tasks/latest_inputs/<任务 ID>/`。同一张图片只存一份，`index.jsonl` 按时间记录使用情况。新任务启动时会清理前一个任务的图片，文字记录单独保留。截图可能包含敏感信息，请勿共享整个 state 目录。

### 游戏模式何时接管键盘

[场景判断与按键控制](skydive/game_control.py) 会区分实际游玩、菜单、加载、暂停、广告、结算和桌面。慢脑根据画面判断能否实时操作，并结合当前任务识别操作规则。

- **进入**时，慢脑需识别到正在游玩。置信度达到 0.88 且给出画面依据时可立即切换。较弱的判断需要在 5 秒内再次得到同方向确认，低于 0.60 的结果会被忽略。
- **退出**时，看到菜单、暂停或结算等画面会触发退出判断。加载画面需要二次确认。自部署模式在等待退出确认时先松开按键，避免继续踩油门或误操作菜单。
- **排查延迟**时，可在本地任务 JSON 的 `scene_log` 查看场景、置信度、画面依据、耗时和切换结果。游戏场景判断和备用模型共用 10 秒，超过时限或乱序的判断会被丢弃。加载时快脑最多暂停 3 秒。
- **推流和按键**在游戏模式下以 8 FPS 为目标，采集回退时保持同一裁剪区域并重试原生采集。所有游戏使用统一按键协议。单次按住最长 3 秒，重复按下可续时，等待观察不松键也不续时。

### 运行回归测试

```bash
PYTHONPATH=skydive:server_code ./venv/bin/python -m unittest discover -s skydive/tests -v
```

测试覆盖 [语音上下文](skydive/tests/test_voice_context.py)、[游戏控制](skydive/tests/test_game_control.py) 和 [页面访问限制](skydive/tests/test_cu_demo.py)。测试使用模拟输入，真实录屏、麦克风和模型连接需要在本机验证。

---

## Voice Loom 语音桌面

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

### 3. 为什么不用中间 Gateway 维护任务

用户交代的往往不是一张边界清楚的任务单。Being 可以把同一句要求拆给多个子代理，也可能在当前回复结束后才返回异步结果；用户又会中途补充、改口或追问。此时，子代理 ID、一次请求 ID 都不能自然代表「用户交代的整件事」。如果中间层另建任务树、关联规则和完成状态，就会形成前台理解、中间层记录、Being 实际执行三份需要不断对齐的事实。

因此 Voice Loom 的目标是**让前台模型更像一个真人秘书一样操作后台 Being**，而不是让本地中间层接管任务：前台理解要办什么，把完整要求交给 Being，持续观察它的回复流、工具活动、历史与回调，再像人一样决定回复用户、补充要求、继续追问或请求停止。多个子代理怎么分工、哪项工作受改口影响，由 Being 结合自己的执行上下文处理；前台不通过一个本地总任务 ID 推断整件事已经完成。

本地运行时的职责可以概括为：**让前台始终能看见后台，并且能继续操作后台。** 判断放在前台，执行留在 Being。

**不采用任务型 Gateway，不等于删除本地程序。** 音频协议适配、请求转发、事件接收、断线恢复和适时唤醒前台仍需本地运行时承担。它保存原始事件和读取位置，在模型没有被调用时继续接收后台消息；但不替前台定义任务边界，不替 Being 管理子代理，也不把某个子代理结束等同于用户的要求全部完成。请求 ID 只用于防止同一次输入被网络重试重复提交。

前台模型可以按自己的理解记便签，例如「群邀请已发，房间仍待确认」。这是帮助持续对话的辅助手段，不是后台事实源；后台证据仍是回复流、活动状态、历史和回调。当前仓库通过 `being_monitor.py` 与 Being 的接口实现其中一部分观测和转交能力；长时间离线的完整补收、任意异步回调的可靠关联，不应仅凭这份设计说明视为已经实现。

本仓库提供语音桌面、上下文同步和后台连接，不包含 Being 服务或模型权重。麦克风和可选的数字人是交互入口，不改变上述分工。

## 先跑起本地桌面

需要 Git、Python **3.11 或更新版本**（实时连接用到 `asyncio.timeout`）和浏览器。前端是静态 HTML、CSS 和 JavaScript，不需要 Node.js 构建。先启动页面，再配置要用的服务；不必一次申请所有厂商的密钥。

```sh
git clone -b feature/full-duplex-computer-use https://github.com/wpyNJU/voice-loom.git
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
2. **选一个实时语音模式。** 按下表配置其中一行，重启 `desktop_server.py`，在「实时模型」中选对应项。不使用的服务可以留空。
3. **试一次往返。** 点击「语音通话」（或「视频通话」），允许使用麦克风，说一句短问候。听到回复后，再让它查询一条你有权访问的历史记录；通过「全会话流」和回复内容分别检查语音连接与后台查询。

| 实时语音模式 / 功能 | 说明 | 需要配置什么 |
| --- | --- | --- |
| Gemini 4 Live | 原生端到端多模态语音（默认） | `GEMINI_API_KEY`，或 `credentials/gemini.key` |
| Qwen3.8 Omni Flash | 阿里云百炼实时全模态语音 | `ALIYUN_API_KEY`，或 `credentials/aliyun.key`；端点 `QWEN_REALTIME_URL` |
| 豆包 Seeduplex | 豆包端到端实时语音 | 兼容代理 `DOUBAO_REALTIME_URL` 及对应接入凭据；模板地址仅为占位符 |
| Boson Higgs | Boson Realtime 语音 | `BOSON_API_KEY`（或 `credentials/boson.key`），可选 `BOSON_REALTIME_URL` / `BOSON_REALTIME_MODEL` / `BOSON_VOICE` |
| Grok Voice (xAI) | xAI Realtime 语音 | `XAI_API_KEY` / `GROK_API_KEY`（或 `credentials/xai.key`），可选 `GROK_REALTIME_URL` / `GROK_REALTIME_MODEL` / `GROK_VOICE` |
| 标准级联管线（Cascade） | 豆包 VAD/ASR + 流式 LLM + 豆包 24 kHz TTS | `CASCADE_LLM_PROVIDER`（`dashscope` 或 `openrouter`）、`ALIYUN_API_KEY` + `DASHSCOPE_MODEL`（默认 `qwen4-35b-a3b`）或 `OPENROUTER_API_KEY` + `OPENROUTER_MODEL`、`DOUBAO_REALTIME_URL`、`DOUBAO_TTS_VOICE` |
| Vidu S3 数字人（可选） | 实时数字人视频通话与虚拟摄像头画布 | 在语音服务之外配置 `VIDU_API_KEY`、`VIDU_HOST` 和形象图片（支持在「配置与密钥」上传本地图），`VIDU_VOICE` 可选 |

完整变量见 [`.env.example`](.env.example)。通话使用外部服务，需有对应模型或产品的访问权限，可能产生费用。

## 通话时能看到什么

- **会话与上下文：** 左侧可在「全会话流」「身份设定」「Being 历史」「完整上下文」之间切换，按关键词筛选。查某项工作的进度时看会话流；想知道语音助手拿到了哪些背景时看上下文。
- **语音 / 视频热切换与虚拟摄像头：** 顶栏拆分为独立的「语音通话」与「视频通话」按钮，通话中可在纯语音与 Vidu S3 数字人画面间无缝切换；点击「虚拟摄像头画布」可弹出无边框 16:9 纯净数字人窗口供 OBS 等工具采集。
- **打断与停止：** 不想继续听当前回答时可以随时中断播报或挂断通话；挂断语音通话仅结束前台音视频，**不会**误杀后台正在执行的 Being 任务。如需显式取消后台任务，请说「停止后台任务」、点击面板中的「停止 Being」或在悬浮胶囊右键菜单选择「停止后台 Being 执行」。

## Electron 桌面悬浮窗设计（macOS）

除了浏览器页面外，`electron/` 提供了一个原生桌面悬浮伴侣壳（无边框透明置顶），采用 **Obsidian Precision HUD（黑曜石精密光场）** 风格：深邃黑曜石磨砂玻璃、顶部 `1px` 光学折光棱线、去“框中框”与厚重药丸套叠，降低常驻桌面的视觉打扰。

### 四种独立状态动效

胶囊（`180×80`，含 `14px` 透明阴影缓冲）将前台语音与后台计算严格区分，避免后台静默执行被误认为正在语音输出：

| 状态 | 视觉动效 | 文案 |
| --- | --- | --- |
| **无状态（待机）** | 静谧灰银小内核轻呼吸，无旋转、无扫描线 | `点击开始通话` |
| **听用户说话中** | 翡翠青内核 + 双层声波扩散环 | `正在聆听` |
| **说话中（前台输出）** | 5 条冰青精密音频频谱跃动 + 顶部冷光扫描线（仅前台语音/文字流输出时激活） | `说话中` |
| **后台执行中** | 低调静默的暗靛蓝单弧缓旋，无跳动波形与扫描线；**即使挂断通话或尚未通话也持续展示** | `后台 · 思考中` / `后台 · 执行工具` / `后台 · 回复中` / `后台 · 恢复中` |

### Hover 状态卡（独立短词 + 严格单显字幕）

鼠标悬停胶囊时在其上方弹出 `344×172` 无框黑曜石悬浮卡：
- **Being 状态（短词、独立）：** 仅来自后端真实 `monitor/active_state`（`空闲待机` / `思考中` / `执行工具中` / `回复中` / `恢复中` / `连接异常` / `后端离线`），不被本地语音态覆盖，不轮播假文案。
- **字幕区（严格单显）：** 同一时刻只显示正在说话的那一个人（`py` 翡翠青竖光条 / `Being` 冰青竖光条），绝不同时显示双人字幕；当处于思考/工具阶段或模型未产出文本流时，明确显示「字幕降级 · 缺流」，不伪造字幕。

### 交互与真实中断

- **单击胶囊：** 空闲或仅后台执行时开始语音通话；前台通话/说话/接通中**首击零延迟立即挂断**（通过 `AbortController`、`callEpoch` 与重入幂等锁同步释放播放、麦克风轨、`AudioContext`、WebSocket 与 Vidu，不依赖可能 `disabled` 的按钮），挂断后保留 Being 后台任务继续运行并无缝展示后台态。
- **双击胶囊：** 展开完整对话窗口（不会误重开语音）；完整窗口顶栏注入「收起悬浮」按钮，并支持快捷键 `Cmd/Ctrl+Shift+L`（展开）与 `Cmd/Ctrl+Shift+H`（收起）。
- **拖动与右键：** 可自由拖动胶囊并持久化位置至 `state/electron/position.json`；右键菜单支持开始/挂断通话、显式「停止后台 Being 执行」、展开面板与重置位置。

### 运行、测试与打包 Electron 壳

需要 Node.js 20+（仅在运行或打包桌面悬浮窗时需要，纯浏览器模式无需 Node.js）：

```sh
cd electron
npm install --registry=https://registry.npmmirror.com
npm start          # 启动悬浮窗（若 8783 未运行会自动拉起 venv/bin/python desktop_server.py）
npm test           # 运行状态机与字幕单显单元测试
npm run package    # 打包 macOS .app 输出至 dist/（不签名不公证）
```

后端停止与流取消单元测试：

```sh
./venv/bin/python -m unittest electron/test/test_being_monitor_stop.py -v
```

## 代码从哪里读

| 入口 | 用途 |
| --- | --- |
| [`desktop_server.py`](desktop_server.py)、[`web/`](web/) | 本地 HTTP 服务、多模型配置、浏览器界面、语音/视频热切换与真实 `AbortController` 中断清理 |
| [`being_monitor.py`](being_monitor.py) | 增量获取 Being 历史，监听全场景 `active_state`，统一追踪/取消 `query` 与 `chat/stream` 任务 |
| [`server_code/gemini_live.py`](server_code/gemini_live.py)、[`realtime_peers.py`](server_code/realtime_peers.py) | 通话上下文、后台工具调用，以及 Gemini、Qwen、豆包、Boson、Grok 实时协议适配 |
| [`server_code/cascade_peer.py`](server_code/cascade_peer.py) | 标准级联语音管线（豆包 VAD/ASR → DashScope / OpenRouter 流式 LLM → 豆包 24 kHz TTS） |
| [`vidu_bridge.py`](vidu_bridge.py) | 把模型输出的 24 kHz 单声道 PCM、字幕和打断事件转给 Vidu S3 |
| [`electron/`](electron/) | macOS 悬浮胶囊与 Hover HUD 桌面壳（`main.js`、`preload.js`、`state.js`、`capsule.*`、`hover.*`、`package.js`） |
| [`server_code/server.py`](server_code/server.py) | 独立的移动网页服务入口，包含受信设备和 TLS 逻辑；启动本地桌面不用单独运行它 |

## 常见问题

- **启动脚本找不到 Python：** `start_desktop.sh` 固定使用仓库里的 `venv/bin/python`。如果虚拟环境叫 `.venv`，请用该环境的 Python 直接运行 `desktop_server.py`。
- **页面能开，但没有 Being 历史：** 先核对 `BEING_BASE_URL` 的路径和 Token 是否对应同一个 Being，再刷新「上下文检视」。换语音模型不会修复 Being 连接。
- **能看历史，但不能通话：** 检查浏览器麦克风权限、当前所选模型的凭据，以及本机到对应 WebSocket 端点的连接。若只有数字人没有画面，再检查 Vidu 区域、头像和页面里的「信令日志」。

**隐私与部署：** 桌面服务默认只监听 `127.0.0.1`，建议保持这个设置，不直接暴露到公网。本地启动并不等于数据不出机：语音和会话上下文会发往所选模型，启用数字人还涉及 Vidu 和 RTC 服务。不要提交 `.env`、`credentials/`、`state/`，也不要公开含身份记录、通话内容或凭证的导出文件与日志。
