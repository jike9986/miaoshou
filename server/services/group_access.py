from __future__ import annotations
import re
from typing import Any
from sqlalchemy.orm import Session
from core import errors
from models.group import Group
from models.operator import Operator
from services.operator_service import ROLE_ADMIN, ROLE_MEMBER, ROLE_TEACHER, role_of
RESTRICTED_GROUP_NAMES: tuple[str, ...] = ("自营海外仓", "海外仓定制款", "精品")
RESTRICTED_GROUP_IDS: frozenset[int] = frozenset({1, 2, 3})
def _normalize(name: Any) -> str:
    return re.sub(r"[\s\u3000]+", "", str(name or ""))
def restricted_group_ids(db: Session) -> set[int]:
    wanted = {_normalize(name) for name in RESTRICTED_GROUP_NAMES}
    found: set[int] = set()
    for group in db.query(Group).all():
        if _normalize(group.name) in wanted or int(group.id) in RESTRICTED_GROUP_IDS:
            found.add(int(group.id))
    return found or set(RESTRICTED_GROUP_IDS)
def is_restricted_group(db: Session, group_id: Any) -> bool:
    if group_id in (None, ""):
        return False
    try:
        value = int(str(group_id).strip())
    except (TypeError, ValueError):
        return False
    return value in restricted_group_ids(db)
def is_restricted_group_id(group_id: Any) -> bool:
    if group_id in (None, ""):
        return False
    try:
        return int(str(group_id).strip()) in RESTRICTED_GROUP_IDS
    except (TypeError, ValueError):
        return False
def may_access_restricted(operator: Operator | None) -> bool:
    if operator is None:
        return False
    if not getattr(operator, "enabled", True):
        return False
    return role_of(operator) in {ROLE_ADMIN, ROLE_TEACHER}
def visible_group_ids(db: Session, operator: Operator | None) -> set[int] | None:
    if may_access_restricted(operator):
        return None
    return restricted_group_ids(db)
def guard_group(db: Session, operator: Operator | None, group_id: Any, *,
                action: str = "使用") -> None:
    if not is_restricted_group(db, group_id):
        return
    if may_access_restricted(operator):
        return
    raise errors.AppError(
        errors.FORBIDDEN,
        f"这个分组是受限精品组，学员不能{action}，请联系老师处理",
        status=403, details={"groupId": str(group_id),
                            "groups": list(RESTRICTED_GROUP_NAMES)})
def guard_products(db: Session, operator: Operator | None,
                   product_group_ids: Any, *, action: str = "使用") -> None:
    if may_access_restricted(operator):
        return
    restricted = restricted_group_ids(db)
    if not restricted:
        return
    blocked: list[str] = []
    for group_id in product_group_ids:
        if group_id in (None, ""):
            continue
        try:
            value = int(str(group_id).strip())
        except (TypeError, ValueError):
            continue
        if value in restricted:
            blocked.append(str(value))
    if not blocked:
        return
    raise errors.AppError(
        errors.FORBIDDEN,
        f"这批商品里有 {len(set(blocked))} 个受限精品分组，学员不能{action}，"
        "请联系老师处理",
        status=403, details={"groupId": sorted(set(blocked)),
                            "groups": list(RESTRICTED_GROUP_NAMES)})
def filter_group_options(groups: list[dict[str, Any]],
                         db: Session, operator: Operator | None
                         ) -> list[dict[str, Any]]:
    if may_access_restricted(operator):
        return groups
    restricted = restricted_group_ids(db)
    kept = []
    for group in groups:
        try:
            gid = int(str(group.get("id") or group.get("groupId") or "").strip())
        except (TypeError, ValueError):
            kept.append(group)
            continue
        if gid in restricted:
            continue
        kept.append(group)
    return kept
__all__ = [
    "RESTRICTED_GROUP_NAMES",
    "RESTRICTED_GROUP_IDS",
    "filter_group_options",
    "guard_group",
    "guard_products",
    "is_restricted_group",
    "may_access_restricted",
    "restricted_group_ids",
    "visible_group_ids",
    "ROLE_MEMBER",
]
