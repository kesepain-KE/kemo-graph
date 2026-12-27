from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Callable

from core.settings import AppConfig


# 周期由调用方根据业务时区归桶，实时任务使用来源修订号，不按秒去重。
PERIODS = {
    "realtime": "变更、删除与索引状态",
    "hourly": "失败与积压",
    "daily": "增量合并、缓存与增量备份",
    "weekly": "孤儿和重复实体",
    "monthly": "一致性、恢复抽检和容量预测",
    "quarterly": "召回质量和索引健康",
    "yearly": "格式兼容和完整灾备",
}


class Cancelled(RuntimeError):
    pass


@dataclass(frozen=True)
class Control:
    deadline: float
    cancel: Event | None = None

    @classmethod
    def start(cls, settings: AppConfig, cancel=None, deadline=None):
        end = time.monotonic() + settings.maintenance.timeout_seconds
        return cls(end if deadline is None else min(end, deadline), cancel)

    def check(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise Cancelled("维护已取消")
        if time.monotonic() >= self.deadline:
            raise TimeoutError("维护已超时")

    @contextmanager
    def locked(self, lock):
        while True:
            self.check()
            if lock.acquire(timeout=0.1):
                break
        try:
            self.check()
            yield
        finally:
            lock.release()

    @contextmanager
    def monitor(self, db: sqlite3.Connection):
        def interrupt():
            return int(
                time.monotonic() >= self.deadline or (self.cancel is not None and self.cancel.is_set())
            )

        self.check()
        db.set_progress_handler(interrupt, 10000)
        try:
            yield db
        except sqlite3.OperationalError:
            self.check()
            raise
        finally:
            db.set_progress_handler(None, 0)


@dataclass(frozen=True)
class JobProgress:
    """在不改变 Service 的 progress 协议下传递从排队时起算的预算。"""

    control: Control
    report: Callable[[float, str], None]

    def __call__(self, value, detail):
        self.control.check()
        self.report(value, detail)


def run_period(
    ledger: Path,
    settings: AppConfig,
    period: str,
    bucket: str,
    action: Callable[[str, Control], dict],
    *,
    cancel=None,
    deadline=None,
) -> dict:
    """独立账本串行化同库任务；动作须用传入键保护跨库副作用。"""
    if not bucket.strip():
        raise ValueError("缺少周期或来源修订号")
    key = f"{period}:{bucket}"
    if period not in PERIODS:
        raise ValueError(f"未知维护周期：{period}")
    end = time.monotonic() + settings.maintenance.period_timeouts.get(
        period, settings.maintenance.timeout_seconds
    )
    control = Control.start(settings, cancel, min(end, deadline) if deadline is not None else end)
    control.check()
    with closing(sqlite3.connect(ledger, timeout=0.1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS receipts (key TEXT PRIMARY KEY, result TEXT NOT NULL)")
        row = db.execute("SELECT result FROM receipts WHERE key=?", (key,)).fetchone()
        if row:
            return json.loads(row[0])
        control.check()
        result = action(key, control)
        control.check()
        db.execute("INSERT INTO receipts VALUES (?, ?)", (key, json.dumps(result, ensure_ascii=False)))
        return result
