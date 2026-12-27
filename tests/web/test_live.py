from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mini_claude.web.app import ORIGIN, create_app

HEADERS = {"Origin": ORIGIN, "X-Mini-Request": "local"}


# 使用人工编写的样例走完提交、流式输出和单次审批，不打印模型原始消息
def run_turn(c: TestClient, sid: str, request_id: str, content: str) -> list[dict[str, Any]]:
    response = c.post(
        f"/api/sessions/{sid}/messages", json={"content": content, "client_msg_id": request_id}
    )
    assert response.status_code == 202
    rid = response.json()["run_id"]
    events: list[dict[str, Any]] = []
    handled = set()
    with c.websocket_connect(f"ws://127.0.0.1:8000/ws/runs/{rid}", headers=HEADERS) as ws:
        while True:
            frame = ws.receive_json()
            events.extend(frame["events"])
            pending = frame["pending"]
            if pending and pending["aid"] not in handled:
                assert pending["path"] == "pyproject.toml"
                aid = pending["aid"]
                handled.add(aid)
                result = c.post(f"/api/runs/{rid}/approvals/{aid}", json={"decision": "allow_once"})
                assert result.is_success
            if frame["done"]:
                break
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert events[-1]["type"] == "run.committed"
    assert any(e["type"] == "llm.token" for e in events)
    assert any(e["type"] == "llm.usage" for e in events)
    print("Live model events", len(events), "approvals", len(handled))
    return events


@pytest.mark.skipif(os.environ.get("MINI_TEST_LIVE") != "1", reason="需显式开启真实 API 验证")
# 功能：通过真实模型验证任务、工具授权、流式回答和历史追问
# 设计：使用隔离的临时目录和内置样例文件，第二轮查询只能从第一轮找到的标记
def test_live_model(tmp_path: Path, free_port: int) -> None:
    app = create_app(tmp_path, port=free_port, mode="live", env_file=Path(".env"))
    with TestClient(app, base_url=ORIGIN, headers=HEADERS) as c:
        assert c.get("/api/model").json()["mode"] == "live"
        assert c.post("/api/guest").is_success
        sid = c.post("/api/sessions").json()["session_id"]
        events = run_turn(
            c,
            sid,
            "1",
            "本次标记为 Ember72。请先创建一个任务，使用 read_file 分别读取 README.md 和 "
            "pyproject.toml，更新任务后用一句话告诉我 Python 最低版本和启动命令。",
        )
        assert any(e["type"] == "permission.granted" for e in events)
        assert any(e["data"].get("task") for e in events)
        run_turn(c, sid, "2", "上一条消息里的标记是什么？只回复该标记，不要调用工具。")
        turns = c.get(f"/api/sessions/{sid}").json()["runs"]
        assert "3.12" in turns[0]["answer"] and "python -m ember" in turns[0]["answer"]
        assert "Ember72" in turns[1]["answer"]
