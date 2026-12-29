from __future__ import annotations

import codecs
import os
import re
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Any

from mini_claude.core.bus.envelope import HandlerError
from mini_claude.web.cart import CART, COMMAND
from mini_claude.web.node_demo import NODE
from mini_claude.web.quota import COMMIT, Quota, QuotaExceeded, usage

MAX_BYTES = 32 * 1024
MAX_ENTRIES = 256
TRUNCATED = "\n…（内容已截断）"

TEMPLATES = [
    {
        "id": "ember",
        "name": "Ember Notes",
        "summary": "排查空笔记库启动失败",
        "prompt": "请创建任务，检查 Ember Notes 空笔记库启动失败的原因。阅读源码和测试，"
        "核对项目配置，给出修复建议、Python 版本和验证命令。",
    },
    {
        "id": "cart",
        "name": "Python 购物车",
        "summary": "复现折扣错误，审阅修复并运行原测试",
        "prompt": f"请先运行 {COMMAND} 复现购物车折扣错误，结合失败断言和源码定位原因。"
        "只修改 cart.py，保留原测试，再用相同命令复测并对比结果。",
    },
    {
        "id": "node",
        "name": "Node.js 活动看板",
        "summary": "测试名额计算并生成静态 HTML",
        "prompt": "请检查当前项目的 is-number 依赖，缺少时从受控源安装 7.0.0。"
        "分别执行 npm test 和 npm run build，测试失败也继续构建。"
        "请分别报告结果，并核对 dist/index.html。",
    },
]
# 信任的模板只包含普通 UTF-8 文本，每个新会话单独落盘
EMBER = {
    "README.md": "# Ember Notes\n运行 python -m ember，使用 python -m pytest 验证测试。",
    "pyproject.toml": '[project]\nname = "ember-notes"\nrequires-python = ">=3.12"\n',
    "ember/__main__.py": "from .notes import first_note\n\nprint(first_note([]))\n",
    "ember/notes.py": "def first_note(notes: list[str]) -> str:\n    return notes[0]\n",
    "tests/test_notes.py": (
        "from ember.notes import first_note\n\n\ndef test_empty():\n"
        '    assert first_note([]) == "暂无笔记"\n'
    ),
}


# 在所有运行平台拒绝驱动器、网络路径、设备别名和非规范相对路径
def parts(path: str) -> list[str]:
    if path == ".":
        return []
    names = path.split("/")
    if len(path) > 1024 or any(
        not name
        or (
            name.startswith(".")
            and path not in {"node_modules/dayjs/.editorconfig", "node_modules/.package-lock.json"}
        )
        or name.endswith((" ", "."))
        or PureWindowsPath(name).is_reserved()
        or re.search(r'[\\:<>"|?*\x00-\x1f]', name)
        for name in names
    ):
        raise ValueError("invalid workspace path")
    return names


# 工作区内不得出现符号链接、目录联接、硬链接或特殊设备
def inspect_path(path: Path) -> os.stat_result:
    info = path.lstat()
    if path.is_junction() or not (
        stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    ):
        raise ValueError("unsupported workspace entry")
    return info


# 只处理服务端生成的会话目录，重试时允许部分路径已经删除
def remove_session(root: Path, sid: str) -> None:
    if not re.fullmatch("[0-9a-f]{32}", sid):
        raise ValueError("invalid session id")
    with COMMIT:
        for parent in (root / "workspaces", root / "sessions"):
            try:
                inspect_path(parent)
            except FileNotFoundError:
                continue
            targets = [parent / sid]
            if parent.name == "workspaces":
                targets.append(parent / (".previous-" + sid))
                targets.extend(parent.glob(".incoming-" + sid + "-*"))
            for target in targets:
                try:
                    inspect_path(target)
                except FileNotFoundError:
                    continue
                shutil.rmtree(target)


class Workspace:
    # 唯一存储键由已核验归属的服务端会话编号构成
    def __init__(self, root: Path, sid: str, template: str, quota: Quota | None = None) -> None:
        if not re.fullmatch("[0-9a-f]{32}", sid):
            raise ValueError("invalid session id")
        self.root = root / "workspaces" / sid
        self.template = template
        self.quota = quota or Quota.configured()

    @contextmanager
    # 只有数据库提交成功才保留新目录，创建失败不清理既有的同名目录
    def provision(self) -> Iterator[None]:
        with COMMIT, self.create_files():
            yield

    @contextmanager
    # 模板未通过容量校验或数据库提交失败时回滚整个新副本
    def create_files(self) -> Iterator[None]:
        templates = {"blank": {}, "ember": EMBER, "cart": CART, "node": NODE}
        if self.template not in templates:
            raise HandlerError(422, "INVALID_TEMPLATE")
        created = False
        try:
            self.root.parent.mkdir(exist_ok=True)
            inspect_path(self.root.parent)
            self.root.mkdir(mode=0o700)
            created = True
            for name, content in templates[self.template].items():
                target = self.root.joinpath(*parts(name))
                target.parent.mkdir(exist_ok=True, parents=True)
                target.write_text(content, encoding="utf-8", newline="\n")
            self.quota.enforce(self.root, 0, usage(self.root))
            yield
        except BaseException as exc:
            if created:
                shutil.rmtree(self.root)
            if isinstance(exc, QuotaExceeded):
                raise HandlerError(409, exc.code.upper()) from None
            if isinstance(exc, OSError):
                raise HandlerError(503, "WORKSPACE_UNAVAILABLE") from None
            raise

    # 逐级核验目录，浏览器和 Agent 共享相同的读取边界
    def view(self, path: str = ".") -> dict[str, Any]:
        try:
            inspect_path(self.root.parent)
            target = self.root
            info = inspect_path(target)
            for name in parts(path):
                target = target / name
                info = inspect_path(target)
            if stat.S_ISDIR(info.st_mode):
                entries = []
                for child in target.iterdir():
                    try:
                        parts(child.name)
                        child_info = inspect_path(child)
                    except (OSError, ValueError):
                        continue
                    entries.append(
                        {"name": child.name, "directory": stat.S_ISDIR(child_info.st_mode)}
                    )
                    if len(entries) > MAX_ENTRIES:
                        break
                return {
                    "kind": "directory",
                    "path": path,
                    "entries": sorted(
                        entries[:MAX_ENTRIES], key=lambda e: (not e["directory"], e["name"])
                    ),
                    "truncated": len(entries) > MAX_ENTRIES,
                }
            with target.open("rb") as file:
                data = file.read(MAX_BYTES + 1)
            meta = {"path": path, "size": info.st_size}
            cut = len(data) > MAX_BYTES
            try:
                content = codecs.getincrementaldecoder("utf-8")(errors="strict").decode(
                    data[:MAX_BYTES], final=not cut
                )
                if not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", content):
                    return {**meta, "kind": "text", "content": content, "truncated": cut}
            except UnicodeDecodeError:
                pass
            return {**meta, "kind": "binary"}
        except (OSError, ValueError):
            raise HandlerError(404, "NOT_FOUND") from None
