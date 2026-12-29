from __future__ import annotations

import json
import re
from typing import Any

from mini_claude.core.llm.types import LlmResponse, ToolCallBlock

INSTALL = "npm install is-number@7.0.0"
TEST = "npm test"
BUILD = "npm run build"
ARTIFACT = "dist/index.html"
GUIDE = f"""当前是 Node.js 活动看板项目。先读 package.json，检查项目依赖。
如缺少 is-number 才单独运行 {INSTALL}。分别授权执行 {TEST} 和 {BUILD}。
单元测试非零时仍可构建。拒绝、超时或结果未知时停止。不要启动服务或打开端口。
分别引用退出码和命令回执，未执行的步骤标为未验证，核对构建产物 {ARTIFACT}。"""

NODE = {
    "README.md": f"""# 林间读书会

基于虚构报名数据生成静态名额看板。项目需要 is-number 7.0.0。
首次使用执行 {INSTALL}。用 {TEST} 测试名额计算，再用 {BUILD} 写入 {ARTIFACT}。
""",
    "package.json": json.dumps(
        {
            "name": "reading-club",
            "private": True,
            "version": "1.0.0",
            "scripts": {"test": "node --test", "build": "node build.cjs"},
            "dependencies": {"is-number": "7.0.0"},
        },
        indent=2,
    )
    + "\n",
    "seats.cjs": """const isNumber = require('is-number');

exports.remaining = (capacity, joined) => {
  if (![capacity, joined].every(n => isNumber(n) && Number.isInteger(n) && n >= 0)) {
    throw new TypeError('人数必须是非负整数');
  }
  return Math.max(0, capacity - joined);
};
""",
    "test/seats.test.cjs": """const { test } = require('node:test');
const assert = require('node:assert/strict');
const { remaining } = require('../seats.cjs');

test('报名后剩余名额', () => assert.equal(remaining(24, 17), 7));
test('满员后显示零', () => assert.equal(remaining(12, 13), 0));
test('拒绝非法输入', () => assert.throws(() => remaining(12, '未知'), TypeError));
""",
    "event.json": '{"capacity": 24, "joined": 17}\n',
    "build.cjs": """const fs = require('node:fs');
const { remaining } = require('./seats.cjs');
const { capacity, joined } = require('./event.json');
const seats = remaining(capacity, joined);
const html = [
  '<!doctype html><html lang="zh-CN"><meta charset="utf-8">',
  '<title>林间读书会</title>',
  '<style>body{font:20px system-ui;margin:10%;color:#164336}strong{font-size:2em}</style>',
  '<main><h1>林间读书会</h1><p>周末共读 · 第 12 期</p>',
  '<strong>剩余 ' + seats + ' 个名额</strong></main></html>',
].join('\\n');
fs.mkdirSync('dist', { recursive: true });
fs.writeFileSync('dist/index.html', html);
console.log('dist/index.html · ' + Buffer.byteLength(html) + ' bytes');
""",
}


# 服务端依据独立回执判定该步骤，旧产物不能替代本次命令的输出
def evidence(
    command: str, result: dict[str, Any], artifact_size: int | None
) -> dict[str, str] | None:
    step = {TEST: "test", BUILD: "build"}.get(command.strip())
    if not step:
        return None
    status = "unverified"
    if result["exit_code"] or result.get("notice"):
        status = "failed"
    elif not result["truncated"]:
        output = result["output"]
        if (
            step == "test"
            and re.search(r"(?m)^[#ℹ] pass 3\s*$", output)
            and re.search(r"(?m)^[#ℹ] fail 0\s*$", output)
        ):
            status = "passed"
        if (
            step == "build"
            and artifact_size
            and f"{ARTIFACT} · {artifact_size} bytes" in output.splitlines()
        ):
            status = "passed"
    return {"step": step, "status": status}


# 模拟模型只选择下一条工具请求，依据当前轮次的真实回执总结两项结果
def node_step(messages: list[dict[str, object]], rid: str) -> LlmResponse:
    prefix = rid + "-node-"
    results = {
        block["tool_use_id"].removeprefix(prefix): block
        for msg in messages
        if isinstance(msg["content"], list)
        for block in msg["content"]
        if block.get("type") == "tool_result" and block["tool_use_id"].startswith(prefix)
    }

    # 让每次命令独立审批并保留可追踪的编号
    def call(label: str, name: str, **params: object) -> LlmResponse:
        return LlmResponse("tool_use", [ToolCallBlock(prefix + label, name, params)])

    # 拒绝或失去回执时不推断成功
    def result(label: str) -> dict[str, Any]:
        try:
            value = json.loads(results[label]["content"])
        except (KeyError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    if "manifest" not in results:
        return call("manifest", "read_file", path="package.json")
    if "dependency" not in results:
        return call("dependency", "read_file", path="node_modules/is-number/package.json")
    installed = result("dependency").get("version") == "7.0.0"
    if not installed and "install" not in results:
        return call("install", "bash", command=INSTALL)
    if installed or ("install" in results and not results["install"].get("is_error")):
        if "test" not in results:
            return call("test", "bash", command=TEST)
        test = result("test")
        if test.get("node_check") and not test.get("notice") and "build" not in results:
            return call("build", "bash", command=BUILD)
        if (
            result("build").get("node_check", {}).get("status") == "passed"
            and "artifact" not in results
        ):
            return call("artifact", "read_file", path=ARTIFACT)
    lines = []
    for label, title in (("test", "单元测试"), ("build", "静态构建")):
        item = result(label)
        state = item.get("node_check", {}).get("status")
        verdict = {"passed": "通过", "failed": "失败"}.get(state, "未验证")
        code = f"（退出码 {item['exit_code']}）" if "exit_code" in item else ""
        lines.append(title + verdict + code + "。")
    if "artifact" in results and not results["artifact"].get("is_error"):
        lines.append("可在当前文件中查看 " + ARTIFACT + "。")
    return LlmResponse("end_turn", text="\n".join(lines))
