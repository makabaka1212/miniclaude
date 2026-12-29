# MiniClaude

MiniClaude 是一个支持真实模型、工具审批和断线恢复的编程 Agent 工作台。可从空白目录、Ember Notes、Python 购物车或 Node.js 活动看板开始，每个会话拥有独立副本。访客可浏览文件、审阅代码差异，并在配置好[独立执行服务](docs/sandbox.md)后批准 Bash 命令，在断网容器里实际跑测试。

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

也可以点击「从空白开始」，直接讨论需求与项目结构。浏览目录最多列出 256 项，文本预览最多读取开头 32 KiB，二进制文件仅显示说明。普通工具的参数与输出各展示最多 4096 个字符。完整的命令与文件差异保留在审批和历史中，命令输出默认上限 64 KiB，超限会标注截断。

## 演示受控依赖安装

按[沙箱配置与验收记录](docs/sandbox.md)构建第四批镜像并启用执行服务。在空白会话中点击「验证 Python 和 Node.js 依赖」，发送后分别批准 pip、npm 安装和运行命令。命令卡片显示工具输出、退出码、耗时和文件变更。当前受控目录包含 six、idna、is-number 和 dayjs 的固定版本，访客代码全程断网。

点击「构建 Node.js 活动看板」，发送预填问题。首次按提示批准安装 is-number，再逐条批准 `npm test` 和 `npm run build`。本轮分别显示单元测试与静态构建结果。在「当前文件」中打开 `dist/index.html` 即可查看生成的源码。再次运行时可沿用原有依赖。

同一会话复用实例，空闲 10 分钟后自动停止。容量已满时可提前回收其他会话的空闲实例。源码、依赖和产物在停机后保留，单工作区默认限 1 GiB，全站默认限 10 GiB。测试时可设置 `MINI_TEST_SANDBOX=1` 使用本地受控测试源，同时设置 `MINI_TEST_REGISTRY=1` 可验证固定的官方制品。

## 演示 Python 购物车修复

默认 Compose 未连接执行服务。请先按[沙箱说明](docs/sandbox.md)在 Linux 配置执行服务和 Compose 覆盖文件。无法连接时会明确提示，命令不会改在宿主机执行。

1. 点击「修复 Python 购物车」。此时只创建副本并预填可编辑的问题。发送后审阅并批准 `python -m pytest -q`，查看失败断言和退出码。
2. 对照 `tests/test_cart.py` 和 `cart.py`，核对折扣计算的逐行差异。写文件工具一次仅写一个不超过 32 KiB 的 UTF-8 文件。审批期间文件变化会要求重新确认。
3. 仅允许本次写入，再批准同一条测试命令。工作台核对原测试内容、项目结构、退出码和输出后才标注原测试通过。拒绝写入保留原文件，拒绝复测则保留已写入版本并说明未验证。Bash 权限独立，获准后可以直接增删改文件。
4. 点击输入框上方的追问建议，发送后对照前后两张命令卡片。新建购物车会话可从原错误重新开始。切回旧会话能看到修复后的文件和当时的差异。

本次验收用模拟模型驱动真实工具。断网容器首次返回 `1 failed, 2 passed` 和退出码 1，折扣断言实际为 −1000 分、期望为 1700 分。只修改 `cart.py` 后原测试返回 `3 passed` 和退出码 0。真实模型的工具顺序和措辞可能不同。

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

首次访问自动分配匿名身份。浏览器凭证有效期为 7 天，访问页面、主动操作及页面每小时的续签可保持身份。清除 Cookie 或切换访客后无法从新身份找回旧会话。

每个会话从创建或最后一次主动活动起保留 24 小时。点击历史会话、主动查看文件、成功提交新消息、作出有效审批和本轮结束都会单独续期。页面自动恢复、被动收流、凭证续签和沙箱停机不续期。执行中和等待审批的会话始终保留。

到期后立即停止提供访问。Core 启动时和每分钟扫描，先停对应实例，再删除该会话的工作区、项目依赖、运行诊断、授权、对话和事件，失败时下一次扫描重试。模型用量仅保留全站月度汇总，移除请求和运行标识。升级前请备份需要保留的内容，已有工作区按数据库记录的最后活动时间计算。公网部署验收见后续工单。

全站默认同时运行一轮，等待审批期间继续占用名额。通过 Core 环境变量 `MINI_WEB_MAX_CONCURRENT_RUNS` 调整正整数上限。满载时保留当前页面各会话的草稿，访客需手动重试。每轮最多 12 步。

### 重连与中断

网页断线或独立网关重启时，Core 继续执行。网页按事件序号补齐进度，审批沿用原截止时间。内置 Core 的开发服务退出时，Core 也会退出。

Core 重启后，未提交的轮次显示为「已中断」。原审批失效。已完成的工具保留回执，获批但缺少结果的写入或命令显示「结果待核对」。先打开当前文件核实内容，再决定是否继续。历史回放和相同消息编号的重试不会重做操作。后续模型请求仅沿用已提交的对话。

每个数据目录仅允许一个 Core 持有调度权。上次实例销毁尚未确认时，历史仍可读，新消息暂缓接收。请确保[执行服务](docs/sandbox.md)与 Core 一起升级，并能连接原来的 Docker 引擎。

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

默认跳过需要 Docker 作业或真实模型的用例。构建[专用镜像](docs/sandbox.md)后设置 `MINI_TEST_SANDBOX=1`，可运行沙箱与购物车测试，并在浏览器测试中启用完整修复流程。设置 `MINI_TEST_LIVE=1` 可单独运行[两轮接入测试](tests/web/test_live.py)。设置 `MINI_TEST_COMPOSE=1` 可运行[容器恢复测试](tests/web/test_compose.py)，它会在本机重启网关和 Core，请在没有其他运行中任务时执行。后两项会请求真实模型。

可选的[双访客浏览器测试](tests/web/browser.cjs)在本机启动临时 TLS 代理与模拟模型，不访问外部模型服务。先构建前端，在已安装 Web 依赖的 Python 环境中运行 `node tests/web/browser.cjs`。需要 OpenSSL、Node 可加载的 Playwright 和 Chromium。可通过 `PYTHON` 和 `CHROMIUM_PATH` 指定可执行文件。

测试命令、验收记录与部署边界见 [MiniClaude 改进方案](docs/MiniClaude_改进优化方案.md)。
