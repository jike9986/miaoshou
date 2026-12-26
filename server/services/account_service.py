from __future__ import annotations
import hmac
import json
import logging
from typing import Any
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from core import errors
from core.constants import SITE_LANGUAGES, SITE_NAMES
from core.utils import clean_text, now_ts, redact
from models.account import Account
logger = logging.getLogger(__name__)
from models.account_binding import AccountBinding
from models.operator import Operator
from models.shop import Shop
from services import crypto, operator_service, setting_service
from services.miaoshou import MiaoshouClient, MiaoshouError
def request_operator(db: Session) -> tuple[int, str] | None:
    value = db.info.get("account_request_operator")
    if (isinstance(value, tuple) and len(value) == 2
            and isinstance(value[0], int) and isinstance(value[1], str)):
        return value
    return None
def _requesting_member(db: Session) -> Operator | None:
    context = request_operator(db)
    if context is None or context[1] != operator_service.ROLE_MEMBER:
        return None
    operator = db.query(Operator).filter(Operator.id == context[0]).one_or_none()
    if operator is None:
        return None
    return operator
def _assert_account_access(db: Session, account: Account) -> None:
    context = request_operator(db)
    if context is None or context[1] != "member":
        return
    if not has_account_access(db, account.id, context[0]):
        raise errors.AppError(errors.FORBIDDEN, "无权访问其他学员的妙手账号", status=403)
def has_account_access(db: Session, account_id: Any, operator_id: int | None) -> bool:
    if operator_id is None:
        return False
    operator = db.query(Operator).filter(Operator.id == operator_id).one_or_none()
    if operator is None:
        return False
    if operator_service.role_of(operator) in {
            operator_service.ROLE_ADMIN, operator_service.ROLE_TEACHER}:
        return True
    binding = db.query(AccountBinding.id).filter(
        AccountBinding.account_id == account_id,
        AccountBinding.operator_id == operator_id,
    ).first()
    if binding is not None:
        return True
    has_operator_binding = db.query(AccountBinding.id).filter(
        AccountBinding.operator_id == operator_id,
    ).first() is not None
    if has_operator_binding:
        return False
    has_bindings = db.query(AccountBinding.id).filter(
        AccountBinding.account_id == account_id).first() is not None
    return (not has_bindings and db.query(Account.id).filter(
        Account.id == account_id,
        Account.owner_operator_id == operator_id,
        Account.legacy_owner_fallback_disabled.is_(False),
    ).first() is not None)
def visible_account_ids_for_member(db: Session, operator_id: int) -> list[int]:
    bound_ids = [r.account_id for r in
                 db.query(AccountBinding.account_id).filter(
                     AccountBinding.operator_id == operator_id).all()]
    if bound_ids:
        return bound_ids
    bound_accounts_sq = db.query(AccountBinding.account_id).subquery()
    rows = db.query(Account.id).filter(
        Account.owner_operator_id == operator_id,
        Account.legacy_owner_fallback_disabled.is_(False),
        Account.id.not_in(db.query(bound_accounts_sq)),
    ).all()
    return [r.id for r in rows]
def list_accounts(db: Session) -> list[Account]:
    return db.query(Account).order_by(Account.id.asc()).all()
def get_account(db: Session, account_id: Any) -> Account | None:
    if account_id in (None, ""):
        return None
    try:
        ident = int(str(account_id))
    except (TypeError, ValueError):
        return None
    row = db.query(Account).filter(Account.id == ident).one_or_none()
    if row is not None:
        _assert_account_access(db, row)
    return row
def require_account(db: Session, account_id: Any = None) -> Account:
    if account_id not in (None, ""):
        account = get_account(db, account_id)
        if account is None:
            raise errors.not_found(f"账号 {account_id} 不存在", accountId=str(account_id))
        return account
    context = request_operator(db)
    if context is not None and context[1] == "member":
        visible_ids = [row.id for row in db.query(Account.id).filter(
            Account.status == "active").all()
            if has_account_access(db, row.id, context[0])]
        account = (db.query(Account).filter(Account.id.in_(visible_ids or [-1]))
            .order_by(Account.last_used.desc().nullslast(), Account.id.desc()).first())
        if account is None:
            raise errors.not_connected()
        return account
    current = current_account(db)
    if current is None:
        raise errors.not_connected()
    return current
def current_account(db: Session) -> Account | None:
    context = request_operator(db)
    if context is not None:
        selected_id = setting_service.get(db, f"account.selected.{context[0]}")
        if isinstance(selected_id, str) and selected_id.isdecimal():
            selected = db.get(Account, int(selected_id))
            if (selected is not None and selected.status == "active"
                    and has_account_access(db, selected.id, context[0])):
                return selected
    if context is not None and context[1] == "member":
        visible_ids = [row.id for row in db.query(Account.id).filter(
            Account.status == "active").all()
            if has_account_access(db, row.id, context[0])]
        return (db.query(Account).filter(Account.id.in_(visible_ids or [-1]))
            .order_by(Account.last_used.desc().nullslast(), Account.id.desc()).first())
    default = (db.query(Account).filter(Account.is_default.is_(True))
               .order_by(Account.id.desc()).first())
    if default is not None:
        return default
    return (db.query(Account).filter(Account.status == "active")
            .order_by(Account.last_used.desc().nullslast(), Account.id.desc()).first())
def account_client(account: Account) -> MiaoshouClient:
    if getattr(account, "id", None) == 0:
        return MiaoshouClient(account.app_key or "", account.app_secret_enc or "")
    try:
        secret = crypto.decrypt(account.app_secret_enc or "")
    except crypto.CredentialError as exc:
        raise errors.AppError(
            errors.ACCOUNT_SECRET_UNREADABLE,
            f"账号「{account.name}」的凭据无法解密：{exc}",
            status=409,
        ) from None
    if not secret:
        raise errors.AppError(
            errors.ACCOUNT_SECRET_UNREADABLE,
            f"账号「{account.name}」的凭据无法解密，请重新连接该账号",
            status=409,
        )
    return MiaoshouClient(account.app_key or "", secret)
def client_for(db: Session, account_id: Any = None) -> tuple[Account, MiaoshouClient]:
    account = require_account(db, account_id)
    return account, account_client(account)
def shop_rows(response: dict[str, Any]) -> list[dict[str, Any]]:
    data = response.get("data") or {}
    rows = data.get("shopList") or data.get("list") or data.get("records") or []
    shops: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        shop_id = str(row.get("shopId") or row.get("id") or "").strip()
        if not shop_id:
            continue
        site = str(row.get("site") or row.get("siteCode") or "").strip().upper()
        shops.append({
            "shopId": shop_id,
            "name": str(row.get("platformShopName") or row.get("shopName")
                        or row.get("shopNick") or row.get("name") or shop_id),
            "site": site,
            "siteName": str(row.get("siteName") or SITE_NAMES.get(site, site)),
            "languages": list(SITE_LANGUAGES.get(site, [])),
            "status": str(row.get("status") or ""),
        })
    return shops
def stash_shops(account: Account, shops: list[dict[str, Any]]) -> None:
    stamp = now_ts()
    account.shops = json.dumps(shops, ensure_ascii=False)
    account.shops_synced_at = stamp
    account.last_verified_at = stamp
def _with_site_fallback(shops: list[dict[str, Any]],
                        fallback_site: str) -> list[dict[str, Any]]:
    fallback = str(fallback_site or "").strip().upper()
    rows: list[dict[str, Any]] = []
    for shop in shops:
        row = dict(shop)
        site = str(row.get("site") or "").strip().upper() or fallback
        row["site"] = site
        if not row.get("siteName"):
            row["siteName"] = SITE_NAMES.get(site, site)
        if not row.get("languages"):
            row["languages"] = list(SITE_LANGUAGES.get(site, []))
        row["siteKnown"] = bool(site)
        rows.append(row)
    return rows
SHOPS_CACHE_TTL_SECONDS = 300
def cached_shops(account: Account) -> list[dict[str, Any]]:
    try:
        data = json.loads(account.shops or "[]")
    except (ValueError, TypeError):
        return []
    rows: list[dict[str, Any]] = []
    for row in data if isinstance(data, list) else []:
        if not isinstance(row, dict):
            continue
        shop = dict(row)
        shop["syncedAt"] = account.shops_synced_at
        rows.append(shop)
    return _with_site_fallback(rows, str(getattr(account, "site", "") or ""))
def fetch_shops(db: Session, account: Account, *, refresh: bool = False
                ) -> tuple[list[dict[str, Any]], bool]:
    if not refresh:
        cached = cached_shops(account)
        if cached:
            age = now_ts() - float(getattr(account, "shops_synced_at", 0) or 0)
            if age < SHOPS_CACHE_TTL_SECONDS:
                return cached, False
    try:
        client = account_client(account)
    except Exception as exc:  # noqa: BLE001 - 降级优先，别把列表清空
        cached = cached_shops(account)
        if cached:
            logger.warning("店铺回源建客户端失败，降级到缓存：%s",
                           type(exc).__name__)
            return cached, True
        raise
    try:
        response = client.shop_list(page_no=1, page_size=100)
    except MiaoshouError as exc:
        cached = cached_shops(account)
        if cached:
            return cached, True
        raise map_upstream_error(exc) from None
    finally:
        client.close()
    shops = shop_rows(response)
    shops = _with_site_fallback(shops, str(getattr(account, "site", "") or ""))
    stamp = now_ts()
    for shop in shops:
        shop["syncedAt"] = stamp
    stash_shops(account, shops)
    sync_shop_table(db, account, shops)
    db.flush()
    return shops, False
def sync_shop_table(db: Session, account: Account, shops: list[dict[str, Any]]) -> None:
    if account.id is None:
        return
    existing = {row.shop_id: row for row in
                db.query(Shop).filter(Shop.account_id == account.id).all()}
    seen: set[str] = set()
    for shop in shops:
        shop_id = str(shop.get("shopId") or "")
        if not shop_id:
            continue
        seen.add(shop_id)
        row = existing.get(shop_id)
        if row is None:
            row = Shop(account_id=account.id, shop_id=shop_id)
            db.add(row)
        row.name = str(shop.get("name") or "")
        row.site = str(shop.get("site") or "")
        row.site_name = str(shop.get("siteName") or "")
        row.status = str(shop.get("status") or "")
        row.synced_at = now_ts()
    for shop_id, row in existing.items():
        if shop_id not in seen:
            db.delete(row)
def shop_in_account(db: Session, account: Account, shop_id: Any) -> dict[str, Any] | None:
    wanted = str(shop_id or "").strip()
    if not wanted:
        return None
    for shop in cached_shops(account):
        if str(shop.get("shopId")) == wanted:
            return shop
    try:
        shops, _ = fetch_shops(db, account, refresh=True)
    except errors.AppError:
        return None
    for shop in shops:
        if str(shop.get("shopId")) == wanted:
            return shop
    return None
def require_shop(db: Session, account: Account, shop_id: Any) -> dict[str, Any]:
    shop = shop_in_account(db, account, shop_id)
    if shop is None:
        known = [str(row.get("name") or row.get("shopId") or "")
                 for row in cached_shops(account)]
        known_text = "、".join(name for name in known if name) or "（这个账号下没有店铺）"
        raise errors.AppError(
            errors.SHOP_NOT_IN_ACCOUNT,
            f"店铺 {shop_id} 不在账号「{account.name}」下，现有：{known_text}",
            status=422,
            details={"shopId": str(shop_id or ""), "accountId": str(account.id),
                     "availableShops": known},
        )
    return shop
def select_account(db: Session, account_id: Any) -> dict[str, Any]:
    account = get_account(db, account_id)
    if account is None:
        raise errors.not_found("账号不存在", accountId=str(account_id or ""))
    if account.status != "active":
        raise errors.validation("此妙手账号不可用，请先重新连接", field="accountId")
    context = request_operator(db)
    if context is None:
        raise errors.AppError(errors.FORBIDDEN, "请先登录软件账号", status=403)
    if not has_account_access(db, account.id, context[0]):
        raise errors.AppError(errors.FORBIDDEN, "无权访问该妙手账号", status=403)
    setting_service.put(db, f"account.selected.{context[0]}", str(account.id))
    shops = cached_shops(account)
    return {
        "connected": True,
        "accountId": str(account.id),
        "connectionName": account.name,
        "appIdHint": account.app_id_hint,
        "secretHint": account.secret_hint,
        "site": account.site,
        "shopsCount": len(shops),
        "autoScan": False,
        "lastVerifiedAt": account.last_verified_at,
        "shops": shops,
    }
def hint_name(app_id: str) -> str:
    tail = str(app_id or "")[-4:]
    return f"妙手{tail}" if tail else "未命名连接"
def name_taken(db: Session, name: str, *, exclude_id: int | None = None) -> bool:
    wanted = clean_text(name).casefold()
    if not wanted:
        return False
    for row in db.query(Account).all():
        if exclude_id is not None and row.id == exclude_id:
            continue
        if clean_text(row.name).casefold() == wanted:
            return True
    return False
def connect(db: Session, *, app_id: str | None, app_secret: str | None,
            account_id: Any = None, name: str | None = None, save: bool = True,
            auto_scan: bool = True, owner_operator_id: int | None = None,
            bound_by_operator_id: int | None = None) -> dict[str, Any]:
    existing: Account | None = None
    if account_id not in (None, ""):
        requester = _requesting_member(db)
        if requester is None:
            existing = get_account(db, account_id)
        else:
            try:
                ident = int(str(account_id))
            except (TypeError, ValueError):
                ident = -1
            existing = db.query(Account).filter(Account.id == ident).one_or_none()
            if existing is None:
                raise errors.not_found(
                    f"账号 {account_id} 不存在", accountId=str(account_id))
            if has_account_access(db, existing.id, requester.id):
                try:
                    app_secret = crypto.decrypt(existing.app_secret_enc or "")
                except crypto.CredentialError as exc:
                    raise errors.AppError(
                        errors.ACCOUNT_SECRET_UNREADABLE,
                        f"账号「{existing.name}」的凭据无法解密：{exc}",
                        status=409,
                    ) from None
                if not app_secret:
                    raise errors.AppError(
                        errors.ACCOUNT_SECRET_UNREADABLE,
                        f"账号「{existing.name}」的凭据无法解密，请重新填写 AppSecret",
                        status=409,
                    )
                app_id = existing.app_key
            else:
                candidate_app_id = clean_text(app_id)
                candidate_secret = (app_secret or "").strip() \
                    if isinstance(app_secret, str) else ""
                try:
                    stored_secret = crypto.decrypt(existing.app_secret_enc or "")
                except crypto.CredentialError:
                    stored_secret = ""
                app_id_matches = hmac.compare_digest(
                    candidate_app_id.encode("utf-8"),
                    (existing.app_key or "").encode("utf-8"),
                )
                secret_matches = hmac.compare_digest(
                    candidate_secret.encode("utf-8"), stored_secret.encode("utf-8"))
                if not (candidate_app_id and candidate_secret
                        and app_id_matches & secret_matches):
                    raise errors.AppError(
                        errors.FORBIDDEN,
                        "无权绑定该妙手账号，或提交的凭据不匹配",
                        status=403,
                    )
                app_id = candidate_app_id
                app_secret = candidate_secret
        if existing is None:
            raise errors.not_found(f"账号 {account_id} 不存在", accountId=str(account_id))
    else:
        app_id = clean_text(app_id)
        app_secret = (app_secret or "").strip() if isinstance(app_secret, str) else ""
        if not app_id:
            raise errors.validation("APP ID 不能为空", field="appId")
        if len(app_id) > 256:
            raise errors.validation("APP ID 长度不能超过 256", field="appId")
        if not app_secret:
            raise errors.validation("App Secret 不能为空", field="appSecret")
        if len(app_secret) > 512:
            raise errors.validation("App Secret 长度不能超过 512", field="appSecret")
        existing = (db.query(Account)
                    .filter(Account.app_key == app_id)
                    .order_by(Account.id.asc()).first())
        requester = _requesting_member(db)
        if requester is not None and existing is not None:
            is_owner = existing.owner_operator_id == requester.id
            if not is_owner:
                try:
                    stored_secret = crypto.decrypt(existing.app_secret_enc or "")
                except crypto.CredentialError:
                    stored_secret = ""
                if not stored_secret or not hmac.compare_digest(
                        app_secret or "", stored_secret):
                    raise errors.AppError(
                        errors.FORBIDDEN,
                        "共享妙手账号只能由原绑定学员或老师更新凭据",
                        status=403,
                    )
    label = clean_text(name, 60)
    if label and name_taken(db, label, exclude_id=existing.id if existing else None):
        raise errors.unprocessable(f"连接名「{label}」已被使用", field="name")
    if not label:
        label = existing.name if existing else hint_name(app_id or "")
    client = MiaoshouClient(app_id or "", app_secret or "")
    try:
        response = client.shop_list(page_no=1, page_size=100)
    except MiaoshouError as exc:
        raise map_upstream_error(exc, secrets=(app_id or "", app_secret or "")) from None
    finally:
        client.close()
    shops = shop_rows(response)
    site = ""
    for shop in shops:
        if shop.get("site"):
            site = str(shop["site"])
            break
    stamp = now_ts()
    for shop in shops:
        shop["syncedAt"] = stamp
    account = existing
    if account is None:
        account = Account(app_key=app_id or "", created_at=stamp)
        db.add(account)
    account.name = label
    account.app_key = app_id or ""
    account.app_secret_enc = crypto.encrypt(app_secret or "")
    key_hint, secret_hint = crypto.hints(app_id or "", app_secret or "")
    account.app_id_hint = key_hint
    account.secret_hint = secret_hint
    account.site = site or account.site or "MY"
    account.status = "active"
    if owner_operator_id is not None:
        if account.owner_operator_id is None:
            account.owner_operator_id = owner_operator_id
        account.bound_by_operator_id = bound_by_operator_id
        account.bound_at = stamp
    account.last_verified_at = stamp
    account.last_used = stamp
    account.shops = json.dumps(shops, ensure_ascii=False)
    account.shops_synced_at = stamp
    if existing is None:
        account.is_default = db.query(Account).count() == 0
    if account.status == "active":
        (db.query(Account)
         .filter(Account.id != account.id, Account.is_default.is_(True))
         .update({Account.is_default: False}, synchronize_session="fetch"))
        account.is_default = True
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        duplicate = (db.query(Account.id)
                     .filter(Account.app_key == (app_id or ""))
                     .first())
        if duplicate is not None:
            raise errors.AppError(
                "CONFLICT", "这个妙手账号已被绑定或连接，请刷新后重试", status=409
            ) from None
        raise
    sync_shop_table(db, account, shops)
    if owner_operator_id is not None:
        binding = (db.query(AccountBinding)
                   .filter(AccountBinding.operator_id == owner_operator_id,
                           AccountBinding.account_id == account.id)
                   .one_or_none())
        if binding is None:
            binding = AccountBinding(
                account_id=account.id,
                operator_id=owner_operator_id,
                bound_by_operator_id=bound_by_operator_id,
                bound_at=stamp,
            )
            try:
                with db.begin_nested():
                    db.add(binding)
                    db.flush()
            except IntegrityError:
                exists = db.query(AccountBinding.id).filter(
                    AccountBinding.account_id == account.id,
                    AccountBinding.operator_id == owner_operator_id,
                ).first()
                if exists is None:
                    raise
    scan: dict[str, Any] = {}
    if auto_scan:
        client = MiaoshouClient(app_id or "", app_secret or "")
        try:
            listing = client.collect_box_list(status="notPublished", page_no=1, page_size=20)
            data = listing.get("data") or {}
            rows = data.get("detailList")
            if not isinstance(rows, list):
                raise errors.upstream("采集箱返回结构异常", reason="detailList_missing")
            scan = {"available": len(rows), "total": int(data.get("total") or len(rows))}
        except MiaoshouError as exc:
            raise map_upstream_error(exc, secrets=(app_id or "", app_secret or "")) from None
        finally:
            client.close()
    db.flush()
    result = {
        "connected": True,
        "accountId": str(account.id),
        "connectionName": account.name,
        "appIdHint": account.app_id_hint,
        "secretHint": account.secret_hint,
        "site": account.site,
        "shopsCount": len(shops),
        "autoScan": bool(auto_scan),
        "lastVerifiedAt": account.last_verified_at,
        "shops": shops,
        "scan": scan,
    }
    if _requesting_member(db) is None:
        result.update({
            "ownerOperatorId": (str(account.owner_operator_id)
                                if account.owner_operator_id else None),
            "boundByOperatorId": (str(account.bound_by_operator_id)
                                  if account.bound_by_operator_id else None),
            "boundAt": account.bound_at,
        })
    return result
def disconnect(db: Session, account_id: Any = None) -> dict[str, Any]:
    account = current_account(db) if account_id in (None, "") else get_account(db, account_id)
    if account is None:
        return {"connected": False, "accountId": None, "accounts": account_summaries(db)}
    account.is_default = False
    db.flush()
    nxt = (db.query(Account).filter(Account.id != account.id)
           .order_by(Account.id.desc()).first())
    if nxt is not None:
        nxt.is_default = True
        db.flush()
    return {"connected": nxt is not None,
            "accountId": str(nxt.id) if nxt else None,
            "accounts": account_summaries(db)}
def delete_account(db: Session, account_id: Any) -> dict[str, Any]:
    account = get_account(db, account_id)
    if account is None:
        raise errors.not_found(f"账号 {account_id} 不存在", accountId=str(account_id))
    was_default = bool(account.is_default)
    db.delete(account)
    db.flush()
    if was_default:
        nxt = db.query(Account).order_by(Account.id.asc()).first()
        if nxt is not None:
            nxt.is_default = True
            db.flush()
    return {"deleted": True, "id": str(account_id), "accounts": account_summaries(db)}
def unbind_account(db: Session, account_id: Any, operator_id: Any) -> dict[str, Any]:
    account = get_account(db, account_id)
    if account is None:
        raise errors.not_found(f"账号 {account_id} 不存在", accountId=str(account_id))
    try:
        op_id = int(str(operator_id))
    except (TypeError, ValueError):
        raise errors.validation("操作员 id 不合法", field="operatorId") from None
    binding = (db.query(AccountBinding)
               .filter(AccountBinding.account_id == account.id,
                       AccountBinding.operator_id == op_id)
               .one_or_none())
    if binding is None:
        raise errors.not_found("没有找到你与该账号的绑定", accountId=str(account_id))
    db.delete(binding)
    db.flush()
    return {"unbound": True, "id": str(account.id),
            "accounts": account_summaries(db)}
def touch(db: Session, account: Account) -> None:
    account.last_used = now_ts()
    db.flush()
def account_summaries(db: Session) -> list[dict[str, Any]]:
    context = request_operator(db)
    member = _requesting_member(db)
    query = db.query(Account)
    if context is not None and context[1] == "member":
        visible_ids = [row.id for row in db.query(Account.id).all()
                       if has_account_access(db, row.id, context[0])]
        query = query.filter(Account.id.in_(visible_ids or [-1]))
    rows = query.order_by(Account.id.asc()).all()
    selected_account = current_account(db) if context is not None else None
    summaries = []
    for row in rows:
        summary = {
            "id": str(row.id),
            "name": row.name,
            "appIdHint": row.app_id_hint or "",
            "secretHint": row.secret_hint or "",
            "site": row.site or "",
            "isDefault": (row.id == selected_account.id if context is not None
                          and selected_account is not None else bool(row.is_default)),
            "status": row.status or "active",
            "lastVerifiedAt": row.last_verified_at,
        }
        if member is None:
            summary.update({
                "ownerOperatorId": (str(row.owner_operator_id)
                                    if row.owner_operator_id else None),
                "boundByOperatorId": (
                    str(row.bound_by_operator_id)
                    if row.bound_by_operator_id else None
                ),
                "boundAt": row.bound_at,
            })
        summaries.append(summary)
    return summaries
def map_upstream_error(exc: MiaoshouError, *, secrets: tuple[str, ...] = ()) -> errors.AppError:
    message = redact(str(exc), secrets)
    if str(exc.code or "").casefold() in {"appnotfound", "app_not_found"}:
        return errors.AppError(
            errors.UPSTREAM_ERROR,
            "妙手未找到此 AppKey 对应的应用。请切换到有效的妙手账号；"
            "旧账号记录或错误环境中的密钥不能用于当前连接。",
            status=502,
            details={"upstream": {"code": exc.code, "msg": "application_not_found"}},
        )
    if exc.kind == "rate_limit":
        return errors.upstream_rate_limit(f"{message}（已重试 {5} 次仍被限流）")
    if exc.kind == "timeout":
        return errors.upstream_timeout("妙手接口超时，请检查网络后重试")
    if exc.kind == "unreachable":
        return errors.AppError(
            errors.UPSTREAM_ERROR,
            f"{message}。这台机器当前连不上妙手开放接口，"
            "请检查网络 / 代理后重试；已缓存的数据仍可查看。",
            status=502,
            details={"upstream": {"code": exc.code or "upstream_unreachable",
                                  "msg": "unreachable"}},
        )
    if exc.status == 401 or exc.code == "invalid_app_key":
        return errors.AppError(
            errors.UPSTREAM_ERROR,
            "妙手拒绝了凭据：AppKey 或 AppSecret 不正确，或该应用已停用",
            status=502,
            details={"upstream": {"code": exc.code or "invalid_app_key", "msg": "unauthorized"}},
        )
    return errors.upstream(message, code=exc.code)
def rename(db: Session, account_id: str, name: str) -> dict[str, Any]:
    row = get_account(db, account_id)
    if row is None:
        raise errors.not_found("账号不存在", accountId=str(account_id))
    cleaned = str(name or "").strip()
    if not cleaned:
        raise errors.validation("连接名称不能为空", field="name")
    if len(cleaned) > 64:
        raise errors.validation("连接名称最多 64 个字符", field="name")
    dup = db.query(Account).filter(Account.name == cleaned, Account.id != row.id).first()
    if dup is not None:
        raise errors.AppError(errors.DUPLICATE_NAME, f"已有同名连接「{cleaned}」",
                              status=409, details={"field": "name"})
    row.name = cleaned
    db.flush()
    return {"id": str(row.id), "name": row.name}
def ephemeral_account(credentials: tuple[str, str] | None) -> Account | None:
    if not credentials:
        return None
    key, secret = credentials
    return Account(id=0, name=f"AppKey …{key[-4:]}", app_key=key,
                   app_secret_enc=secret, shops="[]", site="MY")
def resolve_account(db: Session, account_id: Any = None,
                    credentials: tuple[str, str] | None = None) -> Account:
    context = request_operator(db)
    if context is not None and context[1] == "member" and credentials is not None:
        raise errors.AppError(errors.FORBIDDEN,
                              "学员请求必须使用已绑定的妙手账号", status=403)
    transient = ephemeral_account(credentials)
    if transient is not None:
        return transient
    return require_account(db, account_id)
