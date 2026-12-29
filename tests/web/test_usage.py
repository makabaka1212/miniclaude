from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from mini_claude.core.llm import provider
from mini_claude.core.llm.types import UsageStats
from mini_claude.web import usage
from mini_claude.web.core import DemoCore
from mini_claude.web.model import RuntimeModel
from mini_claude.web.store import DemoStore

MODEL = "deepseek-flash"


# 模拟第一步断流、重试读取文件和第二步回答，初始流不提供可结算用量
@asynccontextmanager
async def stream(number: int) -> AsyncIterator[Any]:
    # 只在最终回答阶段输出文本
    async def chunks() -> AsyncIterator[str]:
        if number == 1:
            raise httpx.ReadError("offline")
        if number == 3:
            yield "已读取"

    read = SimpleNamespace(type="tool_use", name="read_file", input={"path": "README.md"}, id="t")
    final = SimpleNamespace(
        stop_reason="tool_use" if number == 2 else "end_turn",
        content=[read] if number == 2 else [],
        usage=UsageStats(input_tokens=100, output_tokens=10, cache_read_input_tokens=40),
    )
    yield SimpleNamespace(
        text_stream=chunks(),
        request_id=f"provider-{number}",
        get_final_message=AsyncMock(return_value=final),
    )


# 功能：逐次登记模型重试和工具续轮，重放与幂等提交不会重复计数
# 设计：真实 Core 与模型适配器只替换 SDK 流，核对匿名历史、事件和内部尝试记录
async def test_attempts_across_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(provider, "_RETRY_BACKOFF_S", (0, 0, 0))
    client = MagicMock()
    client.messages.stream.side_effect = [stream(i) for i in (1, 2, 3)]
    runtime = RuntimeModel(provider.AnthropicProvider(MODEL, client), MODEL, "live", True)
    core = DemoCore(tmp_path, "key", runtime=runtime)
    try:
        token = core.store.guest()
        owner = core.store.owner(token)
        sid = core.store.create(owner)
        base = {"key": "key", "token": token, "sid": sid}
        submit = dict(base, op="submit", message={"client_msg_id": "a", "content": "私有问题"})
        rid = (await core.dispatch(submit))["run_id"]
        await core.tasks[rid]
        assert (await core.dispatch(submit))["run_id"] == rid
        history = await core.dispatch(dict(base, op="history"))
        run = history["runs"][0]
        assert run["status"] == "committed"
        assert run["usage"] == {
            "calls": 3,
            "pending": 1,
            "input_tokens": 280,
            "output_tokens": 20,
            "cache_read_input_tokens": 80,
        }
        for _ in range(2):
            watch = await core.dispatch(dict(base, op="watch", rid=rid))
            assert watch["usage"] == run["usage"]
            public = json.dumps([watch, history])
            assert all(
                word not in public for word in ("cost_nano", "provider-", "tier", "estimated_cny")
            )
        assert client.messages.stream.call_count == 3
        rows = core.store.db.execute(
            "SELECT step,attempt,provider_id,ordinary FROM model_attempts ORDER BY step,attempt"
        )
        assert list(map(tuple, rows)) == [
            (1, 1, "provider-1", None),
            (1, 2, "provider-2", 100),
            (2, 1, "provider-3", 100),
        ]
    finally:
        await core.close()


# 功能：按北京时间跨月计费，重复回执、访客过期和重启均不改变已结算的匿名记录
# 设计：合成超过参考额的高峰请求，跨月模拟低峰、未知模型与无回执，再移除会话
def test_anonymous_monthly_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start = datetime(2026, 12, 31, 11, 59, tzinfo=usage.BEIJING)
    monkeypatch.setattr(usage, "now", lambda: start)
    monkeypatch.setenv("MINI_WEB_HOLIDAYS", "2027-01-01")
    store = DemoStore(tmp_path)
    owner = store.owner(store.guest())
    sid = store.create(owner)
    ledger = usage.UsageLedger(store.db, deepseek=True)
    rid, _ = store.reserve(owner, sid, "1", "私有问题")
    receipt = ledger.start(rid, 1, 1, MODEL)
    receipt("first", UsageStats(16_000_000, 1000, 500, 100))
    receipt("duplicate", UsageStats(1, 1))
    store.finish(rid, "failed")
    december = usage.monthly(store.db, "2026-12")
    assert december["estimated_cny"] == "32.00822"
    assert december["calls"] == 1 and december["input_tokens"] == 16_000_600
    another, fresh = store.reserve(owner, sid, "2", "超出参考额后仍然运行")
    assert fresh
    ledger.start(another, 1, 1, MODEL)("second", UsageStats(100, 0))
    assert usage.monthly(store.db, "2026-12")["estimated_cny"] == "32.00842"
    start = datetime(2027, 1, 1, 0, 0, tzinfo=usage.BEIJING)
    ledger.start(another, 2, 1, MODEL)(None, UsageStats(1_000_000, 0))
    start = start.replace(hour=10)
    ledger.start(another, 3, 1, MODEL)(None, UsageStats(0, 1_000_000))
    ledger.start(another, 4, 1, "unknown")(None, UsageStats(12, 8))
    ledger.start(another, 5, 1, MODEL)
    january = usage.monthly(store.db, "2027-01")
    assert january["calls"] == 4 and january["estimated_cny"] == "5"
    assert january["pending"] == 1 and january["unpriced"] == 1
    assert not any(
        "私有问题" in str(tuple(row)) for row in store.db.execute("SELECT * FROM model_attempts")
    )
    store.db.close()
    store = DemoStore(tmp_path)
    assert store.check_run(owner, another) == "interrupted"
    store.db.executescript(
        "DELETE FROM events; DELETE FROM runs; DELETE FROM sessions; DELETE FROM guests;"
    )
    store.guest()
    assert usage.monthly(store.db, "2027-01") == january
    assert usage.monthly(store.db, "2026-12")["estimated_cny"] == "32.00842"
    store.db.close()
