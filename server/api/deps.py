from __future__ import annotations
import secrets
from collections.abc import Iterator
from typing import Annotated
from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session
from core import errors
from core.config import get_settings
from db.session import get_db as _get_db
from models.account import Account
from models.operator import Operator
from services import account_service, operator_service, setting_service
def get_db() -> Iterator[Session]:
    yield from _get_db()
DbSession = Annotated[Session, Depends(get_db)]
def _token_from_headers(authorization: str | None, local_token: str | None) -> str:
    if authorization:
        text = authorization.strip()
        if text.lower().startswith("bearer "):
            return text[7:].strip()
        if text:
            return text
    return (local_token or "").strip()
def _same_secret(supplied: str, expected: str) -> bool:
    try:
        return secrets.compare_digest(supplied, expected)
    except TypeError:
        return False
def _is_shared_client_token(supplied: str) -> bool:
    client_token = (getattr(get_settings(), "client_token", "") or "").strip()
    return bool(client_token and _same_secret(supplied, client_token))
def _reject_client_identity() -> None:
    raise errors.AppError(errors.TOKEN_INVALID,
                          "共享客户端令牌不能访问业务数据；请先登录个人账号",
                          status=401)
def require_token(
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_local_token: Annotated[str | None, Header(alias="X-Local-Token")] = None,
    db: Session = Depends(get_db),
) -> str:
    supplied = _token_from_headers(authorization, x_local_token)
    if not supplied:
        raise errors.AppError(errors.AUTH_REQUIRED,
                              "缺少访问令牌：请带上 Authorization: Bearer <token>",
                              status=401)
    settings = get_settings()
    if _is_shared_client_token(supplied):
        _reject_client_identity()
    if _same_secret(supplied, settings.local_secret()):
        if settings.shared_mode:
            raise errors.AppError(
                errors.TOKEN_INVALID,
                "共享部署不接受本机令牌；请用个人账号登录后携带个人令牌",
                status=401)
        return supplied
    operator = operator_service.resolve(db, supplied)
    if operator is not None:
        if operator.name == operator_service.CLIENT_OPERATOR_NAME:
            _reject_client_identity()
        operator_service.require_enabled(operator)
        return supplied
    raise errors.AppError(errors.TOKEN_INVALID, "访问令牌不正确", status=401)
def _authenticate(db: Session, supplied: str) -> Operator:
    settings = get_settings()
    if _is_shared_client_token(supplied):
        _reject_client_identity()
    if _same_secret(supplied, settings.local_secret()):
        if settings.shared_mode:
            raise errors.AppError(
                errors.TOKEN_INVALID,
                "共享部署不接受本机令牌；请用个人账号登录",
                status=401)
        return operator_service.ensure_default(db)
    operator = operator_service.resolve(db, supplied)
    if operator is not None:
        if operator.name == operator_service.CLIENT_OPERATOR_NAME:
            _reject_client_identity()
        return operator
    raise errors.AppError(errors.TOKEN_INVALID, "访问令牌不正确", status=401)
def _declared_operator(db: Session, declared: str) -> Operator | None:
    from urllib.parse import unquote
    text = (declared or "").strip()
    if not text:
        return None
    operator = operator_service.resolve_declared(db, text)
    if operator is not None:
        return operator
    decoded = unquote(text).strip()
    if decoded and decoded != text:
        return operator_service.resolve_declared(db, decoded)
    return None
def _require_credential(db: Session, supplied: str, operator: Operator) -> None:
    if not supplied:
        raise errors.AppError(errors.AUTH_REQUIRED,
                              "缺少访问令牌：请带上 Authorization: Bearer <token>",
                              status=401)
    authenticated = _authenticate(db, supplied)
    if authenticated.id != operator.id:
        raise errors.AppError(errors.FORBIDDEN,
                              "操作员身份与访问令牌不匹配", status=403)
def current_operator(
    db: DbSession,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_local_token: Annotated[str | None, Header(alias="X-Local-Token")] = None,
    x_operator: Annotated[str | None, Header(alias="X-Operator")] = None,
) -> Operator:
    auth_token = _token_from_headers(authorization, x_local_token)
    declared = (x_operator or "").strip()
    if not declared and not auth_token:
        raise errors.AppError(errors.AUTH_REQUIRED,
                              "缺少访问令牌：请带上 Authorization: Bearer <token>",
                              status=401)
    if declared:
        operator = _declared_operator(db, declared)
        if operator is None:
            raise errors.AppError(
                errors.TOKEN_INVALID,
                f"未知的操作员「{declared[:32]}」：请先在操作员页添加，或改用操作员 token",
                status=401)
        _require_credential(db, auth_token, operator)
    else:
        operator = _authenticate(db, auth_token)
    operator_service.require_enabled(operator)
    operator_service.touch(db, operator)
    db.info["account_request_operator"] = (
        int(operator.id), operator_service.role_of(operator))
    return operator
OperatorDep = Annotated[Operator, Depends(current_operator)]
def require_password_change_complete(request: Request,
                                    operator: OperatorDep) -> Operator:
    if (operator.must_change_password
            and request.url.path not in {
                "/api/v1/auth/change-password",
                "/api/v1/auth/complete-password-setup",
            }):
        raise errors.AppError(
            "PASSWORD_CHANGE_REQUIRED", "首次登录请先修改密码", status=403,
            details={"reason": "password_change_required"})
    return operator
def require_permission(permission: str):
    def checker(operator: OperatorDep) -> Operator:
        return operator_service.require_role(operator, permission)
    checker.permission = permission
    return Depends(checker)
def require_admin(operator: OperatorDep) -> Operator:
    return operator_service.require_role(operator, "admin")
AdminDep = Annotated[Operator, Depends(require_admin)]
def optional_operator(
    db: DbSession,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_local_token: Annotated[str | None, Header(alias="X-Local-Token")] = None,
    x_operator: Annotated[str | None, Header(alias="X-Operator")] = None,
) -> Operator | None:
    auth_token = _token_from_headers(authorization, x_local_token)
    declared = (x_operator or "").strip()
    if not declared and not auth_token:
        return None
    if declared:
        operator = _declared_operator(db, declared)
        if operator is None:
            raise errors.AppError(
                errors.TOKEN_INVALID,
                f"未知的操作员「{declared[:32]}」：请先在操作员页添加，或改用操作员 token",
                status=401)
        _require_credential(db, auth_token, operator)
    else:
        operator = _authenticate(db, auth_token)
    return operator
OptionalOperatorDep = Annotated[Operator | None, Depends(optional_operator)]
def require_writable(db: Session) -> None:
    if setting_service.is_read_only(db):
        raise errors.read_only()
def optional_account(db: Session) -> Account | None:
    return account_service.current_account(db)
def require_account(db: Session) -> Account:
    account = account_service.current_account(db)
    if account is None:
        raise errors.not_connected()
    return account
def account_by_id(db: Session, account_id: str | None) -> Account:
    return account_service.require_account(db, account_id)
def request_id_of(request: Request) -> str:
    return getattr(request.state, "request_id", "") or ""
def track_client(request: Request) -> None:
    from services import share_service
    authenticated = bool(
        (request.headers.get("Authorization") or "").strip()
        or (request.headers.get("X-Local-Token") or "").strip()
    )
    share_service.note_client(request, authenticated=authenticated)
def client_version(request: Request) -> str:
    return request.headers.get("X-Client-Version", "")
def request_credentials(
    x_miaoshou_app_key: Annotated[str | None, Header(alias="X-Miaoshou-AppKey")] = None,
    x_miaoshou_app_secret: Annotated[str | None, Header(alias="X-Miaoshou-AppSecret")] = None,
) -> tuple[str, str] | None:
    key = (x_miaoshou_app_key or "").strip()
    secret = (x_miaoshou_app_secret or "").strip()
    if not key or not secret:
        return None
    return key, secret
CredentialsHeader = Annotated[tuple[str, str] | None, Depends(request_credentials)]
