from __future__ import annotations
import hashlib
import hmac
import logging
import random
import secrets
import string
from typing import Any
from sqlalchemy import func, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from core import errors
from core.config import get_settings
from core.utils import clean_text, is_valid_email_address, now_ts
from models.operator import Operator
from models.operator_token import OperatorToken
logger = logging.getLogger(__name__)
_SHORT_ID_CHARS = string.digits
def _generate_short_id(db: Session) -> str:
    for _ in range(20):
        sid = "".join(random.choices(_SHORT_ID_CHARS, k=6))
        if not db.query(Operator).filter(Operator.short_id == sid).one_or_none():
            return sid
    return "".join(random.choices(_SHORT_ID_CHARS, k=8))
OPERATOR_HEADER = "X-Operator"
DEFAULT_OPERATOR_NAME = "本机"
TOUCH_INTERVAL_SECONDS = 60.0
NAME_MAX_LENGTH = 64
USERNAME_MAX_LENGTH = 64
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128
TOKEN_HASH_PREFIX = "sha256:"
DUMMY_PASSWORD_HASH = (
    "scrypt$000102030405060708090a0b0c0d0e0f$"
    "336e0228bfeba2457ef167649c11500343eb97253102869ecf5048c9acf5ee40"
    "4c958fa567fd6faa313f2bfaac899d89b58259b2b7e50867081eab98ff037e88"
)
ROLE_ADMIN = "admin"
ROLE_TEACHER = "teacher"
ROLE_MEMBER = "member"
VALID_ROLES = {ROLE_ADMIN, ROLE_TEACHER, ROLE_MEMBER}
ROLE_PERMISSIONS: dict[str, set[str]] = {
    ROLE_ADMIN: {"*"},
    ROLE_TEACHER: {"*"},
    ROLE_MEMBER: {"warehouse", "words", "product_claim", "publish_claimed",
                  "workflow.settings",
                  "account.bind", "schedule", "automation"},
}
def is_superadmin(db: Session, operator: Operator) -> bool:
    role = role_of(operator)
    if role == ROLE_ADMIN:
        return True
    if role != ROLE_TEACHER or not operator.enabled:
        return False
    has_admin = (db.query(Operator.id)
                 .filter(Operator.enabled.is_(True),
                         or_(Operator.is_admin.is_(True),
                             Operator.role == ROLE_ADMIN))
                 .first() is not None)
    if has_admin:
        return False
    first_teacher = (db.query(Operator.id)
                     .filter(Operator.enabled.is_(True),
                             Operator.is_admin.is_(False),
                             Operator.role == ROLE_TEACHER)
                     .order_by(Operator.id.asc())
                     .first())
    return bool(first_teacher and int(first_teacher[0]) == int(operator.id))
def normalize_username(value: Any) -> str:
    text = str(value or "").strip()
    normalized = text.casefold()
    if (not normalized or len(normalized) > USERNAME_MAX_LENGTH
            or any(ch.isspace() for ch in normalized)):
        raise errors.validation("用户名长度为 1-64 个字符且不能包含空白", field="username")
    return normalized
def normalize_email(value: Any, *, required: bool = True) -> str | None:
    text = str(value or "").strip().lower()
    if not text and not required:
        return None
    if not is_valid_email_address(text):
        raise errors.validation("邮箱格式不正确", field="email")
    return text
def normalize_deliverable_email(value: Any) -> str:
    text = normalize_email(value)
    assert text is not None
    return text
def normalize_login_identifier(value: Any) -> str:
    text = str(value or "").strip()
    if "@" in text:
        try:
            return normalize_email(text) or ""
        except errors.AppError:
            return normalize_username(text)
    return normalize_username(text)
def mask_email(value: str | None) -> str | None:
    if not value:
        return None
    local, _, domain = value.partition("@")
    if len(local) <= 1:
        masked_local = "***"
    elif len(local) == 2:
        masked_local = f"{local[0]}***"
    else:
        masked_local = f"{local[0]}***{local[-1]}"
    domain_parts = domain.rsplit(".", 1)
    if len(domain_parts) == 2 and domain_parts[0]:
        masked_domain = f"{domain_parts[0][0]}***.{domain_parts[1]}"
    else:
        masked_domain = "***"
    return f"{masked_local}@{masked_domain}"
def hash_password(password: str) -> str:
    if len(password) < PASSWORD_MIN_LENGTH or len(password) > PASSWORD_MAX_LENGTH:
        raise errors.validation("密码长度必须为 8-128 个字符", field="password")
    if not password.strip():
        raise errors.validation("密码不能全为空白", field="password")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"
def verify_password(password: str, encoded: str | None) -> bool:
    if not encoded or len(password) > PASSWORD_MAX_LENGTH:
        return False
    try:
        scheme, salt_hex, digest_hex = encoded.split("$", 2)
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex),
                                n=2**14, r=8, p=1)
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, UnicodeError):
        return False
def hash_token(token: str) -> str:
    return TOKEN_HASH_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()
def role_of(operator: Operator) -> str:
    if operator.is_admin:
        return ROLE_ADMIN
    if operator.role and operator.role in VALID_ROLES:
        return operator.role
    return ROLE_MEMBER
CLIENT_OPERATOR_NAME = "客户端"
def can(operator: Operator, permission: str) -> bool:
    role = role_of(operator)
    perms = ROLE_PERMISSIONS.get(role, set())
    return "*" in perms or permission in perms
def require_role(operator: Operator, permission: str) -> Operator:
    if not can(operator, permission):
        role = role_of(operator)
        raise errors.AppError(
            "FORBIDDEN",
            f"当前角色（{role}）没有「{permission}」权限，请联系老师",
            status=403,
            details={"role": role, "permission": permission})
    return operator
def ensure_default(db: Session) -> Operator:
    secret = get_settings().local_secret()
    row = (db.query(Operator)
           .filter(Operator.name == DEFAULT_OPERATOR_NAME).one_or_none())
    if row is None:
        row = Operator(name=DEFAULT_OPERATOR_NAME, token=hash_token(secret),
                       enabled=True, is_admin=True, created_at=now_ts())
        db.add(row)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            row = (db.query(Operator)
                   .filter(Operator.name == DEFAULT_OPERATOR_NAME).one_or_none())
            if row is None:
                raise
        return row
    if row.token != hash_token(secret):
        row.token = hash_token(secret)
        db.flush()
    return row
def ensure_client(db: Session) -> Operator:
    token = (getattr(get_settings(), "client_token", "") or "").strip()
    if not token:
        raise errors.AppError(
            errors.AUTH_REQUIRED,
            "共享部署未配置客户端令牌（AOHUANG_CLIENT_TOKEN）", status=401)
    row = (db.query(Operator)
           .filter(Operator.name == CLIENT_OPERATOR_NAME).one_or_none())
    digest = hash_token(token)
    if row is None:
        row = Operator(name=CLIENT_OPERATOR_NAME, token=digest,
                       enabled=True, is_admin=False,
                       role=ROLE_MEMBER, created_at=now_ts())
        db.add(row)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            row = (db.query(Operator)
                   .filter(Operator.name == CLIENT_OPERATOR_NAME).one_or_none())
            if row is None:
                raise
        return row
    if row.token != digest or not row.enabled:
        row.token = digest
        row.enabled = True
        db.flush()
    return row
def migrate_legacy_tokens(db: Session) -> int:
    rows = db.query(Operator).all()
    changed = 0
    for row in rows:
        if not row.token or row.token.startswith(TOKEN_HASH_PREFIX):
            continue
        row.token = hash_token(row.token)
        changed += 1
    if changed:
        db.flush()
    return changed
def resolve(db: Session, supplied: str) -> Operator | None:
    text = (supplied or "").strip()
    if not text:
        return None
    digest = hash_token(text)
    extra = (db.query(OperatorToken)
             .filter(OperatorToken.token_hash == digest)
             .one_or_none())
    if extra is not None:
        row = db.query(Operator).filter(Operator.id == extra.operator_id).one_or_none()
        if row is not None:
            return row
    row = db.query(Operator).filter(Operator.token == digest).one_or_none()
    if row is not None:
        return row
    row = db.query(Operator).filter(Operator.token == text).one_or_none()
    if row is not None:
        row.token = hash_token(text)
        db.flush()
    return row
def resolve_declared(db: Session, supplied: str) -> Operator | None:
    text = (supplied or "").strip()
    if not text:
        return None
    row = resolve(db, text)
    if row is not None:
        return row
    return db.query(Operator).filter(Operator.name == text).one_or_none()
def require_enabled(operator: Operator | None) -> Operator:
    if operator is None:
        raise errors.AppError(errors.TOKEN_INVALID, "访问令牌不正确", status=401)
    if not operator.enabled:
        raise errors.AppError(
            errors.TOKEN_INVALID,
            f"操作员「{operator.name}」已被停用，请联系管理员重新启用或换用其它身份",
            status=403, details={"operatorId": operator.id, "enabled": False})
    return operator
def _clean_name(name: Any) -> str:
    text = clean_text(str(name or "")).strip()
    if not text:
        raise errors.validation("操作员名字不能为空", field="name")
    if len(text) > NAME_MAX_LENGTH:
        raise errors.validation(f"操作员名字不能超过 {NAME_MAX_LENGTH} 个字符",
                                field="name", value=len(text))
    return text
def _email_exists(db: Session, email: str, *, exclude_id: int | None = None) -> bool:
    query = db.query(Operator.id).filter(func.lower(func.trim(Operator.email)) == email)
    if exclude_id is not None:
        query = query.filter(Operator.id != exclude_id)
    return query.first() is not None
def _unique_registration_name(db: Session, name: Any) -> str:
    base = _clean_name(name)
    if db.query(Operator.id).filter(Operator.name == base).first() is None:
        return base
    suffix = 2
    while True:
        marker = f" ({suffix})"
        candidate = f"{base[:NAME_MAX_LENGTH - len(marker)].rstrip()}{marker}"
        if db.query(Operator.id).filter(Operator.name == candidate).first() is None:
            return candidate
        suffix += 1
def create(db: Session, name: Any, *, is_admin: bool = False,
           role: str | None = None, email: Any = None) -> tuple[Operator, str]:
    text = _clean_name(name)
    exists = db.query(Operator).filter(Operator.name == text).one_or_none()
    if exists is not None:
        raise errors.duplicate_name(f"操作员「{text}」已存在", name=text)
    resolved_role = role if role in VALID_ROLES else (ROLE_ADMIN if is_admin else ROLE_MEMBER)
    normalized_email = normalize_email(email, required=False)
    if normalized_email is not None and _email_exists(db, normalized_email):
        raise errors.validation("邮箱已绑定其他账号", field="email")
    token = secrets.token_urlsafe(32)
    row = Operator(name=text, token=hash_token(token), enabled=True,
                   email=normalized_email,
                   is_admin=(resolved_role == ROLE_ADMIN),
                   role=resolved_role, created_at=now_ts(),
                   short_id=_generate_short_id(db))
    db.add(row)
    db.flush()
    return row, token
def _set_email(db: Session, row: Operator, value: Any) -> None:
    normalized = normalize_email(value, required=False)
    if normalized is not None and _email_exists(db, normalized, exclude_id=row.id):
        raise errors.validation("邮箱已绑定其他账号", field="email")
    if normalized != row.email:
        row.email_verified = False
    row.email = normalized
def create_student(db: Session, name: Any, username: Any, password: str,
                   *, email: Any = None) -> Operator:
    clean_username = normalize_username(username)
    if db.query(Operator).filter(Operator.username == clean_username).one_or_none():
        raise errors.validation("用户名已存在", field="username")
    normalized_email = normalize_email(email, required=False)
    if normalized_email is not None and _email_exists(db, normalized_email):
        raise errors.validation("邮箱已绑定其他账号", field="email")
    row = Operator(
        name=_clean_name(name), username=clean_username,
        email=normalized_email,
        password_hash=hash_password(password),
        token=hash_token(secrets.token_urlsafe(32)),
        enabled=True, is_admin=False, role=ROLE_MEMBER,
        must_change_password=True, created_at=now_ts(),
        short_id=_generate_short_id(db),
    )
    db.add(row)
    db.flush()
    return row
def register_email_account(db: Session, name: Any, email: Any,
                           password: str) -> tuple[Operator, str]:
    normalized_email = normalize_email(email)
    if _email_exists(db, normalized_email):
        raise errors.AppError("CONFLICT", "该邮箱已注册", status=409)
    display_name = _unique_registration_name(db, name)
    try:
        row, token = create(db, display_name, role=ROLE_MEMBER, email=normalized_email)
        row.password_hash = hash_password(password)
        row.must_change_password = False
        row.email_verified = True
        db.flush()
        return row, token
    except IntegrityError:
        db.rollback()
        if _email_exists(db, normalized_email):
            raise errors.AppError("CONFLICT", "该邮箱已注册", status=409) from None
        raise
def authenticate_password(db: Session, username: Any, password: str) -> tuple[Operator, str] | None:
    try:
        identifier = normalize_login_identifier(username)
    except Exception:
        return None
    if "@" in identifier:
        row = (db.query(Operator)
               .filter(func.lower(func.trim(Operator.email)) == identifier)
               .one_or_none())
        if row is None:
            row = db.query(Operator).filter(Operator.username == identifier).one_or_none()
    else:
        row = db.query(Operator).filter(Operator.username == identifier).one_or_none()
    encoded_hash = (row.password_hash if row is not None and row.enabled
                    else DUMMY_PASSWORD_HASH)
    password_matches = verify_password(password, encoded_hash)
    if row is None or not row.enabled or not password_matches:
        return None
    token = secrets.token_urlsafe(32)
    if row.multi_device:
        db.add(OperatorToken(operator_id=row.id, token_hash=hash_token(token)))
    else:
        row.token = hash_token(token)
    return row, token
def authenticate_verified_email(db: Session, email: Any) -> tuple[Operator, str] | None:
    try:
        normalized_email = normalize_deliverable_email(email)
    except errors.AppError:
        return None
    row = (db.query(Operator)
           .filter(func.lower(func.trim(Operator.email)) == normalized_email,
                   Operator.enabled.is_(True),
                   Operator.email_verified.is_(True))
           .one_or_none())
    if row is None:
        return None
    token = secrets.token_urlsafe(32)
    row.token = hash_token(token)
    return row, token
def set_password(db: Session, row: Operator, password: str, *, must_change: bool,
                 rotate_token: bool = False, username: Any = None,
                 email: Any = None) -> str | None:
    if username is not None:
        clean_username = normalize_username(username)
        clash = (db.query(Operator)
                 .filter(Operator.username == clean_username, Operator.id != row.id)
                 .one_or_none())
        if clash is not None:
            raise errors.validation("用户名已存在", field="username")
        row.username = clean_username
    if email is not None:
        _set_email(db, row, email)
    row.password_hash = hash_password(password)
    row.must_change_password = must_change
    if rotate_token:
        token = secrets.token_urlsafe(32)
        row.token = hash_token(token)
        return token
    return None
def list_all(db: Session) -> list[dict[str, Any]]:
    rows = db.query(Operator).order_by(Operator.id.asc()).all()
    return [serialize(row) for row in rows]
def serialize(row: Operator) -> dict[str, Any]:
    display_name = row.name or ""
    if (display_name == DEFAULT_OPERATOR_NAME
            and row.username and row.password_hash):
        display_name = row.username
    return {
        "id": str(row.id),
        "name": display_name,
        "shortId": row.short_id or "",
        "username": row.username,
        "email": mask_email(row.email),
        "hasEmail": bool(row.email),
        "emailVerified": bool(row.email_verified),
        "hasLoginCredentials": bool((row.username or row.email) and row.password_hash),
        "enabled": bool(row.enabled),
        "admin": bool(row.is_admin),
        "isAdmin": bool(row.is_admin),
        "role": role_of(row),
        "createdAt": row.created_at,
        "lastActiveAt": row.last_seen_at,
        "lastSeenAt": row.last_seen_at,
        "builtin": ((row.name or "") == DEFAULT_OPERATOR_NAME
                    and not (row.username and row.password_hash)),
    }
def get(db: Session, operator_id: Any) -> Operator:
    try:
        ident = int(str(operator_id))
    except (TypeError, ValueError):
        raise errors.not_found(f"操作员 {operator_id} 不存在",
                               operatorId=str(operator_id)) from None
    row = db.query(Operator).filter(Operator.id == ident).one_or_none()
    if row is None:
        raise errors.not_found(f"操作员 {operator_id} 不存在", operatorId=str(operator_id))
    return row
def rename(db: Session, operator_id: Any, name: Any) -> dict[str, Any]:
    row = get(db, operator_id)
    text = _clean_name(name)
    clash = (db.query(Operator)
             .filter(Operator.name == text, Operator.id != row.id).one_or_none())
    if clash is not None:
        raise errors.duplicate_name(f"操作员「{text}」已存在", name=text)
    row.name = text
    db.flush()
    return serialize(row)
def _require_admin(is_admin_operator: bool, action: str) -> None:
    if not is_admin_operator:
        raise errors.AppError(
            "FORBIDDEN", f"只有老师可以{action}", status=403,
            details={"reason": "not_admin"})
def acquire_manager_mutation_lock(db: Session) -> None:
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"),
                   {"key": 684_210_772})
    elif dialect == "sqlite":
        if db.in_transaction():
            db.execute(text(
                "UPDATE operators SET enabled = enabled "
                "WHERE id = (SELECT MIN(id) FROM operators)"))
        else:
            db.execute(text("BEGIN IMMEDIATE"))
    else:
        raise RuntimeError(f"Unsupported database for manager mutation: {dialect}")
def _check_last_admin(db: Session, row: Operator, *, action: str) -> None:
    has_admin = (db.query(Operator.id)
                 .filter(Operator.enabled.is_(True),
                         or_(Operator.is_admin.is_(True),
                             Operator.role == ROLE_ADMIN))
                 .first() is not None)
    roles = (ROLE_ADMIN,) if has_admin else (ROLE_ADMIN, ROLE_TEACHER)
    remaining = (db.query(Operator)
                 .filter(or_(Operator.is_admin.is_(True),
                             Operator.role.in_(roles)),
                         Operator.enabled.is_(True),
                         Operator.id != row.id).count())
    if remaining == 0:
        raise errors.AppError(
            "FORBIDDEN", f"这是最后一个启用中的老师账号，{action}后将无人能管理操作员",
            status=409, details={"reason": "last_admin"})
def disable(db: Session, operator_id: Any, *, is_admin_operator: bool) -> dict[str, Any]:
    _require_admin(is_admin_operator, "停用操作员")
    acquire_manager_mutation_lock(db)
    row = get(db, operator_id)
    if row.enabled and role_of(row) in {ROLE_ADMIN, ROLE_TEACHER}:
        _check_last_admin(db, row, action="停用")
    row.enabled = False
    db.flush()
    return serialize(row)
def enable(db: Session, operator_id: Any, *, is_admin_operator: bool) -> dict[str, Any]:
    _require_admin(is_admin_operator, "启用操作员")
    acquire_manager_mutation_lock(db)
    row = get(db, operator_id)
    row.enabled = True
    db.flush()
    return serialize(row)
def set_role(db: Session, operator_id: Any, role: str, *,
             is_admin_operator: bool) -> dict[str, Any]:
    _require_admin(is_admin_operator, "改角色")
    acquire_manager_mutation_lock(db)
    if role not in VALID_ROLES:
        raise errors.validation(f"角色无效：{role}，可选 admin/teacher/member",
                                field="role", value=role)
    row = get(db, operator_id)
    if role == ROLE_MEMBER and role_of(row) in {ROLE_ADMIN, ROLE_TEACHER} and row.enabled:
        _check_last_admin(db, row, action="降级")
    row.role = role
    row.is_admin = (role == ROLE_ADMIN)
    db.flush()
    return serialize(row)
def rotate(db: Session, operator_id: Any) -> tuple[dict[str, Any], str]:
    row = get(db, operator_id)
    token = secrets.token_urlsafe(32)
    row.token = hash_token(token)
    db.flush()
    return serialize(row), token
def touch(db: Session, operator: Operator | None) -> None:
    if operator is None or operator.id is None:
        return
    now = now_ts()
    last = operator.last_seen_at or 0.0
    if now - last < TOUCH_INTERVAL_SECONDS:
        return
    try:
        from db.session import session_scope
        with session_scope() as own:
            row = own.query(Operator).filter(Operator.id == operator.id).one_or_none()
            if row is not None:
                row.last_seen_at = now
    except Exception:  # noqa: BLE001 - 统计字段，失败不影响业务
        logger.debug("last_seen_at 更新失败 operator_id=%s", operator.id, exc_info=True)
