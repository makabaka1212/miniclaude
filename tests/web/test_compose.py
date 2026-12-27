from __future__ import annotations

import json
import os
import subprocess
import time
from typing import Any

import httpx
import pytest
from websockets.sync.client import connect

BASE = "http://127.0.0.1:8080"
HEADERS = {"Origin": BASE, "X-Mini-Request": "local"}


# 仅在显式启用的本地部署测试中重启本项目的单个服务
def restart(service: str, c: httpx.Client) -> None:
    subprocess.run(
        ["docker", "compose", "restart", "--no-deps", service], check=True, timeout=30
    )
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        try:
            if c.get("/api/model").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.3)
    pytest.fail(f"{service} restart timed out")


# 读取一个批次，检查断线前后的序号，避免打印凭证和原始输出
def receive(ws: Any, events: list[dict[str, Any]]) -> dict[str, Any]:
    frame: dict[str, Any] = json.loads(ws.recv(timeout=45))
    for event in frame["events"]:
        assert event["seq"] == len(events) + 1
        events.append(event)
    return frame


@pytest.mark.skipif(
    os.environ.get("MINI_TEST_COMPOSE") != "1",
    reason="显式启用后才会调用真实模型并重启本地网关与 Core",
)
# 功能：在三容器环境验证反代、真实模型、审批、重连、提交与重启后幂等
# 设计：在等待审批的窗口重启网关，完成后重启 Core，沿用同一浏览器凭证查询原结果
def test_compose_live_restart() -> None:
    with httpx.Client(base_url=BASE, headers=HEADERS, trust_env=False, timeout=6) as c:
        assert "MiniClaude" in c.get("/").raise_for_status().text
        info = c.get("/api/model").raise_for_status().json()
        assert info["mode"] == "live"
        c.post("/api/guest").raise_for_status()
        sid = c.post("/api/sessions").raise_for_status().json()["session_id"]
        history = f"/api/sessions/{sid}"
        message = {
            "content": "创建任务，分别调用 read_file 读取 README.md 和 pyproject.toml。"
            "更新任务后只回答项目启动命令和最低 Python 版本。",
            "client_msg_id": "compose-live-1",
        }
        rid = c.post(history + "/messages", json=message).raise_for_status().json()["run_id"]
        url = f"ws://127.0.0.1:8080/ws/runs/{rid}"
        headers = {"Cookie": "; ".join(f"{k}={v}" for k, v in c.cookies.items())}
        events: list[dict[str, Any]] = []
        with connect(url, origin=BASE, additional_headers=headers) as ws:
            while True:
                frame = receive(ws, events)
                if frame["pending"]:
                    pending = frame["pending"]
                    break
                assert not frame["done"], "model did not request approval"
        assert pending["path"] == "pyproject.toml"
        print("Live model", info["model"], "paused at seq", len(events))
        restart("gateway", c)
        assert c.get(history).raise_for_status().json()["pending"] == pending
        path = f"/api/runs/{rid}/approvals/{pending['aid']}"
        allow = {"decision": "allow_once"}
        assert c.post(path, json=allow).is_success
        assert c.post(path, json=allow).status_code == 409
        with connect(f"{url}?after={len(events)}", origin=BASE, additional_headers=headers) as ws:
            while not receive(ws, events)["done"]:
                pass
        assert events[-1]["type"] == "run.committed"
        assert any(e["type"] == "llm.usage" for e in events)
        assert any(e["type"] == "llm.token" for e in events)
        saved = c.get(history).raise_for_status().json()["runs"]
        assert "3.12" in saved[0]["answer"] and "python -m ember" in saved[0]["answer"]
        restart("core", c)
        assert c.get(history).raise_for_status().json()["runs"] == saved
        assert c.post(history + "/messages", json=message).json()["run_id"] == rid
        print("Restored committed answer after restart. Continuous events:", len(events))
