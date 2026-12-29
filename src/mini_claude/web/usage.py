from __future__ import annotations

import argparse
import json
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from mini_claude.core.llm.provider import Receipt
from mini_claude.core.llm.types import UsageStats

BEIJING = timezone(timedelta(hours=8))
FLASH_VERSION = "deepseek-flash-2026-12-29"
FLASH_MODELS = {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"}

# 有效会话保留请求回执，清理后只留下按月合并的匿名总数
SCHEMA = """
CREATE TABLE IF NOT EXISTS model_attempts(
    rid TEXT NOT NULL, step INTEGER NOT NULL, attempt INTEGER NOT NULL,
    model TEXT NOT NULL, started TEXT NOT NULL, month TEXT NOT NULL,
    version TEXT, tier TEXT, provider_id TEXT,
    ordinary INTEGER, cache_read INTEGER, cache_write INTEGER, output INTEGER,
    cost_nano INTEGER, PRIMARY KEY(rid,step,attempt)
);
CREATE INDEX IF NOT EXISTS usage_month ON model_attempts(month);
CREATE TABLE IF NOT EXISTS retired_months(
    month TEXT PRIMARY KEY, calls INTEGER, pending INTEGER, input_tokens INTEGER,
    cache_read_input_tokens INTEGER, output_tokens INTEGER, unpriced INTEGER, amount INTEGER
);
"""

# 只汇总最终回执，缺少回执的请求计入次数但不填造用量
PUBLIC_TOTALS = """
    COUNT(a.rid) AS calls,
    COUNT(a.rid)-COUNT(a.ordinary) AS pending,
    COALESCE(SUM(a.ordinary+a.cache_read+a.cache_write),0) AS input_tokens,
    COALESCE(SUM(a.cache_read),0) AS cache_read_input_tokens,
    COALESCE(SUM(a.output),0) AS output_tokens
"""


# 以请求发出时间确定北京时间账期和费率
def now() -> datetime:
    return datetime.now(BEIJING)


class UsageLedger:
    # 用 ISO 日期补充当年法定节假日，周末始终为空闲时段
    def __init__(self, db: sqlite3.Connection, *, deepseek: bool) -> None:
        self.db = db
        self.deepseek = deepseek
        self.holidays = {
            date.fromisoformat(day.strip())
            for day in os.getenv("MINI_WEB_HOLIDAYS", "").split(",")
            if day.strip()
        }

    # 先持久化待核对记录，断流、进程退出和取消都不会把未知金额结算成零
    def start(self, rid: str, step: int, attempt: int, model: str) -> Receipt:
        started = now()
        priced = self.deepseek and model in FLASH_MODELS
        peak = (
            started.weekday() < 5
            and started.date() not in self.holidays
            and (9 <= started.hour < 12 or 14 <= started.hour < 18)
        )
        key = (rid, step, attempt)
        with self.db:
            self.db.execute(
                """INSERT INTO model_attempts
                   (rid,step,attempt,model,started,month,version,tier) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    *key,
                    model,
                    started.isoformat(),
                    started.strftime("%Y-%m"),
                    FLASH_VERSION if priced else None,
                    ("peak" if peak else "off_peak") if priced else None,
                ),
            )

        # 只允许首次完整回执结算；纳元整数计算避免逐次舍入误差
        def settle(provider_id: str | None, stats: UsageStats | None) -> None:
            with self.db:
                if stats is None:
                    self.db.execute(
                        """UPDATE model_attempts SET provider_id=?
                           WHERE rid=? AND step=? AND attempt=? AND ordinary IS NULL""",
                        (provider_id, *key),
                    )
                    return
                ordinary = stats.input_tokens
                cached = stats.cache_read_input_tokens
                created = stats.cache_creation_input_tokens
                output = stats.output_tokens
                cost = None
                if priced:
                    cost = (ordinary + created) * 2000 + cached * 40 + output * 8000
                    if not peak:
                        cost //= 2
                self.db.execute(
                    """UPDATE model_attempts SET provider_id=COALESCE(?,provider_id),
                       ordinary=?,cache_read=?,cache_write=?,output=?,cost_nano=?
                       WHERE rid=? AND step=? AND attempt=? AND ordinary IS NULL""",
                    (provider_id, ordinary, cached, created, output, cost, *key),
                )

        return settle


TOTALS = PUBLIC_TOTALS + ", COUNT(ordinary)-COUNT(cost_nano) AS unpriced, SUM(cost_nano) AS amount"


# 在删除轮次的同一个事务中合并月度数字，再移除带运行和供应商标识的明细
def archive(db: sqlite3.Connection, sid: str) -> None:
    where = "rid IN (SELECT rid FROM runs WHERE sid=?)"
    db.execute(
        f"""INSERT INTO retired_months
            SELECT month, {TOTALS} FROM model_attempts a WHERE {where} GROUP BY month
            ON CONFLICT(month) DO UPDATE SET
            calls=calls+excluded.calls, pending=pending+excluded.pending,
            input_tokens=input_tokens+excluded.input_tokens,
            cache_read_input_tokens=cache_read_input_tokens+excluded.cache_read_input_tokens,
            output_tokens=output_tokens+excluded.output_tokens,
            unpriced=unpriced+excluded.unpriced,
            amount=CASE WHEN amount IS NOT NULL OR excluded.amount IS NOT NULL
                        THEN COALESCE(amount,0)+COALESCE(excluded.amount,0) END""",
        (sid,),
    )
    db.execute(f"DELETE FROM model_attempts WHERE {where}", (sid,))


# 仅供服务端离线对账，在一个快照合并有效会话和已清理会话
def monthly(db: sqlite3.Connection, month: str) -> dict[str, Any]:
    row = db.execute(
        f"""SELECT SUM(calls) calls, SUM(pending) pending, SUM(input_tokens) input_tokens,
            SUM(cache_read_input_tokens) cache_read_input_tokens, SUM(output_tokens) output_tokens,
            SUM(unpriced) unpriced, SUM(amount) amount FROM (
                SELECT {TOTALS} FROM model_attempts a WHERE month=?
                UNION ALL SELECT calls,pending,input_tokens,cache_read_input_tokens,
                output_tokens,unpriced,amount FROM retired_months WHERE month=?
            )""",
        (month, month),
    )
    result = dict(zip([column[0] for column in row.description], row.fetchone(), strict=True))
    amount = result.pop("amount")
    result["estimated_cny"] = None if amount is None else str(Decimal(amount) / 10**9)
    result["month"] = month
    return result


# 只读访问运行中的账本，避免触发 Core 的启动恢复逻辑
def main() -> None:
    parser = argparse.ArgumentParser(description="按北京时间核对全站模型用量")
    parser.add_argument("database", type=Path)
    parser.add_argument("--month", default=now().strftime("%Y-%m"))
    args = parser.parse_args()
    month = datetime.strptime(args.month, "%Y-%m").strftime("%Y-%m")
    db = sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        print(json.dumps(monthly(db, month), ensure_ascii=False))
    finally:
        db.close()


if __name__ == "__main__":
    main()
