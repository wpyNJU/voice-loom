# 全双工 Computer Use

从桌面首页点 **Computer Use**，或访问 [本地控制页](http://127.0.0.1:8783/cu-demo)。默认关闭控制，只有本机能访问。运行中的任务可以点击、输入、切换应用和持续按键。请先关闭敏感窗口，只使用可信的模型和网关。画面、任务和语音转写可能发往模型，麦克风音频会发往语音服务。本地任务记录位于 `state/cu_tasks/`。

## 在 macOS 上启动

使用 Python 3.11+ 和 Xcode Command Line Tools（需要 swiftc）。在仓库根目录执行以下命令，已有虚拟环境或配置可跳过对应步骤。

```bash
python3 -m venv venv
./venv/bin/python -m pip install aiohttp cryptography
cp -n .env.example .env
```

编辑 `.env`，保留本机监听地址，设置 `COMPUTER_USE_ENABLED=1`。根据需要配置以下服务。

| 功能 | 配置 |
| --- | --- |
| 自部署全双工快脑（默认） | `SELF_CUA_WS_URL` 和可选的 `SELF_CUA_API_KEY`。仓库只包含客户端，需自行部署兼容网关。页面可以临时覆盖地址和密钥，环境密钥仅用于配置的地址。 |
| 慢脑规划和语音意图解析 | 配置兼容视觉模型的 `ALIYUN_API_KEY`、`OPENAI_API_KEY` 或 `DACALL_API_KEY`。模型选择见 `skydive/cu_supervisor.py`。 |
| 持续语音 | `BEING_TOKEN` 和兼容豆包实时协议的 `DOUBAO_REALTIME_URL`。文字任务可跳过此项。 |
| 其他后端 | Gemini Live 使用 `GEMINI_API_KEY`，DeepSeek 使用 `OPENROUTER_API_KEY`。具体模型须在账号中可用。 |

在系统设置的「隐私与安全性」中给实际启动程序（例如终端）开启辅助功能和屏幕录制，修改后完全退出并重新打开启动程序。语音模式需要麦克风权限。默认可以使用浏览器麦克风，如需优先使用原生回声消除，可先运行 `mkdir -p state && swiftc -O skydive/native/loom_mic.swift -o state/loom-mic`。

```bash
bash start_desktop.sh
```

首次使用时会编译其他 Swift 组件。先用无敏感内容的测试窗口，输入简单目标并设较小步数上限。持续语音模式可直接说出指令，慢脑会根据对话和画面更新目标。按 Esc 或在页面停止任务，结束语音时也请关闭持续监听。要禁用控制，将开关改回 0 并重启。

## 自部署网关协议概要

远程连接使用带有效证书的 WSS，本机调试可用 `ws://127.0.0.1:8790/ws/cua`。配置密钥时客户端发送 Bearer 和 X-API-Key 请求头。

1. 客户端发送 JSON 消息 `start_task`，包含 task_id、goal_version、goal、task、mode、os、screen_width 和 screen_height。服务可用 `ready` 返回模型名。
2. 每个二进制消息是一个 12 字节大端头（Python 格式 `!BBHHIH`）加 JPEG。依次为类型 1、标志位（最低位表示强制推理）、宽、高、帧序号和保留字段 0。
3. 服务端通过 `action` 返回 seq 和动作对象。客户端按当前目标版本筛选动作并用 `action_ack` 反馈。目标切换时以新的 `start_task` 为准，服务端应回传对应的 goal_version，避免执行旧动作。
4. 客户端用 `interrupt` 插入指令，用 `stop_task` 结束。实现细节见 [全双工引擎](../skydive/cu_duplex.py)。

## 本地测试

```bash
PYTHONPATH=skydive:server_code ./venv/bin/python -m unittest discover -s skydive/tests -v
```

测试使用模拟网关和桌面输入，覆盖目标更新、游戏模式切换、按键释放和本地路由。真实麦克风、录屏权限和远端模型需单独联调。
