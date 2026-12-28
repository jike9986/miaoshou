from __future__ import annotations
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from fastapi import APIRouter, Query
from pydantic import Field
from api.deps import DbSession, OperatorDep, require_writable
from core import errors
from schemas.common import CamelModel
from services import account_service, mcp_service, purchase_stat_service
router = APIRouter(prefix="/purchase", tags=["采购"])
PURCHASE_ORDER_LIST_TOOL = "ewmGoodsPurchaseOrderFetchSearchGoodsPurchaseOrderPage"
ORDER_PACKAGE_LIST_TOOL = "orderPackageFetchSearchPackageList"
PURCHASE_RECORD_TOOL = "orderPurchaseOrderPurchaseRecordSearchList"
def _account(db: DbSession, operator: OperatorDep, account_id: Any):
    account = account_service.require_account(db, account_id)
    if not account_service.has_account_access(db, account.id, operator.id):
        raise errors.AppError(errors.FORBIDDEN, "无权访问该妙手账号的采购数据", status=403)
    return account
def _accounts(db: DbSession, operator: OperatorDep, account_id: Any) -> list[Any]:
    raw = str(account_id or "").strip()
    ids = [part.strip() for part in raw.split(",") if part.strip()]
    if not ids:
        return [_account(db, operator, account_id)]
    return [_account(db, operator, one) for one in ids]
def _require_key(db: DbSession, account: Any) -> str:
    key = mcp_service.get_key(db, account.id)
    if not key:
        raise errors.AppError(
            "MCP_KEY_INVALID",
            "还没有配置妙手 MCP 密钥，请到 设置 → 妙手 MCP 填写后再看",
            status=400)
    return key
def _is_empty_data_error(exc: Exception) -> bool:
    text = str(getattr(exc, "message", "") or exc)
    return "没有符合条件的数据" in text
def _call(key: str, tool: str, params: dict[str, Any]) -> Any:
    payload = mcp_service.call_business_tool_json(key, tool, params)
    if isinstance(payload, dict):
        result = str(payload.get("result") or "").lower()
        code = str(payload.get("code") or "").lower()
        if (result and result != "success") or (code and code != "success"):
            message = str(payload.get("message") or payload.get("msg") or "妙手返回失败")
            raise errors.AppError("UPSTREAM_ERROR", message, status=502,
                                  details={"upstreamCode": code or result})
    return payload
def _purchase_map(key: str) -> dict[str, dict[str, Any]]:
    cache_key = key[-12:]
    now = time.time()
    cached = _purchase_map_cache.get(cache_key)
    if cached and now - cached[0] < TAB_COUNTS_TTL_SECONDS:
        return cached[1]
    records: list[dict[str, Any]] = []
    for page in range(1, 8):
        try:
            payload = _call(key, PURCHASE_RECORD_TOOL, {"page": page, "pageSize": 50})
        except Exception as exc:  # noqa: BLE001
            if _is_empty_data_error(exc):
                break
            raise
        data = (payload or {}).get("data") or {}
        chunk = data.get("list") or []
        records.extend(chunk)
        if len(chunk) < 50:
            break
    mapping: dict[str, dict[str, Any]] = {}
    for rec in records:
        packages = rec.get("purchaseOrderPackages") or []
        shipped = any(p.get("gmtShip") for p in packages)
        for op in rec.get("opOrderPackageList") or []:
            sn = str(op.get("platformOrderSn") or "")
            if sn:
                mapping[sn] = {
                    "purchaseOrderSn": str(rec.get("purchaseOrderSn") or ""),
                    "shipped": shipped,
                    "waybillCode": str(rec.get("waybillCode") or ""),
                }
    try:
        for page in range(1, 4):
            try:
                payload = _call(key, PO_LIST_TOOL, {"page": page, "pageSize": 50})
            except Exception as exc:  # noqa: BLE001
                if _is_empty_data_error(exc):
                    break
                raise
            rows = _find_list(payload)
            for row in rows:
                sn = str(row.get("platformOrderSn") or "")
                if sn and sn not in mapping:
                    mapping[sn] = {
                        "purchaseOrderSn": str(row.get("goodsPurchaseOrderSn")
                                               or row.get("goodsPurchaseOrderId") or ""),
                        "shipped": False,
                        "waybillCode": "",
                    }
            if len(rows) < 50:
                break
    except Exception:  # noqa: BLE001 - 采购单查不到不影响采购记录
        pass
    _purchase_map_cache[cache_key] = (now, mapping)
    return mapping
def _annotate_purchase(rows: list[dict[str, Any]], mapping: dict[str, dict[str, Any]]) -> None:
    for row in rows:
        sn = str(((row.get("orderInfo") or {}).get("platformOrderSn")) or "")
        info = mapping.get(sn)
        row["purchase"] = {
            "purchased": bool(info),
            "shipped": bool(info and info.get("shipped")),
            "purchaseOrderSn": (info or {}).get("purchaseOrderSn", ""),
        }
def _find_list(payload: Any) -> list[dict[str, Any]]:
    queue: list[Any] = [payload]
    while queue:
        node = queue.pop(0)
        if isinstance(node, list):
            if node and all(isinstance(item, dict) for item in node):
                return node
            queue.extend(node)
        elif isinstance(node, dict):
            for key in ("list", "records", "rows", "items", "data", "result",
                        "goodsPurchaseOrderList", "orderPackageList"):
                if key in node:
                    queue.append(node[key])
            queue.extend(v for k, v in node.items()
                         if k not in ("list", "records", "rows", "items", "data", "result",
                                      "goodsPurchaseOrderList", "orderPackageList"))
    return []
def _find_total(payload: Any) -> int | None:
    queue: list[Any] = [payload]
    while queue:
        node = queue.pop(0)
        if isinstance(node, dict):
            for key in ("total", "totalCount", "totalNum", "count"):
                value = node.get(key)
                if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
                    return int(value)
            queue.extend(node.values())
        elif isinstance(node, list):
            queue.extend(node)
    return None
def _page(db: DbSession, operator: OperatorDep, account_id: Any, page: int,
          page_size: int, tool: str) -> dict[str, Any]:
    account = _account(db, operator, account_id)
    key = _require_key(db, account)
    payload = _call(key, tool, {"page": page, "pageSize": page_size})
    rows = _find_list(payload)
    return {
        "accountId": str(account.id),
        "page": page,
        "pageSize": page_size,
        "total": _find_total(payload),
        "list": rows,
        "raw": payload if not rows else None,
    }
@router.get("/orders", summary="采购单列表（采购单 + 1688 采购记录）")
def purchase_orders(db: DbSession, operator: OperatorDep,
                    page: int = Query(default=1, ge=1),
                    pageSize: int = Query(default=20, ge=10, le=100),
                    accountId: str | None = Query(default=None)) -> dict[str, Any]:
    account = _account(db, operator, accountId)
    key = _require_key(db, account)
    rows: list[dict[str, Any]] = []
    try:
        payload = _call(key, PO_LIST_TOOL, {"page": 1, "pageSize": 50})
        for row in _find_list(payload):
            rows.append({
                "purchaseOrderSn": (row.get("goodsPurchaseOrderSn")
                                    or row.get("goodsPurchaseOrderInternalSn")
                                    or str(row.get("goodsPurchaseOrderId") or "")),
                "purchaseOrderSeller": ((row.get("goodsPurchaseOrderSupplier") or {})
                                        .get("shopName") or ""),
                "purchaseOrderPayment": row.get("goodsPurchaseOrderTotalPrice") or "",
                "purchaseOrderShippingFee": row.get("shippingFee"),
                "purchaseOrderOtherFee": row.get("otherFee"),
                "waybillCode": "",
                "purchasePlatformName": row.get("goodsPurchasePlatform") or "",
                "gmtPurchaseOrderStart": row.get("gmtCreate") or "",
                "status": row.get("status") or "",
                "purchaseItems": [{
                    "sourceTitle": sku.get("goodsName") or "",
                    "sourceSkuSubName": sku.get("goodsSkuOuterId") or "",
                    "sourceUnitPrice": sku.get("purchasePrice") or "",
                    "sourceQuantity": sku.get("purchaseNum") or "",
                } for sku in (row.get("goodsPurchaseOrderSkuList") or [])],
                "opOrderPackageList": ([{"platformOrderSn": row.get("platformOrderSn")}]
                                       if row.get("platformOrderSn") else []),
                "purchaseOrderPackages": [],
            })
    except Exception:  # noqa: BLE001 - 采购单查不到不影响采购记录
        pass
    try:
        payload = _call(key, PURCHASE_RECORD_TOOL, {"page": 1, "pageSize": pageSize})
        rows.extend(_find_list(payload))
    except Exception:  # noqa: BLE001
        pass
    start = (page - 1) * pageSize
    return {
        "accountId": str(account.id),
        "page": page,
        "pageSize": pageSize,
        "total": len(rows),
        "list": rows[start:start + pageSize],
        "raw": None,
    }
PACKAGE_TABS: dict[str, tuple[str, str]] = {
    "waitProcess": ("appPackageTab", "waitProcess"),
    "waitShip": ("appPackageTab", "waitShip"),
    "waitReceiverConfirm": ("appPackageTab", "waitReceiverConfirm"),
    "cancelled": ("appPackageStatus", "cancelled"),
    "finished": ("appPackageStatus", "finished"),
}
_package_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
PACKAGE_CACHE_TTL_SECONDS = 60.0
def _is_too_large_error(exc: Exception) -> bool:
    text = str(getattr(exc, "message", "") or exc)
    return "responseTooLarge" in text or "响应内容过大" in text
def _all_packages(key: str, tab: str) -> list[dict[str, Any]]:
    cache_key = f"{key[-12:]}:{tab}"
    now = time.time()
    cached = _package_cache.get(cache_key)
    if cached and now - cached[0] < PACKAGE_CACHE_TTL_SECONDS:
        return cached[1]
    base: dict[str, Any] = {}
    if tab and tab != "all":
        field, value = PACKAGE_TABS[tab]
        base[field] = value
    def fetch_page(page: int, page_size: int) -> Any:
        return _call(key, ORDER_PACKAGE_LIST_TOOL,
                     {"page": page, "pageSize": page_size, **base})
    def fetch_all(page_size: int) -> list[dict[str, Any]]:
        first = fetch_page(1, page_size)
        rows = list(_find_list(first))
        total = _find_total(first)
        if total is not None:
            pages = min(60, max(1, (total + page_size - 1) // page_size))
        else:
            pages = 1 if len(rows) < page_size else 40
        if pages > 1:
            with ThreadPoolExecutor(max_workers=min(6, pages - 1)) as pool:
                for chunk in pool.map(
                    lambda page: _find_list(fetch_page(page, page_size)),
                    range(2, pages + 1),
                ):
                    rows.extend(chunk)
        return rows
    rows: list[dict[str, Any]] = []
    for page_size in (50, 25, 10):
        try:
            rows = fetch_all(page_size)
            break
        except Exception as exc:  # noqa: BLE001
            if _is_empty_data_error(exc):
                rows = []
                break
            if _is_too_large_error(exc) and page_size > 10:
                continue
            raise
    rows.sort(key=lambda r: str(((r.get("orderInfo") or {}).get("gmtOrderStart")) or ""),
              reverse=True)
    _package_cache[cache_key] = (now, rows)
    return rows
@router.get("/packages", summary="订单包裹列表（妙手 MCP，按订单处理 tab 分组）")
def order_packages(db: DbSession, operator: OperatorDep,
                   page: int = Query(default=1, ge=1),
                   pageSize: int = Query(default=20, ge=10, le=200),
                   tab: str = Query(default="all", description="订单处理 tab：all/waitProcess/waitShip/waitReceiverConfirm/cancelled/finished"),
                   purchaseFilter: str = Query(default="all", description="待处理里按采购状态筛：all/notBought/bought"),
                   accountId: str | None = Query(default=None),
                   refresh: bool = Query(default=False)) -> dict[str, Any]:
    accounts = _accounts(db, operator, accountId)
    if tab and tab != "all" and tab not in PACKAGE_TABS:
        raise errors.validation(f"不支持的订单 tab：{tab}", field="tab")
    if purchaseFilter not in {"all", "notBought", "bought"}:
        raise errors.validation(f"不支持的采购筛选项：{purchaseFilter}", field="purchaseFilter")
    keys = [(account, _require_key(db, account)) for account in accounts]
    if refresh:
        for _account, key in keys:
            prefix = key[-12:]
            for cache_key in [name for name in _package_cache if name.startswith(prefix)]:
                _package_cache.pop(cache_key, None)
            _purchase_map_cache.pop(prefix, None)
    def fetch(item: tuple[Any, str]) -> tuple[Any, list[dict[str, Any]], bool]:
        account, key = item
        chunk = _all_packages(key, tab or "all")
        try:
            _annotate_purchase(chunk, _purchase_map(key))
            annotated = True
        except Exception:  # noqa: BLE001 - 采购记录查不到就只显示包裹，不拖垮列表
            annotated = False
        return account, chunk, annotated
    if len(keys) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(keys))) as pool:
            fetched = list(pool.map(fetch, keys))
    else:
        fetched = [fetch(item) for item in keys]
    rows: list[dict[str, Any]] = []
    all_annotated = True
    for account, chunk, annotated in fetched:
        all_annotated = all_annotated and annotated
        owner = account.name or f"账号 {account.id}"
        tags = purchase_stat_service.tags_for(db, account.id)
        for row in chunk:
            one = dict(row)
            one["ownerId"] = str(account.id)
            one["ownerName"] = owner
            one["statTag"] = tags.get(str(row.get("opOrderPackageId")) or "")
            rows.append(one)
    rows.sort(key=lambda r: str(((r.get("orderInfo") or {}).get("gmtOrderStart")) or ""),
              reverse=True)
    wait_split: dict[str, int] | None = None
    if (tab or "all") == "waitProcess" and all_annotated:
        not_bought = sum(
            1 for row in rows
            if not (row.get("purchase") or {}).get("purchased"))
        wait_split = {"all": len(rows), "notBought": not_bought,
                      "bought": len(rows) - not_bought}
        if purchaseFilter != "all":
            want = purchaseFilter == "bought"
            rows = [row for row in rows
                    if bool((row.get("purchase") or {}).get("purchased")) is want]
    start = (page - 1) * pageSize
    return {
        "accountId": ",".join(str(a.id) for a in accounts),
        "page": page,
        "pageSize": pageSize,
        "tab": tab or "all",
        "purchaseFilter": purchaseFilter,
        "total": len(rows),
        "list": rows[start:start + pageSize],
        "waitProcessSplit": wait_split,
        "raw": None,
    }
TAB_COUNTS_TTL_SECONDS = 60.0
_tab_counts_cache: dict[str, tuple[float, dict[str, int | None]]] = {}
_purchase_map_cache: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}
_COUNTED_TABS = ("waitProcess", "waitShip", "waitReceiverConfirm", "finished", "cancelled")
def _count_for_tab(key: str, tab: str) -> int | None:
    params: dict[str, Any] = {"page": 1, "pageSize": 10}
    if tab != "all":
        field, value = PACKAGE_TABS[tab]
        params[field] = value
    try:
        payload = _call(key, ORDER_PACKAGE_LIST_TOOL, params)
    except Exception as exc:  # noqa: BLE001
        if _is_empty_data_error(exc):
            return 0
        raise
    return _find_total(payload)
def _split_for_key(key: str) -> dict[str, int] | None:
    try:
        wp_rows = _all_packages(key, "waitProcess")
        mapping = _purchase_map(key)
        not_bought = 0
        bought_unshipped = 0
        for row in wp_rows:
            sn = str(((row.get("orderInfo") or {}).get("platformOrderSn")) or "")
            info = mapping.get(sn)
            if not info:
                not_bought += 1
            elif not info.get("shipped"):
                bought_unshipped += 1
        return {"notBought": not_bought, "boughtUnshipped": bought_unshipped,
                "bought": len(wp_rows) - not_bought}
    except Exception:  # noqa: BLE001
        return None
@router.get("/package-tabs", summary="订单处理各 tab 数量（带 2 分钟缓存，多账号累加）")
def package_tabs(db: DbSession, operator: OperatorDep,
                 accountId: str | None = Query(default=None),
                 refresh: bool = Query(default=False)) -> dict[str, Any]:
    accounts = _accounts(db, operator, accountId)
    cache_key = ",".join(str(a.id) for a in accounts)
    now = time.time()
    cached = _tab_counts_cache.get(cache_key)
    if refresh:
        for acc in accounts:
            _purchase_map_cache.pop(str(acc.id), None)
    if not refresh and cached and now - cached[0] < TAB_COUNTS_TTL_SECONDS:
        return {"accountId": cache_key, "counts": cached[1], "waitProcessSplit": cached[2]}
    prepared = [_require_key(db, account) for account in accounts]
    counts: dict[str, int | None] = {tab: 0 for tab in _COUNTED_TABS}
    ok = True
    split_total = {"notBought": 0, "boughtUnshipped": 0, "bought": 0}
    split_ok = True
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(prepared) * 6))) as pool:
        count_futures = [(tab, pool.submit(_count_for_tab, key, tab))
                         for key in prepared for tab in _COUNTED_TABS]
        split_futures = [pool.submit(_split_for_key, key) for key in prepared]
        for tab, fut in count_futures:
            try:
                value = fut.result()
            except Exception:  # noqa: BLE001 - 单个 tab 查失败不拖垮整排数字
                value = None
            if isinstance(value, int) and counts.get(tab) is not None:
                counts[tab] = (counts[tab] or 0) + value
            else:
                ok = False
                counts[tab] = None
        for fut in split_futures:
            try:
                part = fut.result()
            except Exception:  # noqa: BLE001
                part = None
            if part is None:
                split_ok = False
            else:
                split_total["notBought"] += part["notBought"]
                split_total["boughtUnshipped"] += part["boughtUnshipped"]
                split_total["bought"] += part["bought"]
    known = [v for v in counts.values() if isinstance(v, int)]
    counts["all"] = sum(known) if ok and len(known) == len(_COUNTED_TABS) else None
    split = split_total if split_ok and counts.get("waitProcess") else None
    _tab_counts_cache[cache_key] = (now, counts, split)
    return {"accountId": cache_key, "counts": counts, "waitProcessSplit": split}
STYLE_CODE_RE = re.compile(r"^(\d{3,})\s*(.*)$")
_COLOR_CN = {
    "hitam": "黑", "putih": "白", "merah": "红", "biru": "蓝", "hijau": "绿",
    "kuning": "黄", "oren": "橙", "jingga": "橙", "ungu": "紫", "kelabu": "灰",
    "emas": "金", "perak": "银", "coklat": "棕", "cokelat": "棕", "koko": "棕",
    "kopi": "咖啡", "mawar": "玫瑰", "glasier": "冰蓝", "pasir": "米色",
    "krim": "米白", "krem": "米白", "khaki": "卡其", "beige": "米色",
    "salji": "雪白", "zaitun": "橄榄", "maroon": "栗红", "navy": "藏蓝",
    "olive": "橄榄", "army": "军绿", "aurora": "极光", "mewah": "奢华",
    "marshmallow": "棉花糖", "kulit": "皮", "kasut": "鞋", "fabrik": "布",
    "kanvas": "帆布", "kotak": "盒装", "bahan": "材料", "mesra": "环保",
    "alam": "环境", "puisi": "诗", "bunga": "花", "persik": "桃",
    "warna": "", "berwarna": "", "dan": "", "dengan": "",
    "pink": "粉", "purple": "紫", "black": "黑", "white": "白", "red": "红",
    "blue": "蓝", "green": "绿", "yellow": "黄", "orange": "橙", "grey": "灰",
    "gray": "灰", "gold": "金", "silver": "银", "brown": "棕", "coffee": "咖啡",
    "cream": "米白", "ivory": "象牙白", "rose": "玫瑰", "violet": "紫",
    "đen": "黑", "trắng": "白", "đỏ": "红", "hồng": "粉", "vàng": "黄",
    "tím": "紫", "nâu": "棕", "xám": "灰", "xanh": "蓝", "bạc": "银",
    "cam": "橙", "mét": "米", "màu": "", "và": "", "hết": "断", "hàng": "货",
    "chiến": "战争", "tranh": "",
    "ดำ": "黑", "ขาว": "白", "แดง": "红", "เขียว": "绿", "เหลือง": "黄",
    "น้ำเงิน": "蓝", "ชมพู": "粉", "น้ำตาล": "棕", "เทา": "灰", "ม่วง": "紫",
    "ทอง": "金", "เงิน": "银", "สี": "", "และ": "",
}
_COLOR_PHRASES = (
    ("merah jambu mawar", "玫瑰粉"), ("merah jambu", "粉红"),
    ("hitam pekat", "深黑"), ("biru glasier", "冰蓝"), ("oren kelabu", "橙灰"),
    ("emas hitam", "黑金"), ("dua bar", "两条杠"), ("dua jalur", "两条杠"),
    ("dalam kotak", "盒装"), ("berkotak", "盒装"), ("kulit hitam", "黑皮"),
    ("bahan mesra", "环保材料"), ("mesra alam", "环保"),
    ("dibungkus dalam", "包装"), ("dibungkus", "包装"),
    ("kasut bola baling", "球鞋"), ("fabrik kanvas", "帆布"),
    ("puisi bunga persik", "桃花诗"), ("ngựa cầu vồng", "彩虹马"),
    ("cầu vồng", "彩虹"), ("nụ cười", "笑脸"), ("cà phê", "咖啡"),
    ("chiến tranh", "战争"), ("đã hết hàng", "已断货"), ("hết hàng", "断货"),
    ("kích thước", "尺码"), ("xanh dương đậm", "深蓝"), ("xanh dương", "蓝"),
    ("xanh lá cây", "绿"), ("xanh lá", "绿"),
    ("สีน้ำเงิน", "蓝"), ("สีน้ำตาล", "棕"), ("สีเหลือง", "黄"),
    ("สีเขียว", "绿"), ("สีชมพู", "粉"), ("สีม่วง", "紫"), ("สีเทา", "灰"),
    ("สีดำ", "黑"), ("สีแดง", "红"), ("สีขาว", "白"),
    ("berwarna", ""), ("warna", ""), ("màu", ""), ("และ", ""),
)
_COLOR_DARK = ("tua", "pekat", "gelap", "đậm", "tối", "เข้ม")
_COLOR_LIGHT = ("muda", "cerah", "terang", "nhạt", "sáng", "อ่อน")
def _cn_color(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return "—"
    lowered = text.casefold()
    for phrase, cn in sorted(_COLOR_PHRASES, key=lambda pair: len(pair[0]),
                             reverse=True):
        lowered = lowered.replace(phrase, f" {cn} " if cn else " ")
    out: list[str] = []
    for token in (lowered.replace("-", " - ").replace("–", " – ")
                  .replace("—", " — ").replace(",", " ").replace(".", " ")
                  .split()):
        if token.isdigit():
            out.append(token)
        elif token in ("-", "–", "—"):
            out.append(token)
        elif len(token) == 1 and token.isascii() and token.isalpha():
            continue
        elif token in _COLOR_DARK:
            out[-1] = f"深{out[-1]}" if out else "深"
        elif token in _COLOR_LIGHT:
            out[-1] = f"浅{out[-1]}" if out else "浅"
        elif token in _COLOR_CN:
            if _COLOR_CN[token]:
                out.append(_COLOR_CN[token])
        else:
            out.append(token)
    return "".join(out).strip() or text
@router.get("/stats/products", summary="统计可选的产品（按平台商品ID）")
def purchase_stats_products(db: DbSession, operator: OperatorDep,
                            accountId: str | None = Query(default=None),
                            tab: str = Query(default="waitProcess")) -> dict[str, Any]:
    accounts = _accounts(db, operator, accountId)
    if tab and tab != "all" and tab not in PACKAGE_TABS:
        raise errors.validation(f"不支持的订单 tab：{tab}", field="tab")
    keys = [_require_key(db, account) for account in accounts]
    if len(keys) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(keys))) as pool:
            chunks = list(pool.map(lambda k: _all_packages(k, tab or "waitProcess"), keys))
    else:
        chunks = [_all_packages(key, tab or "waitProcess") for key in keys]
    products: dict[str, dict[str, Any]] = {}
    for chunk in chunks:
        for row in chunk:
            for item in row.get("items") or []:
                pid = str(item.get("platformItemId") or "")
                if not pid:
                    continue
                entry = products.setdefault(pid, {
                    "platformItemId": pid,
                    "title": str(item.get("title") or ""),
                    "picUrl": str(item.get("picUrl") or ""),
                    "price": 0.0,
                    "currency": str((row.get("orderInfo") or {}).get("currency") or ""),
                    "quantity": 0,
                    "colors": set(),
                    "codes": {},
                })
                if not entry.get("price"):
                    try:
                        entry["price"] = float(item.get("discountedPrice") or item.get("originalPrice") or 0)
                    except (TypeError, ValueError):
                        entry["price"] = 0.0
                entry["quantity"] += int(item.get("quantity") or 0) or 0
                sku = str(item.get("skuSubName") or "")
                if "," in sku:
                    head, _, _ = sku.rpartition(",")
                    cn = _cn_color(head.strip())
                    entry["colors"].add(cn)
                    match = STYLE_CODE_RE.match(cn)
                    if match and match.group(1):
                        entry["codes"][match.group(1)] = entry["codes"].get(match.group(1), 0) + 1
    out = []
    for entry in sorted(products.values(), key=lambda e: -e["quantity"]):
        codes = entry.get("codes") or {}
        out.append({
            "platformItemId": entry["platformItemId"],
            "title": entry["title"],
            "picUrl": entry.get("picUrl") or "",
            "code": max(codes, key=lambda k: codes[k]) if codes else "",
            "price": round(float(entry.get("price") or 0), 2),
            "currency": entry.get("currency") or "",
            "quantity": entry["quantity"],
            "colors": sorted(entry["colors"]),
        })
    return {"accountId": ",".join(str(a.id) for a in accounts), "tab": tab or "waitProcess",
            "products": out}
@router.get("/stats", summary="订单商品统计：款式 → 颜色 → 尺码数量")
def purchase_stats(db: DbSession, operator: OperatorDep,
                   accountId: str | None = Query(default=None),
                   tab: str = Query(default="waitProcess"),
                   opOrderPackageIds: str = Query(default="", description="只统计这些包裹（勾选的），逗号分隔"),
                   platformItemIds: str = Query(default="", description="只统计这些产品（平台商品ID），逗号分隔"),
                   refresh: bool = Query(default=False, description="绕过缓存重新拉（重打标签用）")) -> dict[str, Any]:
    accounts = _accounts(db, operator, accountId)
    if tab and tab != "all" and tab not in PACKAGE_TABS:
        raise errors.validation(f"不支持的订单 tab：{tab}", field="tab")
    keys = [_require_key(db, account) for account in accounts]
    if refresh:
        for key in keys:
            prefix = key[-12:]
            for name in [n for n in _package_cache if n.startswith(prefix)]:
                _package_cache.pop(name, None)
    def pull(key: str) -> list[dict[str, Any]]:
        return _all_packages(key, tab or "waitProcess")
    if len(keys) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(keys))) as pool:
            chunks = list(pool.map(pull, keys))
    else:
        chunks = [pull(key) for key in keys]
    only = {int(v) for v in opOrderPackageIds.split(",") if v.strip().isdigit()}
    only_items = {v.strip() for v in platformItemIds.split(",") if v.strip()}
    day = purchase_stat_service.today()
    tags_by_account = {str(a.id): purchase_stat_service.tags_for(db, a.id) for a in accounts}
    fresh: dict[str, list[str]] = {str(a.id): [] for a in accounts}
    styles: dict[str, dict[str, Any]] = {}
    amount_total = 0.0
    currency = ""
    rate = 0.0
    for account, chunk in zip(accounts, chunks):
        tags = tags_by_account[str(account.id)]
        for row in chunk:
            pkg_id = str(row.get("opOrderPackageId") or "")
            if only and int(pkg_id or 0) not in only:
                continue
            old_tag = tags.get(pkg_id)
            if old_tag and old_tag != day:
                continue
            info = row.get("orderInfo") or {}
            if not currency:
                currency = str(info.get("currency") or "")
                try:
                    rate = float(info.get("exchangeRate") or 0)
                except (TypeError, ValueError):
                    rate = 0.0
            touched = False
            for item in row.get("items") or []:
                if only_items and str(item.get("platformItemId") or "") not in only_items:
                    continue
                touched = True
                title = str(item.get("title") or "").strip() or "未命名款式"
                sku = str(item.get("skuSubName") or "").strip()
                color, size = sku, ""
                if "," in sku:
                    head, _, tail = sku.rpartition(",")
                    color, size = head.strip(), tail.strip()
                color = _cn_color(color)
                match = STYLE_CODE_RE.match(color)
                code, cname = (match.group(1), match.group(2).strip()) if match else ("", color)
                style_key = code or title
                qty = int(item.get("quantity") or 0) or 0
                style = styles.setdefault(style_key, {
                    "title": title, "code": code, "total": 0, "colors": {}, "amount": 0.0,
                })
                style["total"] += qty
                bucket = style["colors"].setdefault(cname or color or "—", {})
                bucket[size] = bucket.get(size, 0) + qty
                try:
                    price = float(item.get("discountedPrice") or item.get("originalPrice") or 0)
                except (TypeError, ValueError):
                    price = 0.0
                style["amount"] += price * qty
                amount_total += price * qty
            if touched and pkg_id:
                fresh[str(account.id)].append(pkg_id)
    def size_key(value: str) -> tuple[int, str]:
        return (int(value), "") if value.isdigit() else (0, value)
    out = []
    for style in sorted(styles.values(), key=lambda s: -s["total"]):
        colors = [{
            "color": color,
            "sizes": [{"size": size, "count": count}
                      for size, count in sorted(sizes.items(), key=lambda kv: size_key(kv[0]))],
        } for color, sizes in sorted(style["colors"].items())]
        out.append({
            "title": style["title"],
            "code": style["code"],
            "total": style["total"],
            "amount": round(style["amount"], 2),
            "colors": colors,
        })
    packages = [
        {"accountId": acc_id, "opOrderPackageId": pid}
        for acc_id, ids in fresh.items()
        for pid in ids
    ]
    return {
        "accountId": ",".join(str(a.id) for a in accounts),
        "tab": tab or "waitProcess",
        "packages": packages,
        "total": sum(s["total"] for s in out),
        "amount": round(amount_total, 2),
        "currency": currency,
        "rate": rate,
        "styles": out,
    }
class StatTagStyle(CamelModel):
    name: str = Field(default="", description="款式名")
    code: str = Field(default="", description="款号")
    total: int = Field(default=0, description="这一款多少双")
    colors: list[dict[str, Any]] = Field(default_factory=list, description="颜色 → 尺码数量")
class StatTagRequest(CamelModel):
    packages: list[dict[str, str]] = Field(default_factory=list,
                                             description="要打标签的包裹：[{accountId, opOrderPackageId}]")
    accountId: str | None = Field(default=None, description="本次统计的账号")
    total: int = Field(default=0, description="本次统计总双数")
    amount: float = Field(default=0, description="本次采购金额（人民币，卡片单价×双数）")
    userId: str = Field(default="", description="用户ID")
    styles: list[StatTagStyle] = Field(default_factory=list, description="各款汇总（写历史用）")
APP_NOTE_TOOL = "orderPackageBaseInfoModifySaveOrderPackageAppNote"
def _save_app_note(key: str, package_id: str, day: str) -> bool:
    try:
        mcp_service.call_business_tool_json(key, APP_NOTE_TOOL, {
            "opOrderPackageId": int(package_id),
            "appNote": day,
            "isRsyncToForwarder": 0,
        })
        return True
    except Exception:  # noqa: BLE001 - 妙手写接口常报 responseParseError 但其实写成功了
        return False
@router.post("/stats/tag", summary="给统计过的包裹打当天标签（本地 + 妙手本地备注）")
def purchase_stats_tag(payload: StatTagRequest, db: DbSession,
                       operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    by_account: dict[str, list[str]] = {}
    for item in payload.packages:
        acc = str(item.get("accountId") or "").strip()
        pid = str(item.get("opOrderPackageId") or "").strip()
        if acc and pid:
            by_account.setdefault(acc, []).append(pid)
    day = purchase_stat_service.today()
    if not by_account:
        return {"day": day, "tagged": 0, "noted": 0}
    accounts = _accounts(db, operator, ",".join(by_account))
    keys = {str(account.id): _require_key(db, account) for account in accounts}
    for acc, ids in by_account.items():
        purchase_stat_service.tag(db, acc, ids, day)
    db.commit()
    tasks = [(keys[acc], pid) for acc, ids in by_account.items() if acc in keys for pid in ids]
    noted = 0
    if tasks:
        with ThreadPoolExecutor(max_workers=min(6, len(tasks))) as pool:
            results = list(pool.map(lambda item: _save_app_note(item[0], item[1], day), tasks))
        noted = sum(1 for ok in results if ok)
    name_map = {str(account.id): (account.name or "") for account in accounts}
    entry = {
        "at": purchase_stat_service.now_text(),
        "day": day,
        "accountId": str(payload.accountId or ""),
        "accountName": name_map.get(str(payload.accountId or ""), ""),
        "total": int(payload.total or 0),
        "amount": round(float(payload.amount or 0), 2),
        "userId": str(payload.userId or ""),
        "packages": sum(len(v) for v in by_account.values()),
        "styles": [{
            "name": style.name,
            "code": style.code,
            "total": style.total,
            "colors": style.colors,
        } for style in payload.styles],
    }
    purchase_stat_service.append_history(db, payload.accountId or "", entry)
    db.commit()
    return {
        "day": day,
        "tagged": sum(len(v) for v in by_account.values()),
        "noted": noted,
    }
@router.get("/stats/history", summary="统计历史记录")
def purchase_stats_history(db: DbSession, operator: OperatorDep,
                           accountId: str | None = Query(default=None),
                           limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    return {"history": purchase_stat_service.history(db, accountId, limit)}
class PackageActionRequest(CamelModel):
    accountId: str | None = Field(default=None, description="用哪个已保存的妙手账号")
    opOrderPackageIds: list[int] = Field(default_factory=list, description="包裹 ID 列表")
class PackageOneRequest(CamelModel):
    accountId: str | None = Field(default=None, description="用哪个已保存的妙手账号")
    opOrderPackageId: int = Field(description="包裹 ID")
class ShipRequest(CamelModel):
    accountId: str | None = Field(default=None, description="用哪个已保存的妙手账号")
    opOrderPackageIds: list[int] = Field(default_factory=list, description="包裹 ID 列表")
    isVirtualShipment: int = Field(default=0, description="是否虚拟发货")
    tiktokLocalShopShipType: str = Field(default="1", description="TikTok 本土店发货类型：1 自送 / 2 上门揽收")
def _ids(values: list[int]) -> list[int]:
    out = [int(v) for v in values or []]
    if not out:
        raise errors.validation("缺少包裹 ID", field="opOrderPackageIds")
    if len(out) > 200:
        raise errors.validation("一次最多 200 个包裹", field="opOrderPackageIds")
    return out
@router.post("/packages/apply-tracking", summary="申请运单号（1 个走单包接口，多个走批量）",
             dependencies=[])
def apply_tracking(payload: PackageActionRequest, db: DbSession,
                   operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    account = _account(db, operator, payload.accountId)
    key = _require_key(db, account)
    ids = _ids(payload.opOrderPackageIds)
    if len(ids) == 1:
        result = _call(key, "orderPackageLogisticsApply", {"opOrderPackageId": ids[0]})
    else:
        result = _call(key, "orderPackageLogisticsBatchApply", {"opOrderPackageIds": ids})
    return {"opOrderPackageIds": ids, "result": result}
@router.post("/packages/waybill", summary="获取运单面单（返回 PDF 地址）")
def package_waybill(payload: PackageOneRequest, db: DbSession,
                    operator: OperatorDep) -> dict[str, Any]:
    account = _account(db, operator, payload.accountId)
    key = _require_key(db, account)
    result = _call(key, "orderPackageLogisticsGetWaybill",
                   {"opOrderPackageId": str(payload.opOrderPackageId)})
    url = ""
    queue: list[Any] = [result]
    while queue:
        node = queue.pop(0)
        if isinstance(node, dict):
            value = node.get("url")
            if isinstance(value, str) and value.startswith("http"):
                url = value
                break
            queue.extend(node.values())
        elif isinstance(node, list):
            queue.extend(node)
    return {"opOrderPackageId": payload.opOrderPackageId, "url": url, "result": result}
@router.post("/packages/tracking", summary="获取包裹物流轨迹")
def package_tracking(payload: PackageOneRequest, db: DbSession,
                     operator: OperatorDep) -> dict[str, Any]:
    account = _account(db, operator, payload.accountId)
    key = _require_key(db, account)
    result = _call(key, "orderPackageLogisticsGetTrackingList",
                   {"opOrderPackageId": int(payload.opOrderPackageId)})
    return {"opOrderPackageId": payload.opOrderPackageId, "result": result}
@router.post("/packages/ship", summary="包裹发货")
def package_ship(payload: ShipRequest, db: DbSession,
                 operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    account = _account(db, operator, payload.accountId)
    key = _require_key(db, account)
    ids = _ids(payload.opOrderPackageIds)
    result = _call(key, "orderPackageShipPackageShipPackages", {
        "opOrderPackageIds": ids,
        "isVirtualShipment": int(payload.isVirtualShipment),
        "tiktokLocalShopShipType": str(payload.tiktokLocalShopShipType),
    })
    return {"opOrderPackageIds": ids, "result": result}
@router.post("/packages/apply-missing-tracking", summary="一键申请运单号：只给没有运单号的包裹申请")
def apply_missing_tracking(payload: PackageActionRequest, db: DbSession,
                           operator: OperatorDep,
                           tab: str = Query(default="waitProcess")) -> dict[str, Any]:
    require_writable(db)
    account = _account(db, operator, payload.accountId)
    key = _require_key(db, account)
    rows = _all_packages(key, tab or "waitProcess")
    missing = [int(r["opOrderPackageId"]) for r in rows
               if r.get("opOrderPackageId") and not str(r.get("logisticsNo") or "").strip()]
    if not missing:
        return {"applied": 0, "opOrderPackageIds": [], "message": "这个分组里没有缺少运单号的包裹"}
    ids = missing[:200]
    result = _call(key, "orderPackageLogisticsBatchApply", {"opOrderPackageIds": ids})
    return {"applied": len(ids), "opOrderPackageIds": ids, "result": result}
RESELLER_ACCOUNT_TOOL = "resellAccountFetchSearchResellerAccountPage"
RESELLER_ADDRESS_TOOL = "resellAccountFetchGetResellerAccountAddressList"
WAREHOUSE_TOOL = "ewmWarehouseFetchSearchWarehousePage"
SUPPLIER_TOOL = "ewmSupplierFetchSearchSupplierPage"
SOURCE_SKU_TOOL = "ewmSupplierFetchGetAli1688ItemBySourceUrl"
GOODS_SKU_TOOL = "ewmGoodsGoodsSkuSearchGoodsSkuPage"
GOODS_ADD_TOOL = "ewmGoodsOperateAddGoods"
PO_ADD_1688_TOOL = "ewmGoodsPurchaseOrderOperateBatchAdd1688GoodsPurchaseOrder"
PO_LIST_TOOL = "ewmGoodsPurchaseOrderFetchSearchGoodsPurchaseOrderPage"
def _tolerant(key: str, tool: str, params: dict[str, Any]) -> Any:
    try:
        return _call(key, tool, params)
    except errors.AppError as exc:
        code = str((exc.details or {}).get("upstreamCode") or "").lower()
        if code == "responseparseerror" or "响应解析失败" in str(exc.message):
            return {"result": "success", "code": "success",
                    "message": "妙手响应解析失败，已按写入成功处理，请刷新确认"}
        raise
@router.get("/options", summary="采购选项：货源账号 / 仓库 / 供应商")
def purchase_options(db: DbSession, operator: OperatorDep,
                     accountId: str | None = Query(default=None)) -> dict[str, Any]:
    account = _account(db, operator, accountId)
    key = _require_key(db, account)
    return {
        "resellerAccounts": _find_list(_call(key, RESELLER_ACCOUNT_TOOL, {"page": 1, "pageSize": 10})),
        "warehouses": _find_list(_call(key, WAREHOUSE_TOOL, {"page": 1, "pageSize": 10})),
        "suppliers": _find_list(_call(key, SUPPLIER_TOOL, {"page": 1, "pageSize": 50})),
    }
@router.get("/addresses", summary="货源账号的收货地址")
def purchase_addresses(db: DbSession, operator: OperatorDep,
                       resellerAccountId: str = Query(...),
                       accountId: str | None = Query(default=None)) -> dict[str, Any]:
    account = _account(db, operator, accountId)
    key = _require_key(db, account)
    payload = _call(key, RESELLER_ADDRESS_TOOL, {"resellerAccountId": resellerAccountId})
    return {"addresses": _find_list(payload)}
FORWARDER_TOOL = "ewmThirdWarehouseFetchSearchThirdProviderAuthPage"
@router.get("/forwarders", summary="货代（三方仓授权）列表")
def purchase_forwarders(db: DbSession, operator: OperatorDep,
                        accountId: str | None = Query(default=None)) -> dict[str, Any]:
    account = _account(db, operator, accountId)
    key = _require_key(db, account)
    payload = _call(key, FORWARDER_TOOL, {"page": 1, "pageSize": 50})
    providers = _find_list(payload)
    forwarders: list[dict[str, Any]] = []
    for provider in providers:
        warehouses = provider.get("authForwarderWarehouseList") or []
        forwarders.append({
            "authId": str(provider.get("thirdWarehouseProviderAuthId") or ""),
            "providerName": str(provider.get("providerName") or ""),
            "providerId": str(provider.get("providerId") or ""),
            "appCustomerId": str(provider.get("appCustomerId") or ""),
            "type": str(provider.get("type") or ""),
            "warehouses": [{
                "authWarehouseId": str(w.get("forwarderProviderWarehouseAuthId") or ""),
                "warehouseId": str(w.get("forwarderProviderWarehouseId") or ""),
                "warehouseName": str(w.get("warehouseName") or ""),
                "address": str(w.get("address") or ""),
                "contactName": str(w.get("contactName") or ""),
                "contactPhone": str(w.get("contactPhone") or ""),
            } for w in warehouses],
        })
    return {"forwarders": forwarders}
class SourceLinkRequest(CamelModel):
    accountId: str | None = Field(default=None, description="用哪个已保存的妙手账号")
    platformItemIds: list[str] = Field(default_factory=list, description="平台商品 ID 列表")
@router.post("/source-links", summary="按平台商品 ID 反查 1688 货源链接（发布记录）")
def purchase_source_links(payload: SourceLinkRequest, db: DbSession,
                          operator: OperatorDep) -> dict[str, Any]:
    account = _account(db, operator, payload.accountId)
    ids = [str(v).strip() for v in payload.platformItemIds if str(v).strip()]
    if not ids:
        return {"links": {}}
    try:
        _account_obj, client = account_service.client_for(db, account.id)
    except Exception as exc:  # noqa: BLE001
        raise errors.AppError("UPSTREAM_ERROR", f"妙手开放平台凭据不可用：{exc}", status=502)
    links: dict[str, str] = {}
    for pid in ids[:50]:
        try:
            res = client.publish_records(page_no=1, page_size=20, item_id=pid)
        except Exception:  # noqa: BLE001 - 单个查不到不影响其它
            continue
        data = (res or {}).get("data") or {}
        rows = data.get("moveCollectDetailList") or data.get("detailList") or []
        for row in rows:
            if str(row.get("platformItemId")) == pid:
                url = str(row.get("sourceItemUrl") or "").strip()
                if url:
                    links[pid] = url
                break
    if links:
        try:
            from services import setting_service
            data = _links_map(db)
            bucket = data.get(str(account.id))
            bucket = dict(bucket) if isinstance(bucket, dict) else {}
            for pid, url in links.items():
                bucket.setdefault(pid, {"sourceUrl": url})
                if not bucket[pid].get("sourceUrl"):
                    bucket[pid]["sourceUrl"] = url
            data[str(account.id)] = bucket
            setting_service.put(db, PURCHASE_LINKS_SETTING, data)
        except Exception:  # noqa: BLE001
            pass
    return {"links": links}
class SourceSkuRequest(CamelModel):
    accountId: str | None = Field(default=None, description="用哪个已保存的妙手账号")
    sourceUrl: str = Field(description="1688 商品链接")
@router.post("/source-skus", summary="按 1688 链接查商品 SKU")
def source_skus(payload: SourceSkuRequest, db: DbSession,
                operator: OperatorDep) -> dict[str, Any]:
    account = _account(db, operator, payload.accountId)
    key = _require_key(db, account)
    result = _call(key, SOURCE_SKU_TOOL, {"sourceUrl": payload.sourceUrl})
    return {"skus": _find_list(result), "raw": result}
class PurchaseItem(CamelModel):
    sourceItemId: str = Field(description="1688 商品 ID")
    sourceSkuId: str = Field(default="", description="1688 SKU ID")
    sourceSpecId: str = Field(default="", description="1688 规格 ID")
    sourceImgUrl: str = Field(default="", description="1688 图片")
    sourceSkuSubName: str = Field(default="", description="1688 规格名")
    sourcePrice: str = Field(default="", description="1688 价格")
    sourceTitle: str = Field(default="", description="1688 标题")
    sourceProductUrl: str = Field(default="", description="1688 商品链接")
    purchaseNum: int = Field(default=1, description="采购数量")
    purchasePrice: str = Field(default="0", description="采购单价")
    goodsSkuId: int | None = Field(default=None, description="ERP 商品 SKU ID（不填会自动建）")
    platformItemId: str = Field(default="", description="平台商品 ID（用来记住 1688 货源链接）")
class CreatePurchaseOrderRequest(CamelModel):
    accountId: str | None = Field(default=None, description="用哪个已保存的妙手账号")
    resellerAccountId: str = Field(description="1688 采购账号")
    supplierId: str = Field(description="供应商 ID")
    warehouseId: str = Field(description="收货仓库 ID")
    warehouseType: str = Field(default="self", description="仓库类型 self/forwarder")
    thirdWarehouseProviderAuthId: str = Field(default="", description="货代授权 ID（forwarder 时必填）")
    goodsShareFeeType: str = Field(default="1", description="费用分摊方式 1数量 2金额 3重量")
    flow: str = Field(default="general", description="下单方式 general 普通 / fenxiao 分销")
    buyerRemark: str = Field(default="", description="给商家留言")
    consigneeInfo: dict[str, Any] = Field(description="收货地址")
    items: list[PurchaseItem] = Field(default_factory=list, description="采购商品")
    saveOption: str = Field(default="save", description="save 存草稿 / create1688Order 直接下单")
PURCHASE_LINKS_SETTING = "purchase_links"
def _links_map(db: Any) -> dict[str, Any]:
    from services import setting_service
    raw = setting_service.get(db, PURCHASE_LINKS_SETTING, {})
    return dict(raw) if isinstance(raw, dict) else {}
@router.get("/links", summary="已记住的 1688 货源链接（按平台商品 ID）")
def purchase_links(db: DbSession, operator: OperatorDep,
                   accountId: str | None = Query(default=None)) -> dict[str, Any]:
    account = _account(db, operator, accountId)
    bucket = _links_map(db).get(str(account.id))
    return {"links": bucket if isinstance(bucket, dict) else {}}
def _save_links(db: Any, account_id: Any, items: list[PurchaseItem]) -> None:
    from services import setting_service
    data = _links_map(db)
    bucket = data.get(str(account_id))
    bucket = dict(bucket) if isinstance(bucket, dict) else {}
    changed = False
    for item in items:
        key = str(item.platformItemId or "").strip()
        if not key:
            continue
        bucket[key] = {
            "sourceUrl": item.sourceProductUrl,
            "sourceItemId": item.sourceItemId,
            "sourceSkuId": item.sourceSkuId,
            "sourceSpecId": item.sourceSpecId,
            "sourceSkuSubName": item.sourceSkuSubName,
            "sourceTitle": item.sourceTitle,
            "sourcePrice": item.sourcePrice,
            "sourceImgUrl": item.sourceImgUrl,
        }
        changed = True
    if changed:
        data[str(account_id)] = bucket
        setting_service.put(db, PURCHASE_LINKS_SETTING, data)
def _ensure_goods_sku(key: str, item: PurchaseItem) -> int:
    if item.goodsSkuId:
        return int(item.goodsSkuId)
    outer = (item.sourceSkuSubName or "").strip() or item.sourceItemId
    def lookup() -> int | None:
        try:
            found = _call(key, GOODS_SKU_TOOL, {"page": 1, "pageSize": 10,
                                                "goodsMode": "single",
                                                "goodsSkuOuterIds": [outer]})
        except errors.AppError:
            return None
        for sku in _find_list(found):
            if str(sku.get("goodsSkuOuterId") or "") == outer and sku.get("goodsSkuId"):
                return int(sku["goodsSkuId"])
        return None
    existing = lookup()
    if existing:
        return existing
    _tolerant(key, GOODS_ADD_TOOL, {
        "goodsName": (item.sourceTitle or outer)[:500],
        "goodsStatus": "1",
        "goodsMode": "single",
        "goodsSkuList": [{
            "goodsSkuOuterId": outer,
            "purchasePrice": str(item.purchasePrice or "0"),
            "skuImgUrl": item.sourceImgUrl or "",
        }],
    })
    created = lookup()
    if created:
        return created
    raise errors.AppError("UPSTREAM_ERROR", f"建不出 ERP 商品 SKU：{outer}", status=502)
@router.post("/orders/create", summary="建 1688 采购单（草稿 / 直接下单）")
def create_purchase_order(payload: CreatePurchaseOrderRequest, db: DbSession,
                          operator: OperatorDep) -> dict[str, Any]:
    require_writable(db)
    account = _account(db, operator, payload.accountId)
    key = _require_key(db, account)
    if not payload.items:
        raise errors.validation("没有要采购的商品", field="items")
    sku_list = [{
        "goodsSkuId": _ensure_goods_sku(key, item),
        "purchaseNum": int(item.purchaseNum or 1),
        "purchasePrice": str(item.purchasePrice or "0"),
        "sourceItemId": item.sourceItemId,
        "sourceSkuId": item.sourceSkuId,
        "sourceSpecId": item.sourceSpecId,
        "sourceImgUrl": item.sourceImgUrl,
        "sourceSkuSubName": item.sourceSkuSubName,
        "sourcePrice": item.sourcePrice,
        "sourceTitle": item.sourceTitle,
        "sourceProductUrl": item.sourceProductUrl,
    } for item in payload.items]
    order = {
        "resellerAccountId": payload.resellerAccountId,
        "supplierId": payload.supplierId,
        "warehouseId": payload.warehouseId,
        "warehouseType": payload.warehouseType,
        "thirdWarehouseProviderAuthId": payload.thirdWarehouseProviderAuthId,
        "goodsShareFeeType": payload.goodsShareFeeType,
        "flow": payload.flow,
        "buyerRemark": payload.buyerRemark,
        "consigneeInfo": payload.consigneeInfo,
        "goodsSkuList": sku_list,
    }
    result = _tolerant(key, PO_ADD_1688_TOOL,
                       {"goodsPurchaseOrderList": [order], "saveOption": payload.saveOption})
    try:
        _save_links(db, account.id, payload.items)
    except Exception:  # noqa: BLE001 - 记住链接失败不影响建单结果
        pass
    created = None
    try:
        listed = _call(key, PO_LIST_TOOL, {"page": 1, "pageSize": 10})
        rows = _find_list(listed)
        created = rows[0] if rows else None
    except errors.AppError:
        created = None
    record: dict[str, Any] | None = None
    if payload.saveOption == "create1688Order" and created:
        try:
            _po_id = int(created.get("goodsPurchaseOrderId") or 0)
            if _po_id:
                _acc, _client = account_service.client_for(db, account.id)
                _client.post(
                    "/open/v1/ewm/goods_purchase_order/goods_purchase_order/operate/"
                    "batch_add1688_goods_purchase_order_by_goods_purchase_order_ids",
                    {"goodsPurchaseOrderIds": [_po_id]})
                try:
                    _rec = _call(key, PURCHASE_RECORD_TOOL, {"page": 1, "pageSize": 10})
                    _rows = _find_list(_rec)
                    record = _rows[0] if _rows else None
                except Exception:  # noqa: BLE001
                    record = None
        except Exception:  # noqa: BLE001 - 下单失败不影响采购单已建
            pass
    _purchase_map_cache.pop(str(account.id), None)
    _tab_counts_cache.pop(str(account.id), None)
    return {"result": result, "created": created, "record": record}
PROFIT_TOOL = "orderDataProfitTiktokSearchOrderAndItemList"
@router.get("/profit", summary="订单利润（妙手利润接口：订单金额 / 预估结算 / 预估利润）")
def purchase_profit(db: DbSession, operator: OperatorDep,
                    accountId: str | None = Query(default=None),
                    orderSns: str = Query(default="", description="平台订单号，逗号分隔"),
                    shopIds: str = Query(default="", description="店铺 ID，逗号分隔"),
                    gmtFrom: str = Query(default="", description="下单时间起"),
                    gmtTo: str = Query(default="", description="下单时间止")) -> dict[str, Any]:
    account = _account(db, operator, accountId)
    key = _require_key(db, account)
    sns = [s.strip() for s in orderSns.split(",") if s.strip()]
    shops = [int(s) for s in shopIds.split(",") if s.strip().isdigit()]
    if not sns or not shops:
        return {"profit": {}}
    params: dict[str, Any] = {
        "platform": "tiktok",
        "shopIds": shops,
        "orderGmtType": "start",
        "gmtStartFrom": gmtFrom or "2020-01-01 00:00:00",
        "gmtStartTo": gmtTo or "2099-12-31 23:59:59",
        "platformOrderSns": ",".join(sns[:50]),
        "page": 1,
        "pageSize": 50,
    }
    payload = _call(key, PROFIT_TOOL, params)
    out: dict[str, dict[str, Any]] = {}
    for row in _find_list(payload):
        sn = str(row.get("platformOrderSn") or "")
        info = row.get("profitInfo") or {}
        if not sn:
            continue
        out[sn] = {
            "orderAmountCny": info.get("buyerPayAmount"),
            "settleAmountCny": info.get("currentSellerRealIncomeAmount"),
            "profitCny": info.get("profit"),
        }
    return {"profit": out}
@router.get("/shops", summary="店铺列表（跨境/本土，用来显示「内 / 海」）")
def purchase_shops(db: DbSession, operator: OperatorDep,
                   accountId: str | None = Query(default=None)) -> dict[str, Any]:
    out: dict[str, dict[str, Any]] = {}
    for account in _accounts(db, operator, accountId):
        key = _require_key(db, account)
        try:
            payload = _call(key, "productShopGetShopList",
                            {"platform": "tiktok", "pageNo": 1, "pageSize": 50})
        except Exception:  # noqa: BLE001 - 一个账号查不到店铺不影响别的账号
            continue
        for row in _find_list(payload):
            sid = str(row.get("shopId") or "")
            if sid:
                out[sid] = {
                    "isCb": row.get("isCb"),
                    "isCnsc": row.get("isCnsc"),
                    "site": row.get("site"),
                    "siteName": row.get("siteName"),
                }
    return {"shops": out}
