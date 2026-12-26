from __future__ import annotations
from typing import Any
from fastapi import APIRouter, Depends, Query
from pydantic import ConfigDict, Field
from api.deps import (
    AdminDep,
    DbSession,
    OperatorDep,
    require_password_change_complete,
    require_permission,
    require_writable,
)
from core import errors
from schemas.common import CamelModel
from services import audit_service, operator_binding_service, operator_service
router = APIRouter(prefix="/operators", tags=["操作员"])
audit_router = APIRouter(prefix="/audit-logs", tags=["操作员"])
class StudentCreateRequest(CamelModel):
    name: str = Field(min_length=1, max_length=64)
    username: str = Field(max_length=64)
    password: str = Field(min_length=8, max_length=128)
    email: str | None = Field(default=None, max_length=254)
class PasswordResetRequest(CamelModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=8, max_length=128)
    username: str | None = Field(default=None, max_length=64)
def _require_teacher_or_admin(operator: Any) -> None:
    if operator_service.role_of(operator) not in {
            operator_service.ROLE_ADMIN, operator_service.ROLE_TEACHER}:
        raise errors.AppError("FORBIDDEN", "无权管理学员账号", status=403)
def _require_superadmin_target(db: DbSession, operator_id: str,
                               operator: Any) -> Any:
    target = operator_service.get(db, operator_id)
    if (operator_service.is_superadmin(db, target)
            and not operator_service.is_superadmin(db, operator)):
        raise errors.AppError(
            "FORBIDDEN", "只有最高权限账号可以管理最高权限账号", status=403,
            details={"reason": "superadmin_target"})
    return target
@router.post("/students", status_code=201,
             dependencies=[Depends(require_password_change_complete)])
def create_student(payload: StudentCreateRequest, db: DbSession,
                   operator: OperatorDep) -> dict[str, Any]:
    _require_teacher_or_admin(operator)
    require_writable(db)
    row = operator_service.create_student(
        db, payload.name, payload.username, payload.password, email=payload.email)
    db.commit()
    audit_service.record(db, operator=operator, action="operator.student_create",
                         target_kind="operator", target_id=str(row.id),
                         detail={"name": row.name, "role": operator_service.ROLE_MEMBER,
                                 "hasEmail": bool(row.email)})
    db.commit()
    return {"operator": operator_service.serialize(row)}
@router.post("/{operator_id}/reset-password",
             dependencies=[Depends(require_password_change_complete)])
def reset_student_password(operator_id: str, payload: PasswordResetRequest,
                           db: DbSession, operator: OperatorDep) -> dict[str, bool]:
    _require_teacher_or_admin(operator)
    target = operator_service.get(db, operator_id)
    if operator_service.role_of(target) != operator_service.ROLE_MEMBER:
        raise errors.AppError("FORBIDDEN", "只能重置学员账号密码", status=403)
    require_writable(db)
    operator_service.set_password(
        db, target, payload.password, must_change=True, rotate_token=True,
        username=payload.username)
    db.commit()
    audit_service.record(db, operator=operator, action="operator.student_reset_password",
                         target_kind="operator", target_id=str(target.id),
                         detail={"role": operator_service.ROLE_MEMBER,
                                 "hasEmail": bool(target.email)})
    db.commit()
    return {"ok": True}
class OperatorCreateRequest(CamelModel):
    name: str = ""
    isAdmin: bool = False
    admin: bool | None = None
    role: str | None = None
    email: str | None = Field(default=None, max_length=254)
class OperatorPatchRequest(CamelModel):
    name: str | None = None
    enabled: bool | None = None
    role: str | None = None
@router.get("", summary="操作员列表（不含 token）")
def list_operators(db: DbSession,
                   operator: OperatorDep) -> dict[str, Any]:
    current = operator
    if current is None:
        current = operator_service.ensure_default(db)
        db.flush()
    can_manage_accounts = operator_service.role_of(operator) in {
        operator_service.ROLE_ADMIN, operator_service.ROLE_TEACHER}
    current_data = operator_service.serialize(current)
    current_data["canManageRoles"] = operator_service.is_superadmin(db, current)
    if operator_service.is_superadmin(db, current):
        current_data["role"] = operator_service.ROLE_ADMIN
        current_data["admin"] = True
        current_data["isAdmin"] = True
    if can_manage_accounts:
        rows = operator_service.list_all(db)
        miaoshou_bindings = operator_binding_service.student_miaoshou_bindings(db)
        for row in rows:
            bindings = miaoshou_bindings.get(row["id"], [])
            row["miaoshouBindings"] = bindings
            row["miaoshouBinding"] = bindings[0] if bindings else None
        current_bindings = miaoshou_bindings.get(str(current.id), [])
        current_data["miaoshouBindings"] = current_bindings
        current_data["miaoshouBinding"] = current_bindings[0] if current_bindings else None
        if operator_service.is_superadmin(db, current):
            for row in rows:
                if row["id"] == str(current.id):
                    row["role"] = operator_service.ROLE_ADMIN
                    row["admin"] = True
                    row["isAdmin"] = True
    else:
        current_data.pop("username", None)
        current_data.pop("hasLoginCredentials", None)
        rows = [current_data]
    return {
        "operators": rows,
        "items": rows,
        "total": len(rows),
        "current": current_data,
    }
@router.post("", status_code=201, summary="新增操作员（返回的 token 只出现这一次）")
def create_operator(payload: OperatorCreateRequest, db: DbSession,
                    operator: AdminDep) -> dict[str, Any]:
    require_writable(db)
    is_admin = bool(payload.isAdmin if payload.admin is None else payload.admin)
    if payload.role is not None and payload.role not in operator_service.VALID_ROLES:
        raise errors.validation(
            f"角色无效：{payload.role}，可选 admin/teacher/member",
            field="role", value=payload.role)
    role = payload.role
    if role is None:
        role = operator_service.ROLE_ADMIN if is_admin else operator_service.ROLE_MEMBER
    if role == operator_service.ROLE_ADMIN:
        raise errors.validation("不能创建新的最高权限账号", field="role")
    if role == operator_service.ROLE_TEACHER and not operator_service.is_superadmin(db, operator):
        raise errors.AppError("FORBIDDEN", "只有最高权限账号可以设置老师身份", status=403)
    is_admin = role == operator_service.ROLE_ADMIN
    row, token = operator_service.create(db, payload.name, is_admin=is_admin,
                                          role=role, email=payload.email)
    db.commit()
    audit_service.record(db, operator=operator, action="operator.create",
                         target_kind="operator", target_id=str(row.id),
                         detail={"name": row.name, "admin": bool(row.is_admin),
                                  "role": role, "hasEmail": bool(row.email)})
    db.commit()
    return {"operator": operator_service.serialize(row), "token": token}
@router.patch("/{operator_id}", summary="改名 / 重新启用")
def patch_operator(operator_id: str, payload: OperatorPatchRequest,
                   db: DbSession, operator: AdminDep) -> dict[str, Any]:
    require_writable(db)
    if payload.name is None and payload.enabled is None and payload.role is None:
        raise errors.validation("至少提供一个要修改的字段（name / enabled / role）",
                                field="name")
    if payload.enabled is not None or payload.role is not None:
        operator_service.acquire_manager_mutation_lock(db)
    target = _require_superadmin_target(db, operator_id, operator)
    result: dict[str, Any] = {}
    if payload.role is not None:
        if not operator_service.is_superadmin(db, operator):
            raise errors.AppError("FORBIDDEN", "只有最高权限账号可以设置老师身份", status=403)
        if (int(target.id) == int(operator.id)
                and operator_service.is_superadmin(db, target)
                and payload.role != operator_service.ROLE_ADMIN):
            raise errors.AppError(
                "FORBIDDEN", "最高权限账号不能自行降级", status=403,
                details={"reason": "superadmin_self_demotion"})
        if payload.role == operator_service.ROLE_ADMIN:
            raise errors.validation("不能分配最高权限身份", field="role")
        result = operator_service.set_role(
            db, operator_id, payload.role,
            is_admin_operator=operator_service.can(operator, "admin"))
        db.commit()
        audit_service.record(db, operator=operator, action="operator.set_role",
                             target_kind="operator", target_id=str(operator_id),
                             detail={"name": result["name"], "role": payload.role})
        db.commit()
    if payload.name is not None:
        row = target
        old_name = row.name
        result = operator_service.rename(db, operator_id, payload.name)
        db.commit()
        audit_service.record(db, operator=operator, action="operator.rename",
                             target_kind="operator", target_id=str(operator_id),
                             detail={"from": old_name, "to": result["name"]})
        db.commit()
    if payload.enabled is not None:
        if payload.enabled:
            result = operator_service.enable(
                db, operator_id,
                is_admin_operator=operator_service.can(operator, "admin"))
            db.commit()
            audit_service.record(db, operator=operator, action="operator.enable",
                                 target_kind="operator", target_id=str(operator_id),
                                 detail={"name": result["name"]})
            db.commit()
        else:
            result = _disable(db, operator_id, operator)
    return {"operator": result}
def _disable(db: DbSession, operator_id: str, operator: Any) -> dict[str, Any]:
    try:
        is_self = int(operator.id) == int(operator_id)
    except (TypeError, ValueError):
        is_self = False
    if is_self:
        raise errors.forbidden("不能停用自己的账号", reason="self")
    operator_service.acquire_manager_mutation_lock(db)
    _require_superadmin_target(db, operator_id, operator)
    result = operator_service.disable(
        db, operator_id,
        is_admin_operator=operator_service.can(operator, "admin"))
    db.commit()
    audit_service.record(db, operator=operator, action="operator.disable",
                         target_kind="operator", target_id=str(operator_id),
                         detail={"name": result["name"]})
    db.commit()
    return result
@router.post("/{operator_id}/disable", summary="停用（老师；不能停自己/最后一位老师）")
def disable_operator(operator_id: str, db: DbSession,
                     operator: AdminDep) -> dict[str, Any]:
    require_writable(db)
    return {"operator": _disable(db, operator_id, operator)}
@router.post("/{operator_id}/enable", summary="重新启用（老师）")
def enable_operator(operator_id: str, db: DbSession,
                    operator: AdminDep) -> dict[str, Any]:
    require_writable(db)
    operator_service.acquire_manager_mutation_lock(db)
    _require_superadmin_target(db, operator_id, operator)
    result = operator_service.enable(
        db, operator_id, is_admin_operator=operator_service.can(operator, "admin"))
    db.commit()
    audit_service.record(db, operator=operator, action="operator.enable",
                         target_kind="operator", target_id=str(operator_id),
                         detail={"name": result["name"]})
    db.commit()
    return {"operator": result}
@router.post("/{operator_id}/rotate", summary="重发 token（旧 token 立即失效）")
def rotate_operator(operator_id: str, db: DbSession,
                    operator: AdminDep) -> dict[str, Any]:
    require_writable(db)
    _require_superadmin_target(db, operator_id, operator)
    result, token = operator_service.rotate(db, operator_id)
    db.commit()
    audit_service.record(db, operator=operator, action="operator.rotate",
                         target_kind="operator", target_id=str(operator_id),
                         detail={"name": result["name"]})
    db.commit()
    return {"operator": result, "token": token}
@audit_router.get("", summary="审计流水（谁做的、什么时候、结果）",
                  dependencies=[require_permission("admin")])
def list_audit_logs(
    db: DbSession,
    operator: OperatorDep,
    operatorId: str | None = None,
    action: str | None = None,
    targetKind: str | None = None,
    targetId: str | None = None,
    result: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    before: float | None = None,
) -> dict[str, Any]:
    return audit_service.query(
        db, operator_id=operatorId, action=action, target_kind=targetKind,
        target_id=targetId, result=result, limit=limit, before=before)
