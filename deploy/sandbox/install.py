"""仅在断网命令容器中执行的项目安装器。"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


# 安装纯 Python wheel 到项目目录，锁文件只记录已实际安装的版本
def install_python(package: dict[str, str], archive: Path) -> None:
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "pip",
            "--isolated",
            "--disable-pip-version-check",
            "--no-cache-dir",
            "--no-input",
            "install",
            "--no-index",
            "--no-deps",
            "--no-compile",
            "--upgrade",
            "--target",
            "python_packages",
            str(archive),
        ],
        check=True,
    )
    lock = Path("requirements.lock")
    lines = lock.read_text().splitlines() if lock.exists() else []
    prefix = package["name"] + "=="
    lines = [line for line in lines if not line.startswith(prefix)]
    lines.append(prefix + package["version"] + " --hash=sha256:" + package["digest"])
    lock.write_text("\n".join(sorted(lines)) + "\n")


# 禁用脚本和二进制链接，制品与锁定记录均采用项目相对路径
def install_node(package: dict[str, str], archive: Path) -> None:
    vendor = Path("vendor")
    vendor.mkdir(exist_ok=True)
    dest = vendor / archive.name
    dest.write_bytes(archive.read_bytes())
    if not Path("package.json").exists():
        Path("package.json").write_text('{"name":"demo","private":true}\n')
    subprocess.run(
        [
            "npm",
            "install",
            "--offline",
            "--ignore-scripts",
            "--no-bin-links",
            "--no-audit",
            "--no-fund",
            "--save-exact",
            "--package-lock=true",
            "./" + str(dest),
        ],
        check=True,
    )
    installed = json.loads((Path("node_modules") / package["name"] / "package.json").read_bytes())
    if installed.get("version") != package["version"]:
        raise ValueError("installed version mismatch")


# 只接受执行服务在标准输入中传来的已验证制品
def main() -> None:
    package = json.load(sys.stdin)
    with tempfile.TemporaryDirectory(dir="/tmp") as staging:
        os.environ["HOME"] = staging
        os.environ.pop("PYTHONPATH", None)
        archive = Path(staging) / package["filename"]
        archive.write_bytes(base64.b64decode(package["data"], validate=True))
        if package["manager"] == "pip":
            install_python(package, archive)
        else:
            install_node(package, archive)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode) from None
    except (ValueError, OSError):
        raise SystemExit("依赖安装失败，未提交变更。") from None
