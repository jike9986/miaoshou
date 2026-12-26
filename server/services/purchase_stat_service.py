from __future__ import annotations
from datetime import datetime, timedelta, timezone
from typing import Any
from services import setting_service
TAGS_SETTING = "purchase_stat_tags"
_CST = timezone(timedelta(hours=8))
def today() -> str:
    return datetime.now(_CST).strftime("%Y-%m-%d")
def _load(db: Any) -> dict[str, dict[str, str]]:
    data = setting_service.get(db, TAGS_SETTING, {})
    return data if isinstance(data, dict) else {}
def tags_for(db: Any, account_id: Any) -> dict[str, str]:
    raw = _load(db).get(str(account_id)) or {}
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
def tag(db: Any, account_id: Any, package_ids: list[Any], day: str) -> None:
    data = _load(db)
    bucket = dict(data.get(str(account_id)) or {})
    for pid in package_ids:
        bucket[str(pid)] = day
    data[str(account_id)] = bucket
    setting_service.put(db, TAGS_SETTING, data)
HISTORY_SETTING = "purchase_stat_history"
def now_text() -> str:
    return datetime.now(_CST).strftime("%Y-%m-%d %H:%M:%S")
def _history_store(db: Any) -> dict[str, list[dict[str, Any]]]:
    data = setting_service.get(db, HISTORY_SETTING, {})
    return data if isinstance(data, dict) else {}
def append_history(db: Any, account_id: Any, entry: dict[str, Any]) -> None:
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
