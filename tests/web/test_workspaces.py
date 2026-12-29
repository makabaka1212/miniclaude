from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from tests.web.test_demo import MSG, collect, gateway

from mini_claude.core.bus.envelope import HandlerError
from mini_claude.web.demo import DemoList, DemoRead
from mini_claude.web.store import DemoStore
from mini_claude.web.workspace import EMBER, MAX_BYTES, Workspace


# 功能：空白与示例按选择创建，Agent 和浏览器只读取所属副本
# 设计：直接修改一份副本，通过文件接口和真实工具交叉比对，再切换访客与重启
async def test_workspace_views(tmp_path: Path, free_port: int) -> None:
    with gateway(tmp_path, free_port) as c:
        c.post("/api/guest")
        template = c.get("/api/templates").json()["templates"][0]
        assert template["prompt"] and c.get("/api/sessions").json()["sessions"] == []
        assert c.post("/api/sessions", json={"template": "bad"}).status_code == 422
        ids = [
            c.post("/api/sessions", json={"template": name}).json()["session_id"]
            for name in ("blank", template["id"], template["id"])
        ]
        empty, first, second = ids
        assert all(not s["status"] for s in c.get("/api/sessions").json()["sessions"])
        url = f"/api/sessions/{empty}"
        assert c.get(url + "/files").json()["entries"] == []
        rid = c.post(url + "/messages", json=MSG).json()["run_id"]
        events = collect(c, rid)
        assert not any(e["type"] == "permission.requested" for e in events)
        assert "工作区为空" in c.get(url).json()["runs"][0]["answer"]
        name = "ember/notes.py"
        changed = Workspace(tmp_path, first, "ember")
        (changed.root / name).write_text("独立副本", encoding="utf8")
        for sid, expected in [(first, "独立副本"), (second, EMBER[name])]:
            url = f"/api/sessions/{sid}/files"
            project = Workspace(tmp_path, sid, "ember")
            assert c.get(url, params={"path": name}).json()["content"] == expected
            assert (await DemoRead(project).invoke({"path": name})).content == expected
            assert "notes.py" in (await DemoList(project).invoke({"path": "ember"})).content
            assert c.get(url, params={"path": "ember"}).json()["kind"] == "directory"
        assert "独立副本" not in EMBER[name]
        for invalid in (
            "../" + first + "/README.md",
            "/etc/passwd",
            "C:/Windows",
            r"..\a",
            "aux",
            "x:y",
            ".env",
        ):
            assert c.get(url, params={"path": invalid}).status_code == 404
        c.post("/api/guest?fresh=true")
        assert c.get(url).status_code == 404
    store = DemoStore(tmp_path)
    assert store.db.execute("SELECT count(*) FROM sessions").fetchone()[0] == 3
    assert changed.view(name)["content"] == "独立副本"
    store.db.close()


# 功能：模板复制或数据库写入失败后无残缺数据，文件视图拒绝链接并限制内容
# 设计：模拟第二个文件写入失败和无效访客，使用跨文件硬链接、二进制及跨字节截断样例
async def test_workspace_failure_and_limits(tmp_path: Path) -> None:
    store = DemoStore(tmp_path)
    owner = store.owner(store.guest())
    with patch.object(Path, "write_text", side_effect=[1, OSError()]), pytest.raises(HandlerError):
        store.create(owner)
    with pytest.raises(sqlite3.IntegrityError):
        store.create("invalid")
    with pytest.raises(HandlerError):
        store.create(owner, "missing")
    assert not list((tmp_path / "workspaces").iterdir()) and not store.sessions(owner)
    sid = store.create(owner, "blank")
    project = store.check_session(owner, sid)
    (project.root / "large").write_bytes(("字" * MAX_BYTES).encode())
    (project.root / "binary").write_bytes(b"\x00\x01")
    assert project.view("large")["truncated"]
    assert project.view("large")["content"] == "字" * (MAX_BYTES // 3)
    assert "已截断" in (await DemoRead(project).invoke({"path": "large"})).content
    assert project.view("binary") == {"kind": "binary", "size": 2, "path": "binary"}
    outside = tmp_path / "unrelated"
    outside.write_text("private", encoding="utf8")
    os.link(outside, project.root / "linked")
    with pytest.raises(HandlerError):
        project.view("linked")
    assert (await DemoRead(project).invoke({"path": "linked"})).is_error
    assert "linked" not in str(project.view())
    store.db.close()


# 功能：旧库首次启动补齐示例工作区，后续启动保留该会话自己的文件
# 设计：构造上一版会话表，连续启动两次并在中间改变副本，以排除重复初始化
def test_upgrade_existing_session(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "demo.sqlite3")
    db.executescript(
        """CREATE TABLE guests(owner TEXT PRIMARY KEY, expires REAL NOT NULL);
           CREATE TABLE sessions(sid TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES guests,
               title TEXT NOT NULL DEFAULT '', updated REAL NOT NULL);
           INSERT INTO guests VALUES('visitor',9999999999);"""
    )
    sid = "a" * 32
    with db:
        db.execute("INSERT INTO sessions VALUES(?, 'visitor', 'old', 1)", (sid,))
    db.close()
    store = DemoStore(tmp_path)
    workspace = store.check_session("visitor", sid)
    assert workspace.view("README.md")["content"] == EMBER["README.md"]
    (workspace.root / "README.md").write_text("current", encoding="utf-8")
    store.db.close()
    store = DemoStore(tmp_path)
    assert store.check_session("visitor", sid).view("README.md")["content"] == "current"
    store.db.close()
