from __future__ import annotations

from collections.abc import Awaitable, Callable

from pydantic import BaseModel

type EventHandler = Callable[[BaseModel], Awaitable[None]]
type Unsubscribe = Callable[[], None]


class EventBus:
    # 每次注册都有独立标识，同一回调可被不同运行重复注册
    def __init__(self) -> None:
        self._subscribers: dict[object, tuple[str | None, EventHandler]] = {}

    @property
    # 返回当前仍然有效的订阅数
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    # 可按运行限定事件范围，省略 run_id 时保留守护进程的全局订阅语义
    def subscribe(self, handler: EventHandler, *, run_id: str | None = None) -> Unsubscribe:
        key = object()
        self._subscribers[key] = run_id, handler

        # 只释放本次注册，重复调用无副作用
        def unsubscribe() -> None:
            self._subscribers.pop(key, None)

        return unsubscribe

    # 使用有序快照，回调内增删订阅仅影响下一次发布
    async def publish(self, event: BaseModel) -> None:
        event_run = getattr(event, "run_id", None)
        for scope, handler in tuple(self._subscribers.values()):
            if scope is None or scope == event_run:
                await handler(event)
