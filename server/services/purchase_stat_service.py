"""采购页「统计」打的日期标签（2026-12-25）。

负责人口径：订单今天统计过了，明天还在出单的话，再统计不能把昨天那批又算进去。
所以每次统计给算过的包裹打上当天的标签；下次统计跳过标签不是今天的包裹。

存储：settings 表 `purchase_stat_tags` = {账号ID: {opOrderPackageId: "YYYY-MM-DD"}}。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from services import setting_service

TAGS_SETTING = "purchase_stat_tags"
_CST = timezone(timedelta(hours=8))


def today() -> str:
    """按北京时间算「今天」。"""
    return datetime.now(_CST).strftime("%Y-%m-%d")


def _load(db: Any) -> dict[str, dict[str, str]]:
    data = setting_service.get(db, TAGS_SETTING, {})
    return data if isinstance(data, dict) else {}


def tags_for(db: Any, account_id: Any) -> dict[str, str]:
    """这个账号打了标签的包裹：{opOrderPackageId: "YYYY-MM-DD"}。"""
    raw = _load(db).get(str(account_id)) or {}
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def tag(db: Any, account_id: Any, package_ids: list[Any], day: str) -> None:
    """给这些包裹打上 day 的标签（覆盖旧标签）。"""
    data = _load(db)
    bucket = dict(data.get(str(account_id)) or {})
    for pid in package_ids:
        bucket[str(pid)] = day
    data[str(account_id)] = bucket
    setting_service.put(db, TAGS_SETTING, data)


HISTORY_SETTING = "purchase_stat_history"


def now_text() -> str:
    """北京时间 "YYYY-MM-DD HH:MM:SS"。"""
    return datetime.now(_CST).strftime("%Y-%m-%d %H:%M:%S")


def _history_store(db: Any) -> dict[str, list[dict[str, Any]]]:
    data = setting_service.get(db, HISTORY_SETTING, {})
    return data if isinstance(data, dict) else {}


def append_history(db: Any, account_id: Any, entry: dict[str, Any]) -> None:
    """统计历史：每个账号单独存，最新在前，每账号最多留 200 条。"""
    store = _history_store(db)
    rows = list(store.get(str(account_id)) or [])
    rows.insert(0, entry)
    store[str(account_id)] = rows[:200]
    setting_service.put(db, HISTORY_SETTING, store)


def history(db: Any, account_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    store = _history_store(db)
    ids = [v.strip() for v in str(account_id).split(",") if v.strip()] if account_id else list(store.keys())
    rows: list[dict[str, Any]] = []
    for acc in ids:
        rows.extend(store.get(acc) or [])
    rows.sort(key=lambda row: str(row.get("at") or ""), reverse=True)
    return rows[:limit]
