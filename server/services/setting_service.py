from __future__ import annotations
import logging
from collections.abc import Callable, Mapping
from typing import Any
from sqlalchemy.orm import Session
from core.utils import now_ts
from models.setting import (
    IMAGE_LIMITS_KEY,
    PRICING_SELECTED_KEY,
    PRICING_TEMPLATES_KEY,
    PUBLISH_ENABLED_KEY,
    READ_ONLY_KEY,
    UPDATE_CHANNEL_KEY,
    WORKFLOW_DEFAULTS_KEY,
    Setting,
)
logger = logging.getLogger(__name__)
def get(db: Session, key: str, default: Any = None) -> Any:
    row = db.query(Setting).filter(Setting.key == key).one_or_none()
    if row is None:
        return default
    return row.value if row.value is not None else default
def put(db: Session, key: str, value: Any) -> Any:
    row = db.query(Setting).filter(Setting.key == key).one_or_none()
    if row is None:
        row = Setting(key=key, value=value, updated_at=now_ts())
        db.add(row)
    else:
        row.value = value
        row.updated_at = now_ts()
    db.flush()
    return row.value
def _put(db: Session, key: str, value: Any) -> Any:
    row = db.query(Setting).filter(Setting.key == key).one_or_none()
    if row is None:
        row = Setting(key=key, value=value, updated_at=now_ts())
        db.add(row)
    else:
        row.value = value
        row.updated_at = now_ts()
    db.flush()
    return row.value
def put_isolated(key: str, value: Any, *, db: Session | None = None) -> bool:
    from db.session import SessionLocal
    if db is not None and db.get_bind().dialect.name == "sqlite":
        _put(db, key, value)
        return True
    session = None
    try:
        session = SessionLocal()
        row = session.query(Setting).filter(Setting.key == key).one_or_none()
        if row is None:
            session.add(Setting(key=key, value=value, updated_at=now_ts()))
        else:
            row.value = value
            row.updated_at = now_ts()
        session.commit()
        return True
    except Exception:  # noqa: BLE001 - 附属数据失败不能拖垮主流程
        if session is not None:
            session.rollback()
        logger.warning("Could not persist setting %s in isolated session", key,
                       exc_info=True)
        return False
    finally:
        if session is not None:
            session.close()
def mutate_isolated(key: str, mutator: Callable[[Any], Any], *,
                    db: Session | None = None) -> Any:
    from db.session import SessionLocal
    if db is not None and db.get_bind().dialect.name == "sqlite":
        row = db.query(Setting).filter(Setting.key == key).one_or_none()
        current = row.value if row is not None else None
        updated = mutator(current)
        if updated is None:
            return current
        _put(db, key, updated)
        return updated
    session = None
    try:
        session = SessionLocal()
        row = (session.query(Setting)
               .filter(Setting.key == key)
               .with_for_update()
               .one_or_none())
        current = row.value if row is not None and row.value is not None else None
        updated = mutator(current)
        if updated is None:
            session.rollback()
            return current
        if row is None:
            session.add(Setting(key=key, value=updated, updated_at=now_ts()))
        else:
            row.value = updated
            row.updated_at = now_ts()
        session.commit()
        return updated
    except Exception:  # noqa: BLE001 - 附属数据失败不能拖垮主流程
        if session is not None:
            session.rollback()
        logger.warning("Could not mutate setting %s in isolated session", key,
                       exc_info=True)
        return None
    finally:
        if session is not None:
            session.close()
def is_read_only(db: Session) -> bool:
    return bool(get(db, READ_ONLY_KEY, False))
def set_read_only(db: Session, value: bool) -> bool:
    return bool(put(db, READ_ONLY_KEY, bool(value)))
def publish_enabled(db: Session) -> bool:
    return bool(get(db, PUBLISH_ENABLED_KEY, False))
def set_publish_enabled(db: Session, value: bool) -> bool:
    return bool(put(db, PUBLISH_ENABLED_KEY, bool(value)))
def image_limits(db: Session) -> dict[str, Any]:
    value = get(db, IMAGE_LIMITS_KEY) or {}
    return value if isinstance(value, dict) else {}
IMAGE_LIMIT_BOUNDS = {
    "minute": (1, 600),
    "hour": (1, 6000),
    "day": (1, 100000),
    "budgetMilliyuan": (0, 100_000_000),
    "limitMilliyuan": (0, 100_000_000),
}
_IMAGE_LIMIT_ALIASES = {"limitMilliyuan": "budgetMilliyuan"}
def set_image_limits(db: Session, payload: Any) -> dict[str, Any]:
    from core import errors
    if not isinstance(payload, dict):
        raise errors.validation("额度必须是对象", field="limits")
    current = dict(image_limits(db))
    budgets = dict(current.get("budgets") or {})
    updated = False
    for key, (low, high) in IMAGE_LIMIT_BOUNDS.items():
        if key not in payload or payload.get(key) in (None, ""):
            continue
        try:
            value = int(payload[key])
        except (TypeError, ValueError):
            raise errors.validation(f"{key} 必须是整数", field=key) from None
        if not low <= value <= high:
            raise errors.validation(f"{key} 必须在 {low} 到 {high} 之间",
                                   field=key, value=value)
        if key in ("minute", "hour", "day"):
            budgets[key] = value
        else:
            current[_IMAGE_LIMIT_ALIASES.get(key, key)] = value
        updated = True
    if budgets:
        current["budgets"] = budgets
    if not updated:
        raise errors.validation("没有可更新的额度项", field="limits")
    for alias in _IMAGE_LIMIT_ALIASES:
        if alias != _IMAGE_LIMIT_ALIASES[alias]:
            current.pop(alias, None)
    put(db, IMAGE_LIMITS_KEY, current)
    return current
def _workflow_defaults_key(operator_id: int | None = None) -> str:
    if operator_id is None:
        return WORKFLOW_DEFAULTS_KEY
    return f"{WORKFLOW_DEFAULTS_KEY}.operator.{int(operator_id)}"
def workflow_defaults(db: Session, operator_id: int | None = None) -> dict[str, Any]:
    shared = get(db, WORKFLOW_DEFAULTS_KEY) or {}
    shared = shared if isinstance(shared, dict) else {}
    if operator_id is None:
        return shared
    personal = get(db, _workflow_defaults_key(operator_id)) or {}
    personal = personal if isinstance(personal, dict) else {}
    return {**shared, **personal}
def save_workflow_defaults(db: Session, cleaned: dict[str, Any],
                           operator_id: int | None = None) -> dict[str, Any]:
    key = _workflow_defaults_key(operator_id)
    current = get(db, key) or {}
    current = current if isinstance(current, dict) else {}
    merged = {**current, **cleaned}
    put(db, key, merged)
    return workflow_defaults(db, operator_id)
def _templates_key(operator_id: int | None = None) -> str:
    if operator_id is None:
        return PRICING_TEMPLATES_KEY
    return f"{PRICING_TEMPLATES_KEY}.operator.{int(operator_id)}"
def _seed_templates() -> dict[str, Any]:
    from services import price_template
    from services.exchange_rate import currency_for_site
    seeds: tuple[tuple[str, str, float, dict[str, Any]], ...] = (
        ("MY", "马来", 20.0, {
            "paymentChargePercent": 3.78,
            "vatChargePercent": 10.0,
            "withdrawChargePercent": 1.0,
            "bcpChargePercent": 3.24,
            "platformSupportCny": 0.81,
            "lastMileFreightServiceTaxPercent": 6.0,
            "lastMileFreightCny": 16.19,
        }),
        ("TH", "泰国", 15.0, {
            "paymentChargePercent": 3.21,
            "vatChargePercent": 7.0,
            "tariffChargePercent": 10.0,
            "withdrawChargePercent": 1.0,
            "orderProcessCny": 0.21,
            "eCommerceGrowthChargePercent": 8.03,
            "lastMileFreightCny": 15.55,
        }),
        ("VN", "越南", 15.0, {
            "paymentChargePercent": 6.0,
            "vatChargePercent": 10.0,
            "withdrawChargePercent": 1.0,
            "orderProcessCny": 0.78,
            "enterpriseWithholdPercent": 1.0,
            "lastMileFreightCny": 7.75,
        }),
        ("PH", "菲律宾", 15.0, {
            "paymentChargePercent": 2.24,
            "withdrawChargePercent": 1.0,
            "freeShippingChargePercent": 5.5,
            "orderProcessCny": 0.52,
            "lastMileFreightCny": 6.27,
        }),
        ("SG", "新加坡", 15.0, {
            "paymentChargePercent": 3.27,
            "consumptionTaxChargePercent": 9.0,
            "withdrawChargePercent": 1.0,
            "lastMileFreightCny": 0.0,
        }),
    )
    seeded: dict[str, Any] = {}
    for site, name, profit, values in seeds:
        raw: dict[str, Any] = {
            "name": name,
            "site": site,
            "currency": currency_for_site(site),
            "profitType": "bySalePriceProfit",
            "profitPercent": profit,
            "discount": None,
            "freightMode": "officialCrossBorder",
            "weightSource": "spu",
        }
        raw.update(values)
        for field in ("platformCommissionPercent", "paymentChargePercent",
                      "vatChargePercent", "withdrawChargePercent",
                      "sfpChargePercent", "affiliateChargePercent",
                      "bcpChargePercent", "lastMileFreightServiceTaxPercent",
                      "enterpriseWithholdPercent", "platformSupportCny",
                      "orderProcessCny", "otherChargeCny"):
            raw.setdefault(field, None)
        for field in price_template.EXTRA_CHARGE_FIELDS:
            raw.setdefault(field, None)
        try:
            seeded[name] = price_template.normalize_template(raw)
        except price_template.PriceTemplateError:
            continue
    return seeded
def price_templates(db: Session,
                    operator_id: int | None = None) -> dict[str, Any]:
    key = _templates_key(operator_id)
    stored = get(db, key)
    if isinstance(stored, dict) and stored:
        return stored
    seeded = _seed_templates()
    if seeded:
        put(db, key, seeded)
    return seeded
def selected_templates(db: Session) -> dict[str, str]:
    value = get(db, PRICING_SELECTED_KEY) or {}
    accounts = value.get("accounts") if isinstance(value, dict) else None
    return {str(k): str(v) for k, v in (accounts or {}).items()}
def select_template(db: Session, name: str, account: str = "") -> str:
    current = get(db, PRICING_SELECTED_KEY) or {}
    if not isinstance(current, dict):
        current = {}
    accounts = current.get("accounts") if isinstance(current.get("accounts"), dict) else {}
    accounts[str(account or "")] = str(name or "")
    put(db, PRICING_SELECTED_KEY, {**current, "accounts": accounts})
    return str(name or "")
def save_template(db: Session, template: dict[str, Any],
                  operator_id: int | None = None) -> dict[str, Any]:
    name = str(template.get("name") or "").strip()
    if not name:
        raise ValueError("模板名称不能为空")
    key = _templates_key(operator_id)
    templates = get(db, key) or {}
    templates = templates if isinstance(templates, dict) else {}
    templates[name] = template
    put(db, key, templates)
    return template
def delete_template(db: Session, name: str,
                    operator_id: int | None = None) -> bool:
    key = _templates_key(operator_id)
    templates = get(db, key) or {}
    templates = templates if isinstance(templates, dict) else {}
    if name not in templates:
        return False
    templates.pop(name, None)
    put(db, key, templates)
    return True
def update_channel(db: Session) -> dict[str, Any]:
    value = get(db, UPDATE_CHANNEL_KEY) or {}
    return value if isinstance(value, dict) else {}
MIAOSHOU_SELECTED_KEY = "pricing.miaoshouSelected"
def _miaoshou_selected(db: Session, account_id: str = "") -> str:
    value = get(db, MIAOSHOU_SELECTED_KEY)
    if isinstance(value, str):
        return value.strip()
    if not isinstance(value, dict):
        return ""
    accounts = value.get("accounts")
    if isinstance(accounts, dict):
        wanted = str(account_id or "").strip()
        if wanted:
            own = accounts.get(wanted)
            if isinstance(own, str) and own.strip():
                return own.strip()
        shared = accounts.get("")
        if isinstance(shared, str) and shared.strip():
            return shared.strip()
    for key in ("name", "templateName", "template"):
        candidate = value.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return ""
def set_miaoshou_selected(db: Session, name: str, account_id: str = "") -> str:
    name = str(name or "").strip()
    wanted = str(account_id or "").strip()
    current = get(db, MIAOSHOU_SELECTED_KEY)
    state = dict(current) if isinstance(current, dict) else {}
    accounts = state.get("accounts")
    accounts = dict(accounts) if isinstance(accounts, dict) else {}
    accounts[wanted] = name
    shared = name if not wanted else str(state.get("name") or "").strip()
    put(db, MIAOSHOU_SELECTED_KEY, {"name": shared, "accounts": accounts})
    return name
def selected_template_name(db: Session, account_id: str | None = None,
                           operator_id: int | None = None) -> str:
    wanted = str(account_id or "").strip()
    stored = price_templates(db, operator_id=operator_id)
    known = {str(name) for name in stored}
    selected = selected_templates(db)
    candidates: list[str] = []
    if wanted:
        candidates.append(selected.get(wanted, ""))
    candidates.append(selected.get("", ""))
    candidates.append(_miaoshou_selected(db, wanted))
    for candidate in candidates:
        name = str(candidate or "").strip()
        if not name:
            continue
        if not known or name in known:
            return name
    if len(known) == 1:
        return next(iter(known))
    return ""
def template_available(db: Session, upstream: list | None = None, *,
                       account_id: str = "",
                       operator_id: int | None = None) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    def _row(name: str, data: Mapping[str, Any], source: str) -> dict[str, Any]:
        return {
            "name": name,
            "site": str(data.get("site") or "").strip().upper(),
            "profitType": data.get("profitType"),
            "profitPercent": data.get("profitPercent"),
            "currency": data.get("currency"),
            "weightSource": data.get("weightSource") or "spu",
            "source": source,
            "selected": False,
        }
    for raw_name, raw in price_templates(db, operator_id=operator_id).items():
        name = str(raw_name or "").strip()
        if not name:
            continue
        rows[name] = _row(name, raw if isinstance(raw, Mapping) else {}, "local")
        order.append(name)
    upstream_rows = upstream if isinstance(upstream, (list, tuple)) else []
    for raw in upstream_rows:
        if not isinstance(raw, Mapping):
            continue
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        existing = rows.get(name)
        if existing is None:
            rows[name] = _row(name, raw, "upstream")
            order.append(name)
            continue
        existing["source"] = "both"
        for field in ("site", "profitType", "profitPercent", "currency"):
            if existing.get(field) in (None, ""):
                existing[field] = raw.get(field)
    chosen = selected_template_name(db, account_id)
    for row in rows.values():
        row["selected"] = bool(chosen) and row["name"] == chosen
    return [rows[name] for name in order]
