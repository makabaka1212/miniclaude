from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from threading import RLock

GIB = 1024**3
COMMIT = RLock()
MESSAGES = {
    "workspace_quota": "当前工作区容量不足，请先删除不需要的文件。",
    "site_quota": "全站存储空间不足，请释放空间后再试。",
}


class QuotaExceeded(Exception):
    # 公开错误只携带配额层级，隐藏存储位置和其他会话的占用
    def __init__(self, code: str):
        super().__init__(MESSAGES[code])
        self.code = code


# 统计已分配的数据块，缺少块统计的平台按文件长度计费
def allocated(info: os.stat_result) -> int:
    blocks = getattr(info, "st_blocks", None)
    return int(blocks) * 512 if blocks is not None else info.st_size


# 只遍历实际目录，不跟随链接或联接点，停机和未清理的项目仍然计费
def usage(root: Path) -> int:
    total = 0
    stack = [root]
    while stack:
        directory = stack.pop()
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or directory.is_junction():
            raise ValueError("invalid storage directory")
        with os.scandir(directory) as children:
            for entry in children:
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    if not Path(entry.path).is_junction():
                        stack.append(Path(entry.path))
                else:
                    total += allocated(info)
    return total


@dataclass(frozen=True)
class Quota:
    workspace: int = GIB
    site: int = 10 * GIB

    # 无效配置应在接收流量前失败
    def __post_init__(self) -> None:
        if min(self.workspace, self.site) < 1:
            raise ValueError("quota must be positive")

    @classmethod
    # 单位为字节，允许在测试环境使用小额度
    def configured(cls) -> Quota:
        return cls(
            int(os.getenv("MINI_WORKSPACE_BYTES", GIB)), int(os.getenv("MINI_SITE_BYTES", 10 * GIB))
        )

    # 可用总量扣除其他工作区的实际占用，不预占空会话的额度
    def budget(self, root: Path) -> tuple[int, str]:
        other = 0
        for sibling in root.parent.iterdir():
            if sibling != root and not sibling.name.startswith(".incoming-"):
                other += usage(sibling)
        available = max(0, self.site - other)
        if self.workspace <= available:
            return self.workspace, "workspace_quota"
        return available, "site_quota"

    # 事务发布前检查最终实际占用，额度下调后仍允许原地释放空间
    def enforce(self, root: Path, previous: int, after: int) -> None:
        if after <= previous:
            return
        limit, code = self.budget(root)
        if after > limit:
            raise QuotaExceeded(code)
