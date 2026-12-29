"""会话容器的入口。只有普通项目文件和受限输出能离开容器。"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path("/work")
MAX_BYTES = 2 * 1024 * 1024
MAX_ENTRIES = 512


# 导入临时项目，目录和文件均由执行器重新创建
def materialize(files: dict[str, str | None]) -> None:
    remaining = MAX_BYTES
    if len(files) > MAX_ENTRIES:
        raise ValueError
    for name, value in sorted(files.items()):
        if not name or any(not part or part.startswith(".") for part in name.split("/")):
            raise ValueError
        target = ROOT / name
        if value is None:
            target.mkdir(parents=True, exist_ok=True)
        else:
            data = base64.b64decode(value, validate=True)
            remaining -= len(data)
            if remaining < 0:
                raise ValueError
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)


# 仅在没有存活的子进程时导出，拒绝链接、设备及越界快照
def snapshot() -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    remaining = MAX_BYTES
    stack = [ROOT]
    while stack:
        with os.scandir(stack.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                name = path.relative_to(ROOT).as_posix()
                if len(result) >= MAX_ENTRIES or len(name) > 1024 or entry.name.startswith("."):
                    raise ValueError
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    result[name] = None
                    stack.append(path)
                elif (
                    stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= remaining
                ):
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
    while line := sys.stdin.buffer.readline(6 * 1024 * 1024 + 1):
        if not line.endswith(b"\n"):
            raise ValueError
        request = json.loads(line)
        execute(request)
        del request


# 命令之间清空执行副本，以 Core 已提交的持久工作区为准
def execute(request: dict) -> None:
    for path in ROOT.iterdir():
        if path.is_symlink() or not path.is_dir():
            path.unlink()
        else:
            shutil.rmtree(path)
    materialize(request["files"])
    start = time.monotonic()
    timeout = min(120, max(1, int(request["timeout"])))
    limit = min(65536, max(64, int(request["output_limit"])))
    output = bytearray()
    truncated = expired = False
    with (
        subprocess.Popen(
            ["/bin/bash", "--noprofile", "--norc", "-c", request["command"]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            cwd=ROOT,
            env={
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "HOME": "/tmp",
                "LANG": "C.UTF-8",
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
    result = {
        "exit_code": 124 if expired else code,
        "timeout": expired,
        "truncated": truncated,
        "output": output.decode("utf-8", errors="replace"),
        "elapsed_ms": round((time.monotonic() - start) * 1000),
        "files": None,
    }
    if clean and not expired:
        try:
            result["files"] = snapshot()
        except (ValueError, OSError):
            pass
    print(json.dumps(result, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    run()
