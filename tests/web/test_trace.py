from __future__ import annotations

import json
from pathlib import Path

from tests.web.test_demo import MSG, collect, gateway, waiting

from mini_claude.web.model import SYSTEM
from mini_claude.web.trace import MAX_PREVIEW, AnswerStream, public_id, tool_data
from mini_claude.web.workspace import Workspace


# 功能：公开工具卡片只包含允许字段，遮蔽主机路径、内部提示和凭证
# 设计：模拟不可信工具参数、编号与输出，确认未注册工具和错误不暴露原始内容
def test_projection() -> None:
    source = r"C:\Users\private\key.txt"
    call = {"tool_use_id": "sk-test-private", "tool_name": "read_file"}
    data = tool_data(
        dict(call, type="tool.call_started", params={"path": source, "hidden": "internal"})
    )
    assert "无效项目路径" in data["arguments"]
    assert data["tool_use_id"] == public_id(call["tool_use_id"]) != call["tool_use_id"]
    failed = tool_data(
        dict(call, type="tool.call_failed", error_class="runtime_error", error_message=source)
    )
    assert failed["error_class"] == "runtime_error"
    content = (
        f"{SYSTEM}\n{source}\n/home/private/key\nAPI_KEY=private\n<think>internal</think>\n普通文本"
    )
    result = tool_data(dict(call, type="tool.call_finished", output=content))
    unknown = tool_data(dict(call, type="tool.call_finished", output=content, tool_name="other"))
    assert "result" not in unknown and "普通文本" in result["result"]
    payload = json.dumps([data, failed, result, unknown], ensure_ascii=False)
    assert all(word not in payload for word in ("private", "internal", SYSTEM.splitlines()[0]))
    stream = AnswerStream()
    parts = [
        stream.feed(token)
        for token in (
            "检查。",
            "API_K",
            "EY=private\n",
            "<thi",
            "nk>internal",
            "</think>",
            "完成。",
        )
    ]
    combined = "".join(parts) + stream.feed(flush=True)
    assert "private" not in combined and "internal" not in combined
    assert parts[0] == "检查。" and combined.endswith("完成。")


# 功能：历史按当时内容回放，长输出有标记且不会因回看重新读取当前文件
# 设计：写入超长文本，完成真实审批后更换文件，重放事件验证连续、只读和终态顺序
def test_recorded_card(tmp_path: Path, free_port: int) -> None:
    with gateway(tmp_path, free_port) as client:
        client.post("/api/guest")
        sid = client.post("/api/sessions").json()["session_id"]
        project = Workspace(tmp_path, sid, "ember")
        source = project.root / "README.md"
        source.write_text("<script>test()</script>\n" + "x" * 5000, encoding="utf8")
        rid = client.post(f"/api/sessions/{sid}/messages", json=MSG).json()["run_id"]
        _, aid = waiting(client, rid)
        assert client.post(
            f"/api/runs/{rid}/approvals/{aid}", json={"decision": "allow_once"}
        ).is_success
        events = collect(client, rid)
        source.write_text("later", encoding="utf8")
        assert collect(client, rid) == events
        assert collect(client, rid, 3) == events[3:]
        calls = [e for e in events if e["type"] == "tool.call_started"]
        read = next(e for e in calls if e["data"].get("path") == "README.md")
        end = next(
            e
            for e in events
            if e["type"] == "tool.call_finished"
            and e["data"]["tool_use_id"] == read["data"]["tool_use_id"]
        )
        assert json.loads(read["data"]["arguments"]) == {"path": "README.md"}
        assert end["data"]["truncated"] and len(end["data"]["result"]) == MAX_PREVIEW
        assert "<script>" in end["data"]["result"] and "later" not in end["data"]["result"]
        assert end["data"]["elapsed_ms"] >= 0
        assert [e["type"] for e in events[-2:]] == ["run.finished", "run.committed"]
