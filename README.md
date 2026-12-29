# MiniClaude

MiniClaude 是本地运行的编程 Agent。终端界面展示模型回复、工具调用、权限请求和任务进度。后台服务保存会话与执行记录，通过 JSON-RPC 同时为终端界面和命令行提供服务。

## 从 GitHub 克隆后启动

仓库提供源码、依赖锁文件和配置模板。需要 Python 3.12 和 uv。首次运行时，在项目根目录复制配置模板，已有 `.env` 时保留原文件。

```powershell
if (-not (Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath .env.example -Destination .env }
```

在本机 `.env` 中填写 `ANTHROPIC_API_KEY`。使用兼容接口时，同时设置 `ANTHROPIC_BASE_URL` 和 `MINI_LLM_DEFAULT_MODEL`，并去掉这些设置行开头的 `#`。随后运行以下命令。

```sh
uv sync --locked
uv run miniclaude --check
uv run miniclaude
```

使用 `uv run mini`、`uv run mini-core` 和 `uv run mini-tui` 可以分别启动各个入口。下文的 `.cmd` 脚本适用于另附 `.runtime` 的 Windows 便携版。

## Windows 便携版快速启动

在 Windows x64 上，将整个文件夹复制到可写目录，双击 **`miniclaude.cmd`**。顶部显示 **ready** 后就可以输入消息。按 **Ctrl+Q** 退出，随本次启动的后台服务也会关闭。

目录内的 `.runtime` 包含 Python 3.12 和运行依赖。移动项目时请一并保留 `.runtime`、`.mini`、`src` 和 `.env`。首次启动无须安装 Python、uv 或下载依赖。正常对话需要联网，并使用 `.env` 指定的模型接口。

> `.env` 是个人配置文件，包含明文 API 密钥。请勿在录屏、共享屏幕或代码展示中打开，也不要将其随项目上传或转发。

在项目目录打开 PowerShell，可以先运行本地自检。看到 `pong` 和 `MiniClaude TUI · ready` 即表示服务、命令行和终端界面连接正常。自检会创建空白会话，不会请求模型。

```powershell
.\miniclaude.cmd --check
```

## 终端操作

| 操作 | 按键 |
| --- | --- |
| 发送消息 | Enter |
| 插入换行 | Ctrl+J |
| 查看技能和命令 | / |
| 压缩当前上下文 | /compact |
| 退出界面 | Ctrl+Q |

可以从一个只读任务开始，观察工具调用和结果回填。

> 请读取 pyproject.toml，列出项目的 Python 版本要求和各个命令入口，并说明 CLI 如何连接后台服务。只读取文件。

要体验写入审批，可以让 Agent 把上述结果整理到 `workspace/overview.md`。确认目标文件和内容后再批准写入。

## 单独运行 CLI 和后台服务

使用以下命令时，先退出一键启动的界面。前台运行后台服务也可以直接执行 `.\mini-core.cmd`，再从另一个终端运行客户端。

```powershell
.\mini.cmd core start
.\mini.cmd ping
.\mini.cmd chat
.\mini.cmd core stop
```

| 入口 | 用途 |
| --- | --- |
| `miniclaude.cmd` | 一次启动 Core 和 TUI。若默认端口已占用，自动改用空闲端口 |
| `mini-core.cmd` | 独立运行 Core，默认监听 `127.0.0.1:7437` |
| `mini-tui.cmd` | 连接已启动的 Core。可用 `--replay RUN_ID` 回放事件 |
| `mini.cmd` | 支持 `ping`、`run --goal`、`chat`、`trace` 和 `core` |

## 代码结构

```text
src/mini_claude/
  __main__.py         一键启动和自检
  cli/                命令解析、流式输出与服务管理
  tui/                Textual 输入框、事件展示和审批控件
  core/
    app.py            Core 入口和 RPC 方法注册
    bus/              命令与事件的数据模型
    transport/        TCP、NDJSON 与 JSON-RPC 2.0
    runner.py         组装一次执行所需的工具、上下文和模型
    loop.py           模型请求、工具执行、结果回填和终止条件
    permissions/      权限决策与审批
    session/          会话、消息与笔记
    compact/          上下文压缩
    skills/           内置与本地技能
    subagent/         子任务执行
    mcp/              外部工具接入
```

Core 将运行事件写入用户目录下的 `~/.mini/sessions/`，日志和追踪记录分别位于 `~/.mini/logs/` 与 `~/.mini/traces/`。换电脑后会创建新目录，无须迁移过往的会话和授权记录。

## 从源码开发

使用 Python 3.12 和 uv 在当前目录重新创建开发环境。开发环境与 Windows 便携运行环境相互独立。

```sh
uv sync --locked
uv run miniclaude
uv run pytest tests -q
uv run python scripts/gen_protocol_doc.py --check
```

日常测试不调用真实模型。配置 `MINI_TEST_LIVE=1` 才会运行需要模型额度的端到端测试。详见[运行手册](RUNBOOK.md)和[通信协议](WIRE_PROTOCOL.md)。

## 许可

本项目基于程序员 Carl 发布的 MIT 许可开源项目二次开发，基线提交为 `10567f9`。保留原项目的 Agent 循环、工具系统、协议、CLI 和 TUI。本版统一了命名，增加了 Windows 便携启动、本地自检和终端窗口适配。原版权声明见 [LICENSE](LICENSE)。
