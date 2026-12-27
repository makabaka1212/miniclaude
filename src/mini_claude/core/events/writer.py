from __future__ import annotations

import logging
from pathlib import Path
from typing import IO

from pydantic import BaseModel

from mini_claude.core.events.bus import EventBus, Unsubscribe

logger = logging.getLogger(__name__)


class EventWriter:
    # 跟踪记录器持有的所有订阅，退出上下文时统一释放
    def __init__(self, path: Path) -> None:
        self._path = path
        self._file: IO[str] | None = None
        self._subscriptions: list[Unsubscribe] = []

    # 打开事件文件（追加模式），供 async with 使用
    async def __aenter__(self) -> EventWriter:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(self._path, "a", encoding="utf-8")
        return self

    # 关闭事件文件
    async def __aexit__(self, *args: object) -> None:
        for unsubscribe in self._subscriptions:
            unsubscribe()
        self._subscriptions.clear()
        if self._file is not None:
            self._file.close()
            self._file = None

    # 将事件序列化为 JSON 行并写入文件，写入失败时记录日志但不抛出异常
    async def handle(self, event: BaseModel) -> None:
        if self._file is None:
            return
        try:
            self._file.write(event.model_dump_json() + "\n")
            self._file.flush()
        except (OSError, ValueError) as e:
            logger.error("EventWriter: failed to write event: %s", e)

    # 将订阅生命周期绑定到文件，允许调用方提前退订
    def subscribe(self, bus: EventBus, *, run_id: str | None = None) -> Unsubscribe:
        unsubscribe = bus.subscribe(self.handle, run_id=run_id)
        self._subscriptions.append(unsubscribe)
        return unsubscribe
