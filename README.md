# MiniClaude

MiniClaude 是一个支持真实模型、工具审批和断线恢复的本地编程 Agent 工作台。浏览器显示任务、工具调用、流式回答和本轮 Token 用量。演示项目 Ember Notes 只有两份内置样例文件，访客不能操作宿主机或启动 Shell。

本项目基于程序员 Carl 发布的 MIT 许可开源项目二次开发，基线提交为 `10567f9`。原有的 Agent 循环、工具框架、JSON-RPC、CLI 和 TUI 来自上游。本分支新增独立 Web 工作台、运行隔离、审批恢复、SQLite 提交记录、DeepSeek 接入和本地 Compose 部署。原版权声明见 [LICENSE](LICENSE)。

## 快速启动

安装 Docker Desktop 或带 Compose 的 Docker Engine。在项目根目录准备仅供本项目使用的 `.env`。如果已有可用配置，请保留原文件。配置格式见 [.env.example](.env.example)。

```dotenv
ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic
ANTHROPIC_API_KEY=
MINI_LLM_DEFAULT_MODEL=deepseek-v4-flash
```

把自己的密钥填入本机 `.env`，不要提交该文件。使用 [DeepSeek 的 Anthropic 兼容接口](https://api-docs.deepseek.com/zh-cn/guides/anthropic_api/)。真实模型运行时，问题、对话上下文及获准的工具结果会发送到模型服务。请勿输入个人或项目秘密。

```sh
docker compose up -d --build --wait
docker compose ps
```

打开 [MiniClaude 工作台](http://127.0.0.1:8080)，确认输入框下方显示真实模型名称。建议用以下两轮问题检查完整流程。

1. 请先创建任务，读取 README.md 和 pyproject.toml，列出最低 Python 版本、启动命令和一条测试建议，标明文件依据。
2. 把刚才的启动步骤压缩成三行。

等待审批时试着刷新页面，再选择「仅允许本次」或「拒绝」。拒绝后工具不会提供该文件内容。模型会根据上下文自行选择工具，具体回答和调用顺序会变化。

| 服务 | 访问范围 | 职责 |
|---|---|---|
| frontend | `127.0.0.1:8080` | Nginx 托管 React，并代理 HTTP 和 WebSocket |
| gateway | 容器内 8000 | 浏览器会话、同源检查、RPC 转换 |
| core | 容器内 17437 | 真实模型、受限工具、审批、事件及 SQLite 持久化 |

使用 `docker compose stop` 暂停，`docker compose start` 恢复。`docker compose down` 会移除本项目容器及网络，保留命名卷。不要在需要保留会话时删除数据卷。仅 Core 通过只读 secret 挂载项目的 `.env`。本地匿名入口只适用于回环地址，当前版本没有对公网访问者做身份验证。

## 本机开发

Python 3.12、uv 和 Node.js 22.12+ 可直接运行单进程开发环境。浏览器访问 [127.0.0.1:8000](http://127.0.0.1:8000)。开发环境和容器的数据分开保存。

```sh
uv sync --extra web --python 3.12
npm --prefix ./web ci --ignore-scripts
npm --prefix ./web run build
uv run --extra web python -X utf8 -m mini_claude.web
```

不需要外部请求时，在最后一条命令末尾加 `--mock`。模拟模式以固定流程演示工具与审批，前端会标注模拟状态。终端客户端和守护进程保留独立入口 `mini`、`mini-tui`、`mini-core`，配置说明见 [RUNBOOK.md](RUNBOOK.md)。

## 验证与维护

```sh
uv run --extra web python -X utf8 -m pytest -q tests/unit tests/web
uv run --extra web python -X utf8 scripts/gen_protocol_doc.py --check
npm --prefix ./web run build
docker compose config --quiet
```

以上测试默认跳过两项真实模型用例。设置 `MINI_TEST_LIVE=1` 可单独运行[两轮接入测试](tests/web/test_live.py)。设置 `MINI_TEST_COMPOSE=1` 可运行[容器恢复测试](tests/web/test_compose.py)，它会在本机重启网关和 Core，请在没有其他运行中任务时执行。两项都会请求真实模型。

测试命令、验收记录与部署边界见 [MiniClaude 改进方案](docs/MiniClaude_改进优化方案.md)。
