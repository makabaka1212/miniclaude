"""会话容器的入口。只有普通项目文件和受限输出能离开容器。"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path("/work")
MAX_BYTES = 2 * 1024 * 1024
MAX_ENTRIES = 32768
CHUNK = 512 * 1024


# 导入临时项目，目录和文件均由执行器重新创建
def materialize(files: dict[str, str | None]) -> None:
    remaining = MAX_BYTES
    if len(files) > MAX_ENTRIES:
        raise ValueError
    for name, value in sorted(files.items()):
        if not name or any(not part or part.startswith(".") for part in name.split("/")):
            if name not in {"node_modules/dayjs/.editorconfig", "node_modules/.package-lock.json"}:
                raise ValueError
        target = ROOT / name
        if value is None:
            target.mkdir(parents=True, exist_ok=True)
        elif value.startswith("@"):
            if target.is_symlink() or not target.is_file() or reference(target) != value:
                raise ValueError
        else:
            data = base64.b64decode(value, validate=True)
            remaining -= len(data)
            if remaining < 0:
                raise ValueError
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)


# 逐块计算内容标识，不在容器内复制大文件
def reference(path: Path) -> str:
    with path.open("rb") as data:
        return f"@{path.stat().st_size}:" + hashlib.file_digest(data, "sha256").hexdigest()


# 仅在没有存活的子进程时导出，拒绝链接、设备及越界快照
def snapshot() -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    remaining = MAX_BYTES
    stack = [ROOT]
    while stack:
        with os.scandir(stack.pop()) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                path = Path(entry.path)
                name = path.relative_to(ROOT).as_posix()
                if (
                    len(result) >= MAX_ENTRIES
                    or len(name) > 1024
                    or (
                        entry.name.startswith(".")
                        and name
                        not in {
                            "node_modules/dayjs/.editorconfig",
                            "node_modules/.package-lock.json",
                        }
                    )
                ):
                    raise ValueError
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    result[name] = None
                    stack.append(path)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    if info.st_size > os.statvfs(ROOT).f_blocks * os.statvfs(ROOT).f_frsize:
                        raise ValueError
                    if info.st_size > min(remaining, CHUNK):
                        result[name] = reference(path)
                    else:
                        remaining -= info.st_size
                        result[name] = base64.b64encode(path.read_bytes()).decode("ascii")
                else:
                    raise ValueError
    return result


# 在隔离 PID 命名空间内回收命令树，后台进程不能在导出时继续写文件
def quiescent() -> bool:
    for _ in range(20):
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return True
        for entry in os.scandir("/proc"):
            if entry.name.isdecimal() and int(entry.name) > 1:
                try:
                    os.kill(int(entry.name), signal.SIGKILL)
                except ProcessLookupError:
                    pass
        time.sleep(0.01)
    return False


# 只允许作为专用容器 PID 1 运行，清空环境并限制日志内存
def run() -> None:
    if (
        sys.platform != "linux"
        or os.getpid() != 1
        or os.getuid() != 10001
        or Path.cwd() != ROOT
        or not os.path.ismount(ROOT)
        or not os.path.ismount("/tmp")
    ):
        raise SystemExit(125)
    # 禁止非特权子进程通过 proc 重新打开控制通道
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:
        raise SystemExit(125)
    print('{"started":true}', flush=True)
    while line := sys.stdin.buffer.readline(24 * 1024 * 1024 + 1):
        if not line.endswith(b"\n"):
            raise ValueError
        request = json.loads(line)
        if "transfer" in request:
            try:
                result = transfer(request["transfer"])
            except OSError as exc:
                result = {"ok": False, "quota": exc.errno == 28}
            print(json.dumps(result), flush=True)
        else:
            execute(request)
        del request


# 命令之间清空执行副本，以 Core 已提交的持久工作区为准
def reset() -> None:
    for path in ROOT.iterdir():
        if path.is_symlink() or not path.is_dir():
            path.unlink()
        else:
            shutil.rmtree(path)


# 分片只在空闲实例上读写当前副本，逐级拒绝链接或越界名称
def transfer(request: dict) -> dict:
    action = request["action"]
    if action == "reset":
        reset()
        return {"ok": True}
    target = ROOT
    for part in request["name"].split("/"):
        if not part or part.startswith("."):
            raise ValueError
        target /= part
        if target.is_symlink():
            raise ValueError
    if action == "put":
        block = base64.b64decode(request["data"], validate=True)
        if len(block) > CHUNK:
            raise ValueError
        target.parent.mkdir(exist_ok=True, parents=True)
        with target.open("ab") as output:
            output.write(block)
        return {"ok": True}
    if action == "get" and target.is_file() and target.stat().st_nlink == 1:
        with target.open("rb") as data:
            data.seek(request["offset"])
            return {"ok": True, "data": base64.b64encode(data.read(CHUNK)).decode()}
    raise ValueError


# 导入小文件并核对分片，所有内容完整后再运行命令
def execute(request: dict) -> None:
    if not any(value and value.startswith("@") for value in request["files"].values()):
        reset()
    try:
        materialize(request["files"])
    except OSError as exc:
        if exc.errno != 28:
            raise
        print(
            json.dumps(
                dict(
                    files=None,
                    timeout=False,
                    output="",
                    exit_code=1,
                    elapsed_ms=0,
                    truncated=False,
                    quota=True,
                )
            ),
            flush=True,
        )
        return
    start = time.monotonic()
    timeout = min(120, max(1, int(request["timeout"])))
    limit = min(65536, max(64, int(request["output_limit"])))
    output = bytearray()
    truncated = expired = False
    package = request.get("package")
    args = ["/bin/bash", "--noprofile", "--norc", "-c", request["command"]]
    if package:
        args = [sys.executable, "-I", "-B", "/opt/install.py"]
    with (
        installer_input(package) as source,
        subprocess.Popen(
            args,
            stdin=source,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            cwd=ROOT,
            env={
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "HOME": "/tmp",
                "LANG": "C.UTF-8",
                "PYTHONPATH": "/work/python_packages",
                "NODE_PATH": "/opt/node_modules",
                "PIP_NO_INDEX": "1",
                "NPM_CONFIG_OFFLINE": "true",
                "NPM_CONFIG_UPDATE_NOTIFIER": "false",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "PYTEST_ADDOPTS": "-p no:cacheprovider",
            },
        ) as process,
        selectors.DefaultSelector() as selector,
    ):
        assert process.stdout
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            left = timeout - (time.monotonic() - start)
            if left <= 0:
                expired = True
                process.kill()
                break
            if not selector.select(min(left, 0.05)):
                if process.poll() is not None:
                    break
                continue
            data = os.read(process.stdout.fileno(), 65536)
            if not data:
                try:
                    process.wait(timeout=left)
                except subprocess.TimeoutExpired:
                    expired = True
                    process.kill()
                break
            room = limit - len(output)
            if len(data) > room:
                truncated = True
            output.extend(data[:room])
        code = process.wait()
    clean = quiescent()
    quota = os.statvfs(ROOT).f_bavail == 0 and (code != 0 or b"No space left on device" in output)
    result = {
        "exit_code": 124 if expired else code,
        "timeout": expired,
        "truncated": truncated,
        "output": output.decode("utf-8", errors="replace"),
        "elapsed_ms": round((time.monotonic() - start) * 1000),
        "files": None,
        "quota": quota,
        "install_failed": bool(package and code),
        "package": (package["name"] + " " + package["version"]) if package else None,
    }
    if clean and not expired and not quota and not (package and code):
        try:
            result["files"] = snapshot()
        except (ValueError, OSError):
            pass
    print(json.dumps(result, ensure_ascii=True), flush=True)


# 只向固定的安装器传递制品，普通命令的标准输入始终为空
def installer_input(package: dict | None):
    if not package:
        return open(os.devnull, "rb")
    data = tempfile.TemporaryFile(dir="/tmp")
    data.write(json.dumps(package).encode())
    data.seek(0)
    return data


if __name__ == "__main__":
    run()
