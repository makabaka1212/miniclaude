"""
End-to-end integration test for the S1 agent pipeline.

Requires MINI_TEST_LIVE=1 and a real ANTHROPIC_API_KEY.
Run explicitly:
    MINI_TEST_LIVE=1 uv run pytest tests/integration/test_run_e2e.py -v
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from dotenv import dotenv_values

from mini_claude.core.config import get_config
from mini_claude.core.runner import AgentRunner

pytestmark = pytest.mark.integration


@pytest.fixture()
# 在临时目录中创建只供本次验证读取的样例
def sample_file(tmp_path: Path) -> Path:
    f = tmp_path / "sample.txt"
    f.write_text(
        "# Test Document\n\nThe magic number mentioned in this file is 7391.\n",
        encoding="utf-8",
    )
    return f


@pytest.mark.skipif(os.environ.get("MINI_TEST_LIVE") != "1", reason="需显式开启真实 API 验证")
# 功能：验证终端 Agent 使用已配置模型读取真实样例，并在事件记录中保存结果
# 设计：限制为只读工具并隔离个人上下文，核对模型能否找回问题中未提供的数字
async def test_run_e2e_reads_file_and_succeeds(
    sample_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_path = Path(__file__).resolve().parents[2] / ".env"
    for name, value in dotenv_values(env_path, interpolate=False).items():
        if value and name not in os.environ and (
            name in {"ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"} or name.endswith("_LLM_DEFAULT_MODEL")
        ):
            monkeypatch.setenv(name, value)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.skip("ANTHROPIC_API_KEY not set")

    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    goal = (
        "Use the read_file tool to read the file 'sample.txt' "
        "and report the magic number it mentions."
    )
    runs_dir = tmp_path / "runs"

    config = get_config()
    config.agent.max_steps = 5

    runner = AgentRunner(config, runs_dir=runs_dir)
    outcome = await runner.run_and_capture(goal, tool_whitelist=["read_file"])
    assert "7391" in outcome.result

    # ── events.jsonl must exist ──────────────────────────────────────────────
    jsonl_files = list(runs_dir.rglob("events.jsonl"))
    assert len(jsonl_files) == 1, "expected exactly one events.jsonl"

    events = [
        json.loads(line)
        for line in jsonl_files[0].read_text(encoding="utf-8").splitlines()
        if line
    ]
    types = [e["type"] for e in events]

    # ── event sequence assertions (from §6.4) ────────────────────────────────
    assert types[0] == "run.started"
    assert types[-1] == "run.finished"
    assert "step.started" in types
    assert "tool.call_started" in types
    assert "tool.call_finished" in types
    assert "llm.usage" in types

    # ── run completed successfully ────────────────────────────────────────────
    finished = events[-1]
    assert finished["status"] == "success", (
        f"run finished with status={finished['status']!r}, reason={finished.get('reason')!r}"
    )

    # ── read_file was actually invoked ────────────────────────────────────────
    tool_starts = [e for e in events if e["type"] == "tool.call_started"]
    assert any(e["tool_name"] == "read_file" for e in tool_starts), (
        "expected at least one read_file tool call"
    )

    # ── run_id is consistent across the event stream ─────────────────────────
    run_id = events[0]["run_id"]
    assert all(e["run_id"] == run_id for e in events), "run_id must be the same in every event"

    # ── LLM cache stats are present ──────────────────────────────────────────
    usage_events = [e for e in events if e["type"] == "llm.usage"]
    assert len(usage_events) >= 1
    for ue in usage_events:
        assert "input_tokens" in ue
        assert "output_tokens" in ue
        assert "cache_read_input_tokens" in ue
