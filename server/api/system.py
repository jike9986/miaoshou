from __future__ import annotations
import collections
from typing import Any
from fastapi import APIRouter, Depends, Request
from api import reference
from api.deps import (
    CredentialsHeader,
    DbSession,
    OperatorDep,
    current_operator,
    require_permission,
    require_writable,
)
from api.helpers import parse_bool
from core import errors
from core.config import get_settings
from core.constants import (
    APP_VERSION,
    LANGUAGE_LABELS,
    SUPPORTED_LANGUAGES,
    UPDATE_HOST_WHITELIST,
)
from models.operator import Operator
from schemas.requests import PricePreviewRequest
from services import (
    account_service,
    audit_service,
    batch_service,
    operator_service,
    setting_service,
    system_service,
    warehouse_service,
)
from services import update_check as update_service
from services.account_service import account_client, map_upstream_error
from services.miaoshou import MiaoshouError
router = APIRouter(prefix="/system", tags=["系统"])
health_router = APIRouter(prefix="/system", tags=["系统"])
def _member_account_scope(db: DbSession, operator: Operator | None,
                          account_id: str | None) -> str:
    if not isinstance(operator, Operator):
        return str(account_id or "").strip()
    if operator_service.role_of(operator) != operator_service.ROLE_MEMBER:
        return str(account_id or "").strip()
    if account_id:
        account_service.require_account(db, account_id)
        return str(account_id).strip()
    account = account_service.current_account(db)
    return str(account.id) if account is not None else "0"
@health_router.get("/health", summary="健康检查（无鉴权，供 Electron 探活）")
def health(db: DbSession) -> dict[str, Any]:
    state = system_service.db_state(db)
    return system_service.health(db_ok=state == "ok", db_state=state)
@router.get("/version", summary="本地版本 + 更新清单比对")
def version(db: DbSession, request: Request, refresh: str | None = None) -> dict[str, Any]:
    refresh_flag = parse_bool(refresh, "refresh", True)
    channel = setting_service.update_channel(db)
    manifest = str(channel.get("manifestUrl") or "") if isinstance(channel, dict) else ""
    return system_service.version_payload(refresh=refresh_flag, manifest_url=manifest,
                                         current_version=request.headers.get("X-Client-Version", ""))  # noqa: E501
@router.post("/update-check", summary="检查更新（等价 GET /system/version）")
def update_check(db: DbSession, request: Request,
                 payload: dict[str, Any] | None = None) -> dict[str, Any]:
    refresh_flag = True
    if isinstance(payload, dict) and "refresh" in payload:
        refresh_flag = parse_bool(payload.get("refresh"), "refresh", True)
    channel = setting_service.update_channel(db)
    manifest = str(channel.get("manifestUrl") or "") if isinstance(channel, dict) else ""
    return system_service.version_payload(refresh=refresh_flag, manifest_url=manifest,
                                         current_version=request.headers.get("X-Client-Version", ""))  # noqa: E501
@router.get("/update", summary="查询是否有新版本（只查询，不下载）")
def update_status(db: DbSession, request: Request) -> dict[str, Any]:
    channel = setting_service.update_channel(db)
    manifest = str(channel.get("manifestUrl") or "") if isinstance(channel, dict) else ""
    payload = system_service.version_payload(refresh=True, manifest_url=manifest,
                                            current_version=request.headers.get("X-Client-Version", ""))  # noqa: E501
    last = update_service.last_downloaded()
    return {
        "ok": bool(payload.get("ok")),
        "current": payload.get("current"),
        "latest": payload.get("latest") or "",
        "updateAvailable": bool(payload.get("updateAvailable")),
        "url": payload.get("url"),
        "sha256": payload.get("sha256"),
        "sizeBytes": payload.get("sizeBytes"),
        "notes": payload.get("notes") or "",
        "error": payload.get("error"),
        "downloaded": False,
        "canInstall": update_service.can_install(),
        "readOnly": setting_service.is_read_only(db),
        "pendingFile": last,
        "checkedAt": payload.get("checkedAt"),
    }
@router.post("/update", summary="下载更新包（校验后落盘，可按需安装）",
             dependencies=[require_permission("admin")])
def update(payload: dict[str, Any] | None = None, db: DbSession = None) -> dict[str, Any]:
    require_writable(db)
    body = payload or {}
    settings = get_settings()
    channel = setting_service.update_channel(db)
    manifest = str(channel.get("manifestUrl") or "") if isinstance(channel, dict) else ""
    url = str(body.get("url") or "").strip()
    sha256 = str(body.get("sha256") or "").strip().lower()
    version = str(body.get("version") or "").strip()
    if not url:
        info = system_service.version_payload(refresh=True, manifest_url=manifest)
        url = str(info.get("url") or "").strip()
        sha256 = sha256 or str(info.get("sha256") or "").strip().lower()
        version = version or str(info.get("latest") or "").strip()
        if not url:
            raise errors.validation("没有可用的更新包地址，请先检查更新", field="url")
    whitelist = UPDATE_HOST_WHITELIST if body.get("url") else None
    if settings.shared_mode:
        return {
            "ok": True,
            "accepted": False,
            "reason": "shared-mode",
            "url": url,
            "sha256": sha256,
            "downloaded": False,
            "canInstall": False,
        }
    result = update_service.download_and_install(url, sha256, host_whitelist=whitelist)
    response: dict[str, Any] = {
        "ok": True,
        "accepted": True,
        "version": version,
        "url": url,
        "file": result["path"],
        "path": result["path"],
        "sizeBytes": result["size"],
        "sha256": result["sha256"],
        "sha256Verified": result["sha256Verified"],
        "downloaded": True,
        "fileExists": True,
        "canInstall": result["canInstall"],
        "willRestart": bool(body.get("restart") is not False),
    }
    if parse_bool(body.get("install"), "install", False):
        try:
            response["installed"] = update_service.install(
                result["path"],
                silent=parse_bool(body.get("silent"), "silent", True))
        except errors.AppError as exc:
            exc.details = {**exc.details, "download": response}
            raise
    return response
@router.get("/bootstrap", summary="首屏聚合：一次拿齐启动所需的状态")
def system_bootstrap(db: DbSession, operator: OperatorDep,
                     credentials: CredentialsHeader = None) -> dict[str, Any]:
    settings = get_settings()
    view: dict[str, Any] = {
        "application": "aohuang-shangpin",
        "version": APP_VERSION,
        "readOnly": setting_service.is_read_only(db),
        "publishEnabled": setting_service.publish_enabled(db),
        "sharedMode": bool(settings.shared_mode),
        "dataDir": str(settings.data_dir),
        "imageKeyConfigured": bool(settings.image_api_key()),
        "languages": list(SUPPORTED_LANGUAGES),
        "languageOptions": [
            {"code": code, "label": LANGUAGE_LABELS.get(code, code)}
            for code in SUPPORTED_LANGUAGES
        ],
        "workflowDefaults": setting_service.workflow_defaults(
            db, operator_id=(operator.id if operator_service.role_of(operator)
                             == operator_service.ROLE_MEMBER else None)),
        "imageLimits": setting_service.image_limits(db),
    }
    for key, loader in (
        ("accounts", lambda: account_service.account_summaries(db)),
        ("templates", lambda: _bootstrap_templates(db, operator)),
        ("stats", lambda: warehouse_service.stats(db, operator_id=operator.id)),
        ("batches", lambda: batch_service.list_batches(
            db, limit=5, operator_id=operator.id if operator_service.role_of(operator)
            == operator_service.ROLE_MEMBER else None, operator=operator)),
    ):
        try:
            view[key] = loader()
        except Exception as exc:  # noqa: BLE001 - 首屏聚合不能因为一段失败整页空
            view[key] = None
            view.setdefault("degraded", []).append({"section": key,
                                                    "error": type(exc).__name__})
    return view
def _template_scope(db: DbSession, operator: Operator | None) -> int | None:
    if not isinstance(operator, Operator):
        return None
    return int(operator.id)
def _bootstrap_templates(db: DbSession,
                         operator: Operator | None = None) -> dict[str, Any]:
    stored = setting_service.price_templates(db, operator_id=_template_scope(db, operator))
    items = []
    for name, raw in stored.items():
        item: dict[str, Any] = {"name": name}
        if isinstance(raw, dict):
            site = str(raw.get("site") or "").strip().upper()
            if site:
                item["site"] = site
        items.append(item)
    selected = setting_service.selected_templates(db)
    selected_account_id = None
    if (isinstance(operator, Operator)
            and operator_service.role_of(operator) == operator_service.ROLE_MEMBER):
        visible_account_ids = {
            row["id"] for row in account_service.account_summaries(db)
        }
        selected = {
            account_id: name for account_id, name in selected.items()
            if account_id == "" or account_id in visible_account_ids
        }
        selected_account_id = _member_account_scope(db, operator, None)
    return {"items": items, "total": len(items),
            "selected": selected,
            "selectedName": setting_service.selected_template_name(
                db, selected_account_id,
                operator_id=_template_scope(db, operator))}
def _validate_workflow_defaults(raw: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    if "weightIncrement" in raw:
        try:
            weight = float(raw["weightIncrement"])
        except (TypeError, ValueError):
            raise errors.validation("重量增量须为数字", field="weightIncrement") from None
        if not 0 <= weight <= 5:
            raise errors.validation("重量增量须在 0–5 kg 之间", field="weightIncrement")
        cleaned["weightIncrement"] = weight
    if "weightLimit" in raw:
        try:
            limit = float(raw["weightLimit"])
        except (TypeError, ValueError):
            raise errors.validation("原重上限须为数字", field="weightLimit") from None
        if not 0.1 <= limit <= 10:
            raise errors.validation("原重上限须在 0.1–10 kg 之间", field="weightLimit")
        cleaned["weightLimit"] = limit
    if "packageDimensions" in raw:
        cleaned["packageDimensions"] = warehouse_service.normalize_package_dimensions(
            raw["packageDimensions"])
    if "sizeChartUrl" in raw:
        cleaned["sizeChartUrl"] = warehouse_service.normalize_size_chart_url(
            raw["sizeChartUrl"])
    return cleaned
@router.get("/settings", summary="只读模式、发布开关与当前账号处理参数")
def system_settings(db: DbSession, operator: OperatorDep) -> dict[str, Any]:
    settings = get_settings()
    return {
        "readOnly": setting_service.is_read_only(db),
        "publishEnabled": setting_service.publish_enabled(db),
        "dataDir": str(settings.data_dir),
        "dbPath": str(settings.db_path),
        "imageKeyConfigured": bool(settings.image_api_key()),
        "sharedMode": bool(settings.shared_mode),
        "workflowDefaults": setting_service.workflow_defaults(
            db, operator_id=(operator.id if operator_service.role_of(operator)
                             == operator_service.ROLE_MEMBER else None)),
        "imageLimits": setting_service.image_limits(db),
    }
@router.post("/settings", summary="更新系统设置或当前账号处理参数",
             dependencies=[require_permission("workflow.settings")])
def patch_system_settings(payload: dict[str, Any], db: DbSession,
                          operator: OperatorDep) -> dict[str, Any]:
    unknown_fields = set(payload) - {
        "securityReadOnly", "publishEnabled", "workflowDefaults"}
    if unknown_fields:
        raise errors.validation("包含未知的系统设置项", field="settings",
                                fields=sorted(unknown_fields))
    shared_fields = {"securityReadOnly", "publishEnabled"}.intersection(payload)
    if shared_fields or not payload:
        operator_service.require_role(operator, "settings")
    turning_off_readonly = ("securityReadOnly" in payload
                            and parse_bool(payload.get("securityReadOnly"),
                                           "securityReadOnly") is False)
    if not turning_off_readonly:
        require_writable(db)
    changed: dict[str, Any] = {}
    if "securityReadOnly" in payload:
        value = parse_bool(payload.get("securityReadOnly"), "securityReadOnly")
        setting_service.set_read_only(db, value)
        changed["securityReadOnly"] = bool(value)
    if "publishEnabled" in payload:
        value = parse_bool(payload.get("publishEnabled"), "publishEnabled")
        setting_service.set_publish_enabled(db, value)
        changed["publishEnabled"] = bool(value)
    if "workflowDefaults" in payload:
        raw = payload.get("workflowDefaults")
        if not isinstance(raw, dict):
            raise errors.validation("workflowDefaults 必须是对象", field="workflowDefaults")
        cleaned = _validate_workflow_defaults(raw)
        scoped_operator_id = (operator.id
                              if operator_service.role_of(operator)
                              == operator_service.ROLE_MEMBER else None)
        setting_service.save_workflow_defaults(
            db, cleaned, operator_id=scoped_operator_id)
        changed["workflowDefaults"] = sorted(cleaned)
    db.commit()
    shared_changed = set(changed).intersection({"securityReadOnly", "publishEnabled"})
    if shared_changed:
        audit_service.record(db, operator=operator, action="settings.change",
                             target_kind="setting",
                             target_id=",".join(sorted(shared_changed)),
                             detail={"name": "共享设置", **{
                                 key: changed[key] for key in shared_changed}})
        db.commit()
    if "workflowDefaults" in changed:
        audit_service.record(
            db, operator=operator, action="settings.workflow_defaults.change",
            target_kind="operator" if operator_service.role_of(operator)
            == operator_service.ROLE_MEMBER else "setting",
            target_id=(str(operator.id) if operator_service.role_of(operator)
                       == operator_service.ROLE_MEMBER else "workflow.defaults"),
            detail={"fields": changed["workflowDefaults"],
                    "scope": "operator" if operator_service.role_of(operator)
                    == operator_service.ROLE_MEMBER else "shared"})
        db.commit()
    return system_settings(db, operator)
@router.get("/price-defaults", summary="站点默认定价（只读，回源妙手）")
def price_defaults(db: DbSession, operator: OperatorDep,
                   site: str | None = None,
                   accountId: str | None = None,
                   credentials: CredentialsHeader = None,
                   refresh: str | None = None) -> dict[str, Any]:
    account = reference.resolve_account_for(db, accountId, credentials)
    site_code = (site or (getattr(account, "site", "") or "") or "MY").upper()
    refresh_flag = parse_bool(refresh, "refresh", False)
    client = account_client(account)
    try:
        payload, cached_flag, degraded, stale = reference.cached(
            account, "price-defaults", lambda: client.price_site_defaults(),
            refresh=refresh_flag)
    except reference.UpstreamUnsupported as exc:
        return reference.unsupported_envelope(account, exc.reason, site=site_code,
                                              defaults=None)
    except MiaoshouError as exc:
        raise map_upstream_error(exc) from None
    finally:
        client.close()
    return {
        **reference.envelope(account, cached_flag=cached_flag, degraded=degraded,
                             stale_seconds=stale),
        "site": site_code,
        **reference.price_defaults_view(payload, site_code),
    }
@router.get("/templates", summary="定价模板列表")
def templates(db: DbSession, operator: Operator | None = Depends(current_operator),
              accountId: str | None = None) -> dict[str, Any]:
    from services import price_template
    stored = setting_service.price_templates(db, operator_id=_template_scope(db, operator))
    items = []
    for name, raw in stored.items():
        try:
            normalized = price_template.normalize_template(raw)
        except price_template.PriceTemplateError as exc:
            items.append({"name": name, "invalid": True, "error": str(exc)})
            continue
        items.append({"name": name, "template": normalized})
    account = _member_account_scope(db, operator, accountId)
    selected = setting_service.selected_templates(db)
    if (isinstance(operator, Operator)
            and operator_service.role_of(operator) == operator_service.ROLE_MEMBER):
        owned_ids = {row["id"] for row in account_service.account_summaries(db)}
        selected = {key: value for key, value in selected.items()
                    if key == "" or key in owned_ids}
    site_fields = {site: price_template.site_charge_fields(site)
                   for site in ("MY", "TH", "VN", "PH", "SG", "ID")}
    return {"templates": items, "total": len(items),
            "selected": selected,
            "siteFields": site_fields,
            "available": setting_service.template_available(
                db, None, account_id=account,
                operator_id=_template_scope(db, operator)),
            "selectedName": setting_service.selected_template_name(
                db, account, operator_id=_template_scope(db, operator))}
@router.get("/templates/available", summary="定价模板合并视图（本地 + 上游）")
def templates_available(db: DbSession,
                        operator: Operator | None = Depends(current_operator),
                        site: str | None = None,
                        accountId: str | None = None,
                        refresh: str | None = None,
                        credentials: CredentialsHeader = None) -> dict[str, Any]:
    from services import sync_service
    account = _member_account_scope(db, operator, accountId)
    refresh_flag = parse_bool(refresh, "refresh", False)
    upstream, upstream_error = sync_service.upstream_template_rows(
        db, site=site, account_id=account or None, credentials=credentials,
        refresh=refresh_flag)
    available = setting_service.template_available(
        db, upstream, account_id=account,
        operator_id=_template_scope(db, operator))
    result: dict[str, Any] = {
        "available": available,
        "selectedName": setting_service.selected_template_name(
            db, account, operator_id=_template_scope(db, operator)),
        "total": len(available),
        "site": (site or "").strip().upper(),
        "accountId": account,
        "upstreamCount": len(upstream),
    }
    if upstream_error:
        result["upstreamError"] = upstream_error
    return result
@router.post("/price-preview", summary="未入仓商品的定价试算（手填采购价 + 重量）")
def price_preview(payload: PricePreviewRequest, db: DbSession,
                  operator: Operator | None = Depends(current_operator)) -> dict[str, Any]:
    from decimal import Decimal, InvalidOperation
    from services import price_template
    def _number(value: Any, field: str, label: str) -> Decimal:
        if value in (None, ""):
            raise errors.validation(f"请填写{label}", field=field)
        if isinstance(value, bool):
            raise errors.validation(f"{label}必须是数字", field=field, value=value)
        try:
            number = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            raise errors.validation(f"{label}不是有效数字", field=field,
                                    value=value) from None
        if not number.is_finite():
            raise errors.validation(f"{label}不是有效数字", field=field, value=value)
        return number
    purchase = _number(payload.purchaseCny, "purchaseCny", "产品采购价")
    if purchase <= 0:
        raise errors.validation("产品采购价必须大于 0", field="purchaseCny",
                                value=str(purchase))
    weight = _number(payload.weightKg, "weightKg", "产品包裹重量")
    if weight <= 0:
        raise errors.validation("产品包裹重量必须大于 0", field="weightKg",
                                value=str(weight))
    rate: Any = None
    if payload.rate not in (None, ""):
        rate_d = _number(payload.rate, "rate", "汇率")
        if rate_d <= 0:
            raise errors.validation("汇率必须大于 0", field="rate", value=str(rate_d))
        rate = rate_d
    account = _member_account_scope(db, operator, payload.accountId)
    name = str(payload.templateName or "").strip()
    stored = setting_service.price_templates(db, operator_id=_template_scope(db, operator))
    pt_defaults = price_template.DEFAULT_TEMPLATE
    if isinstance(payload.template, dict) and payload.template:
        inline = dict(payload.template)
        inline.setdefault("name", name or "临时试算")
        try:
            price_template.normalize_template(inline)
        except price_template.PriceTemplateError as exc:
            raise errors.AppError(errors.TEMPLATE_INVALID, f"定价模板不可用：{exc}",
                                  status=422, details={"field": "template"}) from None
        try:
            result = price_template.preview_price(purchase, weight, inline, rate=rate)
        except price_template.PriceTemplateError as exc:
            raise errors.unprocessable(str(exc)) from None
        return {
            "price": result["price"],
            "currency": result["currency"],
            "lines": result["lines"],
            "linesCny": result["linesCny"],
            "rate": result["rate"],
            "rateSource": result["rateSource"],
            "templateName": str(inline.get("name") or ""),
            "missingRateFields": result.get("missingRateFields", []),
            "isEstimate": bool(result.get("isEstimate")),
            "site": (payload.site or inline.get("site") or "").strip().upper(),
            "purchasePriceCny": result.get("purchasePriceCny"),
            "packageWeightKg": result.get("packageWeightKg"),
            "inline": True,
        }
    if not name:
        name = setting_service.selected_template_name(
            db, account, operator_id=_template_scope(db, operator))
    if name and name not in stored:
        raise errors.not_found(f"定价模板「{name}」不存在", template=name)
    if not name:
        raw_template: dict[str, Any] = dict(pt_defaults)
    else:
        raw_template = stored.get(name) if isinstance(stored.get(name), dict) else {}
    try:
        template = price_template.normalize_template(raw_template)
    except price_template.PriceTemplateError as exc:
        raise errors.AppError(errors.TEMPLATE_INVALID, f"定价模板不可用：{exc}",
                              status=422, details={"template": name}) from None
    try:
        result = price_template.preview_price(purchase, weight, raw_template, rate=rate)
    except price_template.PriceTemplateError as exc:
        raise errors.unprocessable(str(exc)) from None
    return {
        "price": result["price"],
        "currency": result["currency"],
        "lines": result["lines"],
        "linesCny": result["linesCny"],
        "rate": result["rate"],
        "rateSource": result["rateSource"],
        "templateName": result.get("templateName") or template.get("name"),
        "missingRateFields": result.get("missingRateFields", []),
        "isEstimate": bool(result.get("isEstimate")),
        "site": (payload.site or template.get("site") or "").strip().upper(),
        "purchasePriceCny": result.get("purchasePriceCny"),
        "packageWeightKg": result.get("packageWeightKg"),
    }
@router.post("/templates/select", summary="记住某个账号当前用的是哪套定价模板",
             dependencies=[require_permission("process")])
def select_template(payload: dict[str, Any], db: DbSession,
                    operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    name = str(payload.get("name") or "").strip()
    if not name:
        raise errors.validation("请选择模板", field="name")
    if name not in setting_service.price_templates(db, operator_id=_template_scope(db, operator)):
        raise errors.not_found(f"模板「{name}」不存在", name=name)
    account = str(payload.get("account") or payload.get("accountId") or "").strip()
    setting_service.select_template(db, name, account=account)
    db.commit()
    audit_service.record(db, operator=operator, action="template.select",
                         target_kind="template", target_id=name,
                         detail={"name": name, "account": account})
    db.commit()
    return {"account": account, "name": name,
            "selected": setting_service.selected_templates(db)}
@router.post("/templates", summary="保存定价模板（校验后入库）")
def save_template(payload: dict[str, Any], db: DbSession,
                  operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    from services import price_template
    raw = payload.get("template") if isinstance(payload.get("template"), dict) else payload
    with audit_service.guard(db, operator=operator, action="template.save",
                             target_kind="template",
                             target_id=str(raw.get("name") or "")
                             if isinstance(raw, dict) else ""):
        try:
            normalized = price_template.normalize_template(raw)
        except price_template.PriceTemplateError as exc:
            raise errors.AppError(errors.TEMPLATE_INVALID, f"定价模板不可用：{exc}",
                                  status=422, details={"field": "template"}) from None
        setting_service.save_template(db, normalized,
                                     operator_id=_template_scope(db, operator))
        db.commit()
    audit_service.record(db, operator=operator, action="template.save",
                         target_kind="template",
                         target_id=str(normalized.get("name") or ""),
                         detail={"name": normalized.get("name"),
                                 "version": normalized.get("version")})
    db.commit()
    return {"template": normalized,
            "templates": templates(db, operator)["templates"]}
@router.delete("/templates/{name}", summary="删除定价模板")
def delete_template(name: str, db: DbSession,
                    operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    if not setting_service.delete_template(
            db, name, operator_id=_template_scope(db, operator)):
        raise errors.not_found(f"定价模板「{name}」不存在", template=name)
    db.commit()
    audit_service.record(db, operator=operator, action="template.delete",
                         target_kind="template", target_id=name,
                         detail={"name": name})
    db.commit()
    return {"deleted": True, "name": name,
            "templates": templates(db, operator)["templates"]}
@router.get("/logs/tail", summary="服务端运行日志尾部（排查用）",
            dependencies=[require_permission("admin")])
def logs_tail(limit: str | None = None) -> dict[str, Any]:
    count = 200
    if limit:
        try:
            count = max(1, min(2000, int(limit)))
        except (TypeError, ValueError):
            raise errors.validation("limit 必须是整数", field="limit") from None
    path = get_settings().logs_dir / "server.log"
    if not path.exists():
        return {"lines": [], "path": str(path), "missing": True}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            tail = collections.deque(handle, maxlen=count)
        return {"lines": [line.rstrip() for line in tail], "path": str(path)}
    except OSError as exc:
        raise errors.AppError(errors.INTERNAL, f"读取日志失败：{exc}", status=500) from None
@router.get("/maintenance/backfill", summary="清点仓库行缺失的账号归属",
            dependencies=[require_permission("admin")])
def backfill_survey(db: DbSession) -> dict[str, Any]:
    from services import backfill_service
    return backfill_service.survey(db)
@router.post("/maintenance/backfill", summary="按账号店铺清单回填仓库账号",
             dependencies=[require_permission("admin")])
def backfill_apply(db: DbSession, operator: OperatorDep,
                   payload: dict[str, Any] | None = None) -> dict[str, Any]:
    from services import backfill_service
    body = payload or {}
    dry_run = not parse_bool(body.get("apply"), "apply", False)
    if not dry_run:
        require_writable(db)
    with audit_service.guard(db, operator=operator, action="system.update",
                             target_kind="setting", target_id="backfill"):
        result = backfill_service.apply(db, dry_run=dry_run)
    if not dry_run:
        db.commit()
        audit_service.record(db, operator=operator, action="system.update",
                             target_kind="setting", target_id="backfill",
                             detail={"verb": "backfill",
                                     "fixed": result.get("fixed") or 0,
                                     "missing": result.get("missing") or 0})
        db.commit()
    return result
@router.get("/maintenance/prune", summary="清点可清理的运行时缓存",
            dependencies=[require_permission("admin")])
def prune_survey(days: float = 7.0) -> dict[str, Any]:
    from services import prune_service
    if days < 0:
        raise errors.validation("天数不能为负", field="days")
    report = prune_service.prune(get_settings().data_dir, days, confirm=False)
    report.pop("deletable", None)
    return report
@router.post("/maintenance/prune", summary="清理运行时缓存（只删图片缓存，不动记录）",
             dependencies=[require_permission("admin")])
def prune_run(payload: dict[str, Any] | None = None, db: DbSession = None,
              operator: OperatorDep = None) -> dict[str, Any]:
    from services import prune_service
    require_writable(db)
    body = payload or {}
    try:
        days = float(body.get("days", 7))
    except (TypeError, ValueError):
        raise errors.validation("天数必须是数字", field="days") from None
    if days < 0:
        raise errors.validation("天数不能为负", field="days")
    confirm = parse_bool(body.get("confirm"), "confirm", False)
    result = prune_service.prune(get_settings().data_dir, days, confirm=confirm)
    if confirm and db is not None:
        audit_service.record(
            db, operator=operator, action="system.update",
            target_kind="setting", target_id="prune",
            detail={"verb": "prune", "days": days,
                    "files": result.get("deleted") or 0,
                    "bytes": result.get("bytes") or 0})
        db.commit()
    return result
@health_router.get("/share/health", summary="共享服务端探活（无鉴权，客户端拿 token 前用）")
def share_health(request: Request) -> dict[str, Any]:
    from services import share_service
    share_service.note_client(request, authenticated=False)
    return share_service.health_view()
@router.get("/share", summary="共享状态：监听地址、本机 IP、在线客户端、库健康")
def share_status(request: Request, db: DbSession) -> dict[str, Any]:
    from services import share_service
    share_service.note_client(request, authenticated=True)
    return share_service.share_view(db)
@router.post("/share", summary="切换共享模式（落库，需重启生效）",
             dependencies=[require_permission("admin")])
def set_share(request: Request, payload: dict[str, Any], db: DbSession,
              operator: OperatorDep) -> dict[str, Any]:
    from services import share_service
    share_service.note_client(request, authenticated=True)
    raw = payload.get("sharedMode") if isinstance(payload, dict) else None
    if raw is None:
        raise errors.validation("缺少 sharedMode", field="sharedMode")
    value = parse_bool(raw, "sharedMode")
    result = share_service.set_shared_mode(db, value)
    db.commit()
    audit_service.record(db, operator=operator, action="system.update",
                         target_kind="setting", target_id="sharedMode",
                         detail={"verb": "share", "sharedMode": bool(value),
                                 "restartRequired": bool(
                                     result.get("restartRequired"))})
    db.commit()
    return result
