# 运维手册（RUNBOOK）

## Windows 便携启动

双击 `miniclaude.cmd` 启动本地服务和终端界面，按 **Ctrl+Q** 关闭两者。用 `.\miniclaude.cmd --check` 执行本地连通性检查。独立打开的 `mini-tui.cmd` 需要已有 Core 服务。

若在 PowerShell 里用 `.\mini.cmd core start` 启动后台服务，用 `.\mini.cmd core status` 检查状态，用 `.\mini.cmd core stop` 关闭。遇到端口冲突时，在同一终端临时设置 `$env:MINI_PORT='8000'` 后重试。

## 开发环境日常操作

### 启动守护进程

```bash
uv run mini-core
```

默认监听 `127.0.0.1:7437`，按 `Ctrl+C` 优雅退出。

### 验证连通

```bash
uv run mini ping
# → pong server=0.0.1 uptime=12ms latency=2ms
```

### 停止通过 `mini core start` 启动的后台服务

```bash
uv run mini core stop
```

---

## 配置

优先级（低 → 高）：**内建默认值 → `~/.mini/config.toml` → `.mini/config.toml` → `.env` → 系统环境变量**。

### `~/.mini/config.toml`

```toml
[core]
host = "127.0.0.1"
port = 7437

[logging]
level  = "INFO"
file   = "~/.mini/logs/core.log"
format = "text"    # "text" | "json"
```

### `.env`

已有配置请直接保留。仅当缺少 `.env` 时，复制 `.env.example` 并填写模型参数。不要在屏幕共享中打开密钥文件。

### 系统环境变量

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `ANTHROPIC_API_KEY` | 无 | 模型服务密钥 |
| `ANTHROPIC_BASE_URL` | SDK 默认值 | 兼容接口地址 |
| `MINI_LLM_DEFAULT_MODEL` | `claude-sonnet-4-6` | 选择模型，需与接口匹配 |
| `MINI_CONFIG` | `~/.mini/config.toml` | 覆盖配置文件路径 |
| `MINI_HOST` | `127.0.0.1` | TCP 监听地址 |
| `MINI_PORT` | `7437` | TCP 监听端口 |
| `MINI_LOG_LEVEL` | `INFO` | 日志级别（DEBUG / INFO / WARNING / ERROR） |
| `MINI_LOG_FILE` | `~/.mini/logs/core.log` | 日志文件路径（留空则仅输出 stderr） |
| `MINI_LOG_FORMAT` | `text` | 日志格式（`text` 或 `json`） |

---

## 开发

```bash
uv run ruff check src tests scripts   # lint
uv run mypy src                       # 类型检查
uv run pytest tests/ -v               # 全量测试
uv run pytest tests/unit/ -v         # 仅单元测试（无需启动 daemon）

make docs                             # 重新生成 WIRE_PROTOCOL.md
make verify-s0                        # 完整验证（lint + 类型 + 测试 + 协议同源检查）
```

---

## 日志

```bash
tail -f ~/.mini/logs/core.log
```

---

## 常见错误

| 报错 | 原因 | 处理 |
|------|------|------|
| `core already running at 127.0.0.1:7437` | 已有守护进程在运行 | `uv run mini core stop` |
| `core not running` | 未启动守护进程 | `uv run mini-core` |
| `Address already in use` | 端口被其他进程占用 | `MINI_PORT=8000 uv run mini-core` |
| `Config error: MINI_PORT must be an integer` | `.env` 或环境变量中端口值非整数 | 检查 `MINI_PORT` 的值 |
