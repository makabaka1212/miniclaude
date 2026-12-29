from __future__ import annotations

import base64
import json
import re
from typing import Any

from mini_claude.core.llm.types import LlmResponse, ToolCallBlock

COMMAND = "python -m pytest -q"
TEST_PATH = "tests/test_cart.py"
ASSERTION = re.compile(r"(?m)^E\s+(?:AssertionError:\s+)?assert (-?\d+) == (\d+)")
GUIDE = f"""当前是 Python 购物车项目。没有 pyproject.toml。修复请求先用 bash 执行 {COMMAND}。
对照失败断言、源码和原测试，使用 write_file 只修改 cart.py，保留原测试和配置。
成功写入后用完全相同的命令复测。仅当回执 cart_check 为 passed 时报告原测试通过。
拒绝写入则说明未修改，拒绝复测则说明未验证。追问时引用当前会话实际结果。"""

CART = {
    "README.md": """# 松果文具店 · 示例购物车

所有商品和价格均为虚构。金额单位为分。折扣参数表示减免百分比，
例如 15 表示减免 15%，折扣金额不足 1 分的部分向下取整。

运行 python -m pytest -q。请保留原测试，修复 cart.py。
""",
    "cart.py": """# 汇总商品金额并扣除按百分比计算的优惠
def total_cents(items: list[tuple[str, int, int]], percent: int = 0) -> int:
    subtotal = sum(price * quantity for _, price, quantity in items)
    discount = subtotal * percent // 10
    return subtotal - discount
""",
    TEST_PATH: """from cart import total_cents

BASKET = [("方格本", 750, 2), ("铅笔", 250, 2)]


# 功能：未使用折扣时保留全部商品金额
# 设计：以两种价格和多个数量核对小计
def test_full_price():
    assert total_cents(BASKET) == 2000


# 功能：按百分比从小计中减免
# 设计：2000 分减免 15% 后应付 1700 分
def test_discount():
    assert total_cents(BASKET, 15) == 1700


# 功能：空购物车应付零分
# 设计：空列表与非零折扣共同验证零值边界
def test_empty():
    assert total_cents([], 15) == 0
""",
}


# 核对执行前后原测试和项目结构，普通命令、改测或不完整回执不获得原测试通过标记
def check_cart(command: str, files: dict[str, str | None], result: dict[str, Any]) -> str | None:
    if command.strip() != COMMAND:
        return None
    original = base64.b64encode(CART[TEST_PATH].encode()).decode()
    if (
        files.get(TEST_PATH) != original
        or set(files) != {*CART, "tests"}
        or result.get("changed") != []
        or result["truncated"]
        or result["timeout"]
    ):
        return "unverified"
    output = result["output"]
    if result["exit_code"] == 0 and re.search(r"(?m)^3 passed in [\d.]+s\s*$", output):
        return "passed"
    if result["exit_code"] == 1 and "FAILED tests/test_cart.py::test_discount" in output:
        return "failed"
    return "unverified"


# 仅解析来自实际命令工具的回执，拒绝与执行失败文本不作为测试证据
def receipt(block: dict[str, Any]) -> dict[str, Any]:
    try:
        result = json.loads(block.get("content", ""))
    except ValueError:
        return {}
    return result if isinstance(result, dict) else {}


# 从真实的失败断言和复测回执生成说明，追问只复用该轮记录
def report(results: dict[str, dict[str, Any]], *, explain: bool = False) -> str:
    first = receipt(results.get("first", {}))
    if first.get("cart_check") == "passed":
        return f"{COMMAND} 退出码 0，原测试已通过，未修改文件。"
    if first.get("cart_check") != "failed":
        return "未获得可核对的原测试结果，未修改文件。请查看命令卡片。"
    assertion = ASSERTION.search(first["output"])
    detail = f"，实际为 {assertion[1]} 分，期望 {assertion[2]} 分" if assertion else ""
    reason = f"首次执行 {COMMAND} 退出码 {first['exit_code']}。test_discount 失败{detail}。"
    write = results.get("write")
    if not write or write.get("is_error"):
        return reason + "未修改 cart.py。"
    if explain and results.get("tests", {}).get("content") == CART[TEST_PATH]:
        reason += (
            "原测试用两本 750 分的方格本和两支 250 分的铅笔，合计 2000 分。"
            "按 15% 减免应扣 300 分，原公式却扣了 3000 分。"
        )
    reason += "cart.py 中的折扣金额被放大了 10 倍，已将除数从 10 改为 100。"
    last = receipt(results.get("retest", {}))
    if last.get("cart_check") == "passed":
        return reason + f"保留原测试，复测退出码 0，3 项全部通过（{last['elapsed_ms']} ms）。"
    if last.get("cart_check") == "failed":
        return reason + "复测仍失败，请查看断言。"
    return reason + "已写入，修复结果未验证。"


# 仅在显式模拟模式选择工具，依据真实测试结果、实际文件和写入回执决定下一步
def cart_step(messages: list[dict[str, object]], question: str, run_id: str) -> LlmResponse:
    results = {
        block["tool_use_id"]: block
        for message in messages
        if isinstance(message["content"], list)
        for block in message["content"]
        if block.get("type") == "tool_result"
    }
    prefix = run_id + "-cart-"
    explain = bool(results) and any(
        word in question for word in ("依据", "为什么", "解释", "刚才", "说明")
    )
    if explain:
        prefix = next(
            (key.removesuffix("first") for key in reversed(results) if key.endswith("-cart-first")),
            prefix,
        )
    observed = {
        key.removeprefix(prefix): value for key, value in results.items() if key.startswith(prefix)
    }

    # 为每次真实调用生成运行内唯一的编号
    def call(label: str, name: str, **params: object) -> ToolCallBlock:
        return ToolCallBlock(prefix + label, name, params)

    # 将一组动作交给原有 Agent 循环执行
    def act(*calls: ToolCallBlock) -> LlmResponse:
        return LlmResponse("tool_use", list(calls))

    if explain:
        return LlmResponse("end_turn", text=report(observed, explain=True))
    if "first" not in observed:
        return act(
            call("task", "task_create", subject="复现购物车折扣错误并用原测试验证"),
            call("first", "bash", command=COMMAND),
        )
    first = receipt(observed["first"])
    if first.get("cart_check") == "failed":
        if "source" not in observed:
            return act(
                call("progress", "task_update", task_id=1, status="in_progress"),
                call("source", "read_file", path="cart.py"),
                call("tests", "read_file", path=TEST_PATH),
            )
        source = observed["source"]["content"]
        broken = "discount = subtotal * percent // 10\n"
        if (
            "write" not in observed
            and not observed["source"].get("is_error")
            and source.count(broken) == 1
            and observed["tests"]["content"] == CART[TEST_PATH]
            and (assertion := ASSERTION.search(first["output"]))
            and assertion[2] == "1700"
        ):
            return act(
                call(
                    "write",
                    "write_file",
                    path="cart.py",
                    content=source.replace(broken, broken.replace("10", "100")),
                )
            )
        if (
            "write" in observed
            and not observed["write"].get("is_error")
            and "retest" not in observed
        ):
            return act(call("retest", "bash", command=COMMAND))
    final = receipt(observed.get("retest", observed["first"]))
    if final.get("cart_check") == "passed" and "done" not in observed:
        return act(call("done", "task_update", task_id=1, status="completed"))
    return LlmResponse("end_turn", text=report(observed))
