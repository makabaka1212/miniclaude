# MiniClaude

MiniClaude 是一个支持真实模型、工具审批和断线恢复的编程 Agent 工作台。每个会话使用独立的空白工作区或 Ember Notes 示例副本。当前支持只读浏览、分析源码、任务管理与配置检查，尚未开放修改文件、运行项目或执行 Shell 命令。

本项目基于程序员 Carl 发布的 MIT 许可开源项目二次开发，基线提交为 `10567f9`。原有的 Agent 循环、工具框架、JSON-RPC、CLI 和 TUI 来自上游。本分支新增独立 Web 工作台、运行隔离、审批恢复、SQLite 提交记录、DeepSeek 接入和本地 Compose 部署。原版权声明见 [LICENSE](LICENSE)。

## 快速启动

安装 Docker Desktop 或带 Compose 的 Docker Engine。在项目根目录准备仅供本项目使用的 `.env`。如果已有可用配置，请保留原文件。配置格式见 [.env.example](.env.example)。

```dotenv
ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic
ANTHROPIC_API_KEY=
MINI_LLM_DEFAULT_MODEL=deepseek-flash
```

把自己的密钥填入本机 `.env`，不要提交该文件。使用 [DeepSeek 的 Anthropic 兼容接口](https://api-docs.deepseek.com/zh-cn/guides/anthropic_api/)。真实模型运行时，问题、对话上下文及获准的工具结果会发送到模型服务。请勿输入个人或项目秘密。

```sh
docker compose up -d --build --wait
docker compose ps
```

打开 [MiniClaude 工作台](http://127.0.0.1:8080)，确认输入框下方显示真实模型名称。建议用以下两轮问题检查完整流程。

1. 点击「修复示例项目」。在右栏打开 `ember/notes.py` 和 `tests/test_notes.py`，对照空列表的预期行为。此时尚未调用模型。编辑或直接发送预填的问题。
2. 浏览目录、读取文件和管理任务自动执行。示例的 `check_project` 工具会申请静态核对 `pyproject.toml` 中的 Python 版本要求。刷新不会重置 60 秒倒计时。拒绝或超时后，Agent 可以利用已读取的资料继续回答。
3. 追问「把刚才的启动步骤压缩为三行」。用右栏切回第一轮并点击时间线中的工具，检查当时的参数、输出、耗时和审批记录。文件浏览器始终显示当前版本。向上滚动时暂停跟随，点击「回到最新」恢复。

聚焦审批卡片后可按 **Y / 1** 仅允许本次、**A / 2** 本会话始终允许、**N / 3** 仅拒绝本次、**D / 4** 本会话始终拒绝。始终决定按会话和工具分别保存。新建会话后恢复默认权限。输入框用 Enter 发送，Shift + Enter 换行。

也可以点击「从空白开始」，直接讨论需求与项目结构。浏览目录最多列出 256 项，文本预览最多读取开头 32 KiB，二进制文件仅显示说明。时间线中单项参数与输出分别最多展示 4096 个字符，超限会标注截断。升级前的会话首次启动时会获得独立的示例副本，旧事件未保存的输出无法补录。

| 服务 | 访问范围 | 职责 |
|---|---|---|
| frontend | `127.0.0.1:8080` | Nginx 托管 React，并代理 HTTP 和 WebSocket |
| gateway | 容器内 8000 | 浏览器会话、同源检查、RPC 转换 |
| core | 容器内 17437 | 真实模型、受限工具、审批、事件及 SQLite 持久化 |

使用 `docker compose stop` 暂停，`docker compose start` 恢复。`docker compose down` 会移除本项目容器及网络，保留命名卷。不要在需要保留会话时删除数据卷。仅 Core 通过只读 secret 挂载项目的 `.env`。默认入口仅供本机使用。

## HTTPS 匿名演示

受控域名测试使用 [Compose 覆盖配置](deploy/compose.public.yaml)。在宿主机设置 `MINI_WEB_ORIGIN` 为实际 HTTPS 来源，例如 `https://demo.example.com`，不加路径或末尾斜杠。以下命令使用现有真实模型配置，访客发送消息会产生费用。

```sh
docker compose -f compose.yaml -f deploy/compose.public.yaml config --quiet
docker compose -f compose.yaml -f deploy/compose.public.yaml up -d --build --wait
```

在宿主机用 TLS 反向代理把该域名转到 `127.0.0.1:8080`，保留原始 Host、Origin 和 WebSocket 升级请求。只公开网页入口，保持网关和 Core 在容器网络内。使用 Caddy 时可在 Caddyfile 中加入以下站点并替换域名。

```caddyfile
demo.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

首次访问自动分配匿名身份，打开页面或新建会话时将有效凭证续期至 24 小时。清除 Cookie 或切换访客后无法从新身份找回旧会话。凭证到期不会自动清理数据库，当前阶段仅适合受控演示。生产环境的自动清理和代码执行沙箱仍待开发。

全站默认同时运行一轮，等待审批期间继续占用名额。通过 Core 环境变量 `MINI_WEB_MAX_CONCURRENT_RUNS` 调整正整数上限。满载时保留当前页面各会话的草稿，访客需手动重试。每轮最多 12 步。

### 用量核对

点击回答下方的「查看用量」可查看本轮调用次数、总输入、其中命中缓存的部分和输出。网络重试逐次登记，断流且缺少最终回执的请求标为待核对。模拟模式没有外部调用。服务端可用只读命令查询全站北京时间自然月，省略月份时查看本月。

```sh
docker compose exec core python -m mini_claude.web.usage /data/demo.sqlite3 --month 2026-12
```

原生启动时可用 `python -m mini_claude.web.usage .mini-demo/live/demo.sqlite3`。统计从本版本启用时开始。`estimated_cny` 仅含已有费率且收到回执的费用，`pending` 为待核对次数，`unpriced` 为暂无费率的次数。30 元为全站月度参考额，无自动停用、每日或单轮金额限制。

估算仅适用于 DeepSeek 官方接口的 Flash 模型，采用 2026-12-29 核对的[分时价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)和[最终用量口径](https://api-docs.deepseek.com/zh-cn/guides/anthropic_api/)。高峰按北京时间周一至周五 9–12 时和 14–18 时计算。请用 Core 环境变量 `MINI_WEB_HOLIDAYS` 补充法定节假日，格式为逗号分隔的 `YYYY-MM-DD`。未配置时工作日假期仍按工作日估算，最终金额以供应商账单为准。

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

可选的[双访客浏览器测试](tests/web/browser.cjs)在本机启动临时 TLS 代理与模拟模型，不访问外部模型服务。先构建前端，在已安装 Web 依赖的 Python 环境中运行 `node tests/web/browser.cjs`。需要 OpenSSL、Node 可加载的 Playwright 和 Chromium。可通过 `PYTHON` 和 `CHROMIUM_PATH` 指定可执行文件。

测试命令、验收记录与部署边界见 [MiniClaude 改进方案](docs/MiniClaude_改进优化方案.md)。
