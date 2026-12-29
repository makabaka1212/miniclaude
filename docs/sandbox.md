# 断网命令执行与验收记录

## Linux 受控演示

Core 只连接指定的 Unix 套接字。独立服务持有 Docker 权限，只接受命令、时限、项目快照三个字段。访客无法传递镜像、挂载、网络、用户或启动参数。不要把 Docker 套接字挂到 Core、网关或作业容器中。只在专用、受信任的机器上管理该服务和本地镜像。

在仓库根目录用有 Docker 权限的服务账号构建镜像。创建套接字目录时设置组为 Core 容器使用的 10001，并让新套接字继承组。服务需要 Python 3.11 以上。

```sh
docker build -t miniclaude-sandbox:batch3 deploy/sandbox
sudo install -d -m 2750 -o "$(id -u)" -g 10001 /run/miniclaude-sandbox
python3 deploy/sandbox_service.py --socket /run/miniclaude-sandbox/execute.sock
```

保持执行服务运行。另开终端，按 README 准备模型配置后启动工作台。

```sh
docker compose -f compose.yaml -f deploy/compose.sandbox.yaml up -d --build
```

原生 Linux 启动时可直接给 Core 设置 `MINI_SANDBOX_SOCKET=/run/miniclaude-sandbox/execute.sock`。套接字文件权限为 0660，目录对 Core 只读。默认 Compose 不提供命令服务。服务未配置、镜像不存在或隔离启动失败时，页面会提示错误。没有本机 Shell 备用路径。断线或结果不明时不自动重跑。

## 当前边界

- 每条命令使用全新的容器。无宿主卷、无外网、只读根目录、非特权用户 10001，移除全部 capabilities 并禁止提权。容器不接收模型配置、会话记录和其他项目。命令只能携带当前会话的普通文件与目录，退出后不保留后台进程。
- 默认 1 CPU、512 MiB 内存、64 个进程，临时目录和项目目录各 32 MiB。命令默认 60 秒，最长 120 秒，受服务端上限约束。合并标准输出和标准错误，最多 64 KiB，超出时显示截断。用 `python3 deploy/sandbox_service.py --help` 查看资源参数。
- 此阶段同步快照最多 512 项、2 MiB 文件内容、32 层目录。保留相对名称和字节内容，不保留权限位、时间戳或临时目录。拒绝隐藏项、链接、特殊设备和非规范路径。预装 Python 与 pytest，关闭缓存写入。未开放外网安装或沙箱复用。
- 正常结束的命令即使退出码非零也可能改动文件。Core 校验完整回执、原快照与新文件树后才切换目录。超时、丢失回执或有不支持的文件时，丢弃本次快照。Bash 与写文件工具分别授权。
- 本轮使用 Docker Desktop 的 Linux 容器和 runc。部署方可在已配置对应运行时的专用主机上选择 `--runtime runsc`。运行时不可用时禁止降级。未验证 runsc、公网负载或生产隔离强度。

## 本地脱敏验收

构建上述镜像后，在已安装 Web 测试依赖的环境执行 `MINI_TEST_SANDBOX=1 python -m pytest tests/web/test_sandbox.py -q`。Windows PowerShell 先执行 `$env:MINI_TEST_SANDBOX='1'`。测试进程直接调用可信服务的执行入口，使用模拟模型，未发送外部模型请求。

| 检查 | 实测结果 |
| --- | --- |
| 审批与工作区 | 拒绝后原文件保留。始终拒绝写文件、单独允许 Bash 后，当前 README.md 改变，文件接口与读取工具一致，另一副本未变 |
| 输出与状态 | 真实退出码 0 和 7 均可回看。128 字节测试上限触发截断，敏感值被隐藏 |
| 容器隔离 | UID 10001，只有 lo 网卡，根只读，未发现模型环境变量、密钥挂载或 Docker 套接字 |
| 资源约束 | 容器内读取到 0.5 CPU、256 MiB、32 进程。1 MiB 临时空间实际写满后收到 ENOSPC |
| 进程清理 | 后台进程超时返回 124，主动取消与超时均未回写临时文件，按唯一名称检查无运行中的容器 |
| 通信失败 | 模拟断线、无效路径和无效回执，原文件保留，执行器未重试 |
