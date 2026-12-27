# MiniClaude · 本地开发与部署方案 v2.1

[快速启动](../README.md) · [运行架构](#3-架构与边界) · [存储](#4-事务与恢复) · [接口](#5-接口与时序) · [验收](#7-验收记录) · [运维](#8-运维与后续工作)

**本轮目标**　在本地验证真实模型和三容器运行方式。访客打开工作台即可使用，不需要注册或输入访问码。系统保留匿名会话隔离、单次工具审批、流式展示、断线恢复和请求去重。取消访客轮数、会话数量与全站调用配额，不设置金额上限或计费系统。调用模型仍按供应商账户正常产生用量。

**版本来源**　本分支 `feature/cloud-web` 从 `main@10567f9` 派生。沿用程序员 Carl 的 MIT 许可核心框架和终端能力，保留 [原始版权和授权文本](../LICENSE)。二次开发覆盖浏览器工作台、独立演示 Core、受限工具、事件隔离、SQLite 状态管理、真实模型接入及 Compose 部署。开发分支关联 `yu/feature/cloud-web`，当前交付只在本机。

## 1. 本地验收

先按 [README](../README.md) 配置项目专用 `.env`。只将虚构文件、测试问题与工具结果交给模型。请勿把个人密钥或业务数据输入聊天框。

| 环境 | 启动命令 | 数据位置与用途 |
|---|---|---|
| 本地 Compose | `docker compose up -d --build --wait` | `http://127.0.0.1:8080`，独立容器与持久卷，默认真实模型 |
| 原生开发 | `uv run --extra web python -X utf8 -m mini_claude.web` | `http://127.0.0.1:8000`，数据在 `.mini-demo/live/` |
| 离线验证 | 原生命令加 `--mock` | `.mini-demo/mock/`，固定模型分支，真实工具和数据库 |
| 个人终端 | `mini-core` 与 `mini-tui` 或 `mini` | 本机 7437 和 `~/.mini/`，个人工具与授权不向 Web 开放 |

**演示路径**　发送预填任务，观察任务创建和文件调用。在 `pyproject.toml` 审批框出现时刷新页面，确认剩余时间没有重置。允许后应能看到启动指令、最低 Python 版本和依据，追问「把刚才的启动步骤压缩为三行」。再开一个全新会话拒绝读取，核对工具状态。模型自主决定调用顺序和回答内容，固定流程回归使用 `--mock`。

## 2. 实现顺序与维护入口

| 顺序 | 代码入口 | 核心决策 |
|---|---|---|
| 1 | [模型配置](../src/mini_claude/web/model.py) 与 [流式提供器](../src/mini_claude/core/llm/provider.py) | 复用 Anthropic SDK，DeepSeek 使用 [官方兼容地址](https://api-docs.deepseek.com/zh-cn/guides/anthropic_api/)。真实模式缺少配置时显式报错，不悄悄切换模拟回答 |
| 2 | [Core](../src/mini_claude/web/core.py) 与 [受限工具](../src/mini_claude/web/demo.py) | 模型通过 AgentRunner 运行，内置文件不映射至主机路径，审批绑定当次读取 |
| 3 | [网关](../src/mini_claude/web/app.py) 与 [页面](../web/src/main.tsx) | 自动创建匿名会话，显示真实模型名称、多个任务、工具耗时及 Token 统计 |
| 4 | [存储](../src/mini_claude/web/store.py) | 运行占位、最终回答及历史记录均在 Core 独占的 SQLite 中 |
| 5 | [容器入口](../src/mini_claude/web/container.py)、[Compose](../compose.yaml) 与 [Nginx](../deploy/nginx.conf) | 分离进程、内部密钥轮换、持久卷、健康检查和本机回环访问 |

### 当前代码的出发点

| 基线位置 | 复现情况 | 处理方式 |
|---|---|---|
| [事件总线](../src/mini_claude/core/events/bus.py) 与 [记录器](../src/mini_claude/core/events/writer.py) | 两会话历史分离，但两个事件文件都收到了 A 和 B 的 token。完成后残留 2 个记录器 | 运行订阅与全局订阅分开，按快照分发。用两个异步屏障稳定复现 |
| [Runner](../src/mini_claude/core/runner.py) | 空白名单仍注册 Bash 等 8 个工具。`run.finished` 先于会话保存 | `None` 保留本地默认，`[]` 禁用。网页额外等待 `run.committed` |
| [会话管理](../src/mini_claude/core/session/manager.py) | 新建管理器不能从旧目录直接查回会话 | 云端以数据库为准，本地保留原行为 |
| [权限策略](../src/mini_claude/core/permissions/policy.py) | 文件读取自动允许，任务工具反而等待审批 | 每轮独立权限管理器，按受限路径审批 |
| [模型提供器](../src/mini_claude/core/llm/provider.py) | 默认单次最多 8192 个输出 Token，流中断有重试 | Web 使用独立客户端，兼容 DeepSeek。流式内容只用于临时预览，结束后按持久化回答校准 |

## 3. 架构与边界

```mermaid
flowchart LR
  B[React 浏览器] -->|127.0.0.1 端口 8080| N[Nginx]
  N -->|HTTP 与 WebSocket| G[FastAPI 网关]
  G -->|受限 JSON-RPC| C[演示 Core]
  C --> S[(SQLite)]
  C --> R[AgentRunner]
  R --> L[模拟模型或受控的模型 API]
  R --> T[只读示例与任务工具]
  R --> E[按运行筛选事件]
  E --> J[内部 JSONL]
  E -->|筛选后的页面事件| S
  S -->|按序号读取| C
```

- **个人模式**继续由 `mini` 与 `mini-tui` 连接本机 `mini-core`。默认端口 7437，保留 `~/.mini/`。云端进程不能加载个人配置或复用个人 Daemon。
- **演示 Core**复用 AgentRunner、AgentLoop、工具调用、PermissionManager 和 EventBus。只注册演示所需的 RPC。模型生成与浏览器连接独立，断开不会启动第二个任务。网关不直接访问数据目录。
- **网关**校验请求来源、Cookie、消息长度与字段，按固定业务路由调用 Core。页面没有直接提交 JSON-RPC、指定用户编号或订阅全局事件的接口。
- **前端**左侧为会话列表，中间为对话与审批，右侧为任务和执行时间线。移动端折叠侧栏。将 `tool_result` 归到工具卡片。只渲染纯文本，保留换行，不发送内部提示、隐藏推理、原始输出、文件绝对路径或 Trace。
- **Compose 部署**由 Nginx 提供静态文件并代理接口。Core 独占数据卷。原生开发环境在一个进程中运行网关与 Core，容器环境分开管理两个进程。

## 4. 事务与恢复

### 4.1 谁保存什么

| 数据 | 存储与约束 | 恢复依据 |
|---|---|---|
| 访客 | SQLite，凭证只存摘要，24 小时有效 | 每次访问校验归属与过期时间，浏览器凭证失效后不跨设备找回 |
| 会话 | SQLite，主键为 `session_id`，按访客和更新时间建索引 | 列表仅查当前访客，读取前校验归属 |
| 运行 | SQLite，唯一键 `(session_id, client_msg_id)`，记录输入、状态和时间 | 运行记录负责幂等，执行结束后仍可查回原编号 |
| 已提交上下文 | SQLite，按轮保存完整结构化消息，保留工具请求与结果的 ID 配对 | 模型读取已提交上下文，网页只取用户文本与最终可见回答 |
| 网页事件 | SQLite，主键 `(run_id, seq)`，序号在同一轮从 1 连续递增 | 实时与补发读取相同记录。最终事件和本轮消息在同一事务提交 |
| 内部记录 | 每轮一个 `events.jsonl` 与 `.tasks/`，不对访客提供下载 | 仅供诊断和当前运行使用。损坏时不能覆盖数据库中的最终结果 |
| 模型用量 | 从 `llm.usage` 获取输入与输出 Token | 仅用于界面展示，按运行与事件序号去重 |

v1 的多文件提交、有效字节长度和尾行回滚在云端由 SQLite 事务替代。为使最后一条通知和会话提交一致，网页事件也进入 SQLite。JSONL 保留给现有事件记录器，避免双写两份用于恢复的历史。SQLite 事务只包围短读写，绝不跨越模型请求、浏览器发送或人工审批。[SQLite 单写者说明](https://www.sqlite.org/whentouse.html)

### 4.2 一轮任务的状态

```text
收到请求 → 校验身份 → 查重 → 检查当前会话是否忙碌 → 持久化运行并占位
       → running（可含待审批请求）→ committed / failed / interrupted
```

1. 同一会话同编号同内容返回原 `run_id`，同编号不同内容返回 409。先查重，再检查会话占位。新问题遇到占位返回 409。
2. 事务成功后由 Core 创建后台任务。注入已提交历史和本轮输入各一次。模型调用期间不持有数据库写锁。临时气泡和任务状态均绑定 `run_id`。
3. `run.finished` 只代表引擎结束。成功时一次提交历史、最终结果、完成时间与 `run.committed`。失败不把残缺的工具消息追加到下一轮，保留可见的失败原因。
4. 网关重启重新查询当前运行。Core 重启将未结束的运行标为 `interrupted`，所有旧审批失效，禁止自动重放模型或工具。已完成的记录仍可追问。中断后由用户主动重新发起。
5. 提交失败时数据库回滚，不能显示为已保存。已验证终态事件写入失败会回滚。持续磁盘满时的告警、自动恢复与清理仍待补充。

## 5. 接口与时序

| 浏览器接口 | 职责及主要返回值 |
|---|---|
| `GET /api/model` | 查询 Core 运行模式、模型名及数据库响应。不会实际发起模型请求 |
| `POST /api/guest` | 创建独立访客，设置短期 HttpOnly Cookie |
| `GET /api/sessions` | 列举本人的会话与状态。无有效凭证返回 401 |
| `POST /api/sessions` | 返回服务端生成的 `session_id` |
| `GET /api/sessions/{sid}` | 本人历史、活动运行、待审批摘要和最新状态。越权与不存在统一返回 404 |
| `POST /api/sessions/{sid}/messages` | 输入 `client_msg_id` 与 `content`，202 返回 `run_id`。超时重试沿用原编号 |
| `WS /ws/runs/{rid}?after=17` | 读取本人本轮第 18 条及以后的事件，直至终态。断线补发不执行工具 |
| `POST /api/runs/{rid}/approvals/{aid}` | 只接受 `allow_once` 或 `deny_once`。已处理、超时、旧运行返回 409 |

```json
{"run_id":"r_demo","seq":18,"type":"llm.token","data":{"token":"启动项目需要"}}
```

**无缝补发**　采用可重复读取的事件表。Core 每次查询 `seq > after` 的有序限长批次。暂时无新记录时等待 120 毫秒后再查。网关按序发给浏览器，慢连接只持有一个批次。即使等待期间产生了新事件，下一次查询仍从同一游标继续。前端应用成功才更新游标，忽略重复序号，发现缺号从最后一个连续序号重连。短暂断网保留内存游标，整页刷新先取历史，再从 0 重建活跃轮。完成后从历史校准，避免重复气泡。

**审批恢复**　服务端为每个待办生成独立编号并绑定访客、会话、运行、工具、规范化参数和截止时间。客户端只能提交决定。回放先前的请求时还要对照服务器当前待办，过期或已处理的请求不能重新打开。审批等待不阻塞网关读循环。

## 6. 工具与访问范围

**允许的操作**　`list_dir` 只列出虚拟目录。`read_file` 仅接受精确文件名，`README.md` 自动允许，`pyproject.toml` 每次需要批准。60 秒后默认拒绝。四个任务工具只操作当次运行的任务目录。审批只接受一次性决定，不能授予长期权限。

**禁用的操作**　Web 不注册 Shell、文件写入、MCP、Skill、笔记、子 Agent 和通用文件读取工具。不会加载个人目录中的上下文。Web 端模型以 12 步作为单轮循环终止条件，同一会话只允许一个活跃运行。不同会话可以并行。

**匿名访问的边界**　HTTP 写操作检查 Origin 和自定义请求头，WebSocket 握手检查 Origin，Core 校验浏览器凭证对应的会话归属。匿名 Cookie 只隔离历史，不验证访客身份。能连接入口的其他人也能发起新对话，因此 Compose 只向本机发布端口。需要远程面试时先通过受控网络限制可达范围。

**密钥与数据**　仅 Core 将项目专用 `.env` 当作只读文件挂载到 `/run/secrets/model_env`。网关通过单独的只读卷获取内部 RPC 密钥。Core 每次启动生成新密钥。通过 `.dockerignore` 排除开发数据库、模型配置、个人文件与本地依赖。镜像中不复制 `.env`。[Docker Compose secrets](https://docs.docker.com/compose/how-tos/use-secrets/)

## 7. 验收记录

| 检查 | 证据与判断 |
|---|---|
| 事件隔离与退出清理 | [并发回归](../tests/unit/test_run_isolation.py) 覆盖共享总线、无归属事件、异常、取消与空白名单 |
| 访客与存储 | [接口测试](../tests/web/test_demo.py) 覆盖双访客、重复提交、拒绝、超时、跨会话并行、重启、凭证过期、超过五轮和事务失败 |
| 真实模型 | [两轮模型测试](../tests/web/test_live.py) 第一轮实际创建任务并审批文件，确认 Python 3.12 和启动命令。第二轮从上下文找回自定义标记，未再次请求审批 |
| Windows 终端 | 终端 Core 通过本机进程通信、会话与回放测试。[只读样例](../tests/integration/test_run_e2e.py) 使用配置中的模型读取临时文件，核对回答包含未提供给模型的测试数字 |
| 三容器测试 | [Compose 测试](../tests/web/test_compose.py) 在审批期间重启 gateway，重连后处理原审批，重复审批返回 409。完成后重启 Core，原编号仍指向同一份回答 |
| 测试边界 | 自动化使用自建示例，不依赖真实个人项目。不同机器恢复、持续磁盘故障、公网 TLS 和服务器资源评估尚未验证 |

常规测试默认不调用外部模型。以下两组命令会发送真实测试请求。第二组会重启本项目的网关和 Core，只在无其他活跃任务时执行。

```powershell
$env:MINI_TEST_LIVE='1'
uv run --extra web python -X utf8 -m pytest -q tests/integration/test_run_e2e.py tests/web/test_live.py
Remove-Item Env:MINI_TEST_LIVE

$env:MINI_TEST_COMPOSE='1'
uv run --extra web python -X utf8 -m pytest -q tests/web/test_compose.py
Remove-Item Env:MINI_TEST_COMPOSE
```

## 8. 运维与后续工作

1. 用 `docker compose ps` 查看三个健康状态。`GET /api/model` 可以验证 Nginx、网关、Core 和数据库之间的通信。真实服务授权及可用性需另用一条模型请求验证。
2. Core 和网关只在容器内监听 17437 和 8000。Nginx 转发 WebSocket 升级头，读取超时为 120 秒。工作台断线后使用原运行编号和最后连续序号重连。[Nginx WebSocket 代理](https://nginx.org/en/docs/http/websocket.html)
3. 更新前等待活跃任务结束，停止写入，备份数据卷与对应版本。恢复时优先验证 SQLite 完整性、历史与幂等记录。`docker compose down` 默认保留命名卷。删除卷会一并删除本地记录。
4. 个人终端数据路径调整为 `~/.mini/`，本机原有目录未被自动迁移。旧模型名变量仍能兼容读取。开发模式与容器使用不同的存储，切换时不自动同步。
5. 后续可增加多文件示例、过期记录清理、备份演练和模型错误提示。云端发布由项目所有者另行执行，当前提交不包含部署到远端或修改云主机的操作。
