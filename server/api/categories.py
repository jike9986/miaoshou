from __future__ import annotations  # noqa: I001
from typing import Any
from fastapi import APIRouter, Query
from api import reference
from api.deps import CredentialsHeader, DbSession, OperatorDep, require_permission, require_writable
from api.helpers import parse_bool
from core import errors
from schemas.requests import CategorySyncRequest
from services import account_service, audit_service, category_service, operator_service, product_service  # noqa: E501
from services.account_service import account_client, map_upstream_error
from services.miaoshou import MiaoshouError
router = APIRouter(prefix="/categories", tags=["类目"])
@router.get("", summary="类目树（默认展开 2 层）")
def list_categories(
    db: DbSession,
    site: str | None = None,
    accountId: str | None = None,
    rootCid: str | None = None,
    depth: int = Query(default=2, ge=1, le=6),
    leafOnly: str | None = None,
    refresh: str | None = None,
    operator: OperatorDep = None,
) -> dict[str, Any]:
    account = account_service.get_account(db, accountId) if accountId else None
    site_code = (site or (account.site if account else "") or "MY").upper()
    leaf_flag = parse_bool(leafOnly, "leafOnly", False)
    refresh_flag = parse_bool(refresh, "refresh", False)
    if refresh_flag:
        operator_service.require_role(operator, "process")
    rows, scope = category_service.scope_rows(db, site_code, account.id if account else None)
    stale = False
    if not rows or refresh_flag:
        target = account or account_service.current_account(db)
        if target is None:
            if not rows:
                raise errors.not_connected("尚未连接妙手，且本地没有该类目缓存")
        else:
            operator_service.require_role(operator, "process")
            client = account_client(target)
            try:
                category_service.sync(db, client, site=site_code, account_id=target.id)
                db.commit()
            except MiaoshouError as exc:
                if not rows:
                    raise map_upstream_error(exc) from None
                stale = True
            finally:
                client.close()
            rows, scope = category_service.scope_rows(db, site_code, target.id)
    if not rows:
        raise errors.not_found(f"站点 {site_code} 还没有类目缓存，请先同步", site=site_code)
    synced_at = max((row.synced_at or 0) for row in rows) if rows else None
    leaf_total = sum(1 for row in rows if row.is_leaf)
    return {
        "site": site_code,
        "rootCid": rootCid or None,
        "syncedAt": synced_at,
        "stale": stale,
        "tree": category_service.build_tree(rows, root_cid=rootCid, depth=depth,
                                            leaf_only=leaf_flag),
        "stats": {"total": len(rows), "leaf": leaf_total, "cached": True,
                  "scope": str(scope), "accountId": str(account.id) if account else None},
    }
@router.post("/sync", summary="从妙手拉类目树入库",
             dependencies=[require_permission("process")])
def sync_categories(payload: CategorySyncRequest, db: DbSession,
    operator: OperatorDep,
    credentials: CredentialsHeader = None,
) -> dict[str, Any]:
    require_writable(db)
    account = account_service.resolve_account(db, payload.accountId, credentials)
    site_code = (payload.site or account.site or "MY").upper()
    client = account_client(account)
    try:
        with audit_service.guard(db, operator=operator, action="system.update",
                                 target_kind="category",
                                 target_id=str(site_code)[:16],
                                 account_id=account.id if account else None):
            result = category_service.sync(db, client, site=site_code,
                                          account_id=account.id)
    except MiaoshouError as exc:
        raise map_upstream_error(exc) from None
    finally:
        client.close()
    db.commit()
    audit_service.record(db, operator=operator, action="system.update",
                         target_kind="category", target_id=str(site_code)[:16],
                         account_id=account.id if account else None,
                         detail={"verb": "category.sync",
                                 "site": site_code,
                                 "synced": result.get("synced") or 0,
                                 "total": result.get("total") or 0})
    db.commit()
    return result
@router.get("/{cid}/path", summary="类目面包屑")
def category_path(cid: str, db: DbSession,
    credentials: CredentialsHeader = None, site: str | None = None,
                  accountId: str | None = None) -> dict[str, Any]:
    account = account_service.get_account(db, accountId) if accountId else None
    site_code = (site or (account.site if account else "") or "MY").upper()
    row = category_service.find_by_cid(db, cid, site=site_code,
                                      account_id=account.id if account else None)
    if row is None:
        raise errors.not_found(f"类目 {cid} 不存在", cid=cid)
    return {
        "cid": row.cid,
        "parentCid": row.parent_cid,
        "name": row.name,
        "nameZh": row.name_cn,
        "path": row.path,
        "depth": row.depth,
        "isLeaf": bool(row.is_leaf),
        "syncedAt": row.synced_at,
    }
@router.get("/match", summary="三档兜底解析类目 cid（只读）")
def match_category(
    db: DbSession,
    detailId: str | None = Query(default=None, description="采集箱明细 id（必填）"),
    shopId: str | None = Query(default=None, description="目标店铺 id（必填）"),
    site: str | None = None,
    accountId: str | None = None,
    credentials: CredentialsHeader = None,
) -> dict[str, Any]:
    account = reference.resolve_account_for(db, accountId, credentials)
    wanted_detail = reference.parse_shop_id(detailId)
    wanted_shop = reference.parse_shop_id(shopId)
    site_code = (site or (getattr(account, "site", "") or "") or "MY").upper()
    client = account_client(account)
    try:
        snapshot = client.shop_detail(wanted_detail, wanted_shop)
    except MiaoshouError as exc:
        raise map_upstream_error(exc) from None
    finally:
        client.close()
    info = product_service.detail_block(snapshot)["info"]
    client = account_client(account)
    try:
        result = category_service.resolve_category(
            db, client=client, detail_id=wanted_detail, shop_id=wanted_shop,
            info=info, account_id=account.id, site=site_code)
    except MiaoshouError as exc:
        raise map_upstream_error(exc) from None
    finally:
        client.close()
    return {
        "accountId": str(account.id),
        "detailId": str(wanted_detail),
        "shopId": str(wanted_shop),
        "site": site_code,
        "cid": result.get("cid") or "",
        "source": result.get("source") or "",
        "message": result.get("message") or "",
        "name": result.get("name") or "",
        "nameChinese": result.get("nameChinese") or "",
        "reason": result.get("reason") or "",
    }
@router.get("/{cid}/requirements", summary="类目必填项摘要（只读）")
def category_requirements(cid: str, db: DbSession,
    credentials: CredentialsHeader = None, site: str | None = None,
                          shopId: str | None = None,
                          shopIds: str | None = None,
                          accountId: str | None = None,
                          refresh: str | None = None) -> dict[str, Any]:
    account = reference.resolve_account_for(db, accountId, credentials)
    wanted_cid = reference.parse_cid(cid)
    wanted_shops = reference.parse_shop_ids(shopIds or shopId)
    site_code = (site or (getattr(account, "site", "") or "") or "MY").upper()
    refresh_flag = parse_bool(refresh, "refresh", False)
    client = account_client(account)
    try:
        payload, cached_flag, degraded, stale = reference.cached(
            account, f"requirements|site={site_code}|cid={wanted_cid}"
                     f"|shops={','.join(str(s) for s in wanted_shops)}",
            lambda: client.category_metadata(site_code, wanted_cid, wanted_shops),
            refresh=refresh_flag)
    except reference.UpstreamUnsupported as exc:
        return reference.unsupported_envelope(
            account, exc.reason, cid=str(wanted_cid), site=site_code,
            shopIds=wanted_shops, packageDimensionRequired=False,
            requiredAttributes=[])
    except MiaoshouError as exc:
        raise map_upstream_error(exc) from None
    finally:
        client.close()
    requirements = category_service.extract_requirements(payload)
    return {
        **reference.envelope(account, cached_flag=cached_flag, degraded=degraded,
                             stale_seconds=stale),
        "cid": str(wanted_cid),
        "site": site_code,
        "shopIds": wanted_shops,
        **requirements,
        "raw": payload,
    }
@router.get("/{cid}/metadata", summary="类目发布要求（只读）")
def category_metadata(cid: str, db: DbSession,
    credentials: CredentialsHeader = None, site: str | None = None,
                      shopIds: str | None = None,
                      accountId: str | None = None,
                      refresh: str | None = None) -> dict[str, Any]:
    account = reference.resolve_account_for(db, accountId, credentials)
    wanted_cid = reference.parse_cid(cid)
    wanted_shops = reference.parse_shop_ids(shopIds)
    refresh_flag = parse_bool(refresh, "refresh", False)
    site_code = (site or (getattr(account, "site", "") or "") or "MY").upper()
    client = account_client(account)
    try:
        payload, cached_flag, degraded, stale = reference.cached(
            account, f"metadata|site={site_code}|cid={wanted_cid}"
                     f"|shops={','.join(str(s) for s in wanted_shops)}",
            lambda: client.category_metadata(site_code, wanted_cid, wanted_shops),
            refresh=refresh_flag)
    except reference.UpstreamUnsupported as exc:
        return reference.unsupported_envelope(account, exc.reason,
                                              cid=str(wanted_cid), site=site_code,
                                              shopIds=wanted_shops, metadata=None)
    except MiaoshouError as exc:
        raise map_upstream_error(exc) from None
    finally:
        client.close()
    return {
        **reference.envelope(account, cached_flag=cached_flag, degraded=degraded,
                             stale_seconds=stale),
        "cid": str(wanted_cid),
        "site": site_code,
        "shopIds": wanted_shops,
        **reference.metadata_summary(payload),
    }
