from __future__ import annotations
from collections.abc import Mapping
from typing import Any
from sqlalchemy.orm import Session
from core import errors
from core.constants import CATEGORY_STALE_SECONDS
from core.utils import first_text, now_ts
from models.category import Category
from services.account_service import map_upstream_error
from services.cache import TTLCache, get_cache, ttl_from_env
from services.miaoshou import MiaoshouClient, MiaoshouError
GLOBAL_SCOPE = 0
CATEGORY_CACHE_TTL_ENV = "AOHUANG_CATEGORY_CACHE_TTL"
CATEGORY_CACHE_TTL_DEFAULT = 300.0
CATEGORY_CACHE_MAX_ENTRIES = 64
_CACHE: TTLCache | None = None
def _cache() -> TTLCache:
    global _CACHE
    if _CACHE is None:
        _CACHE = get_cache("categories", max_entries=CATEGORY_CACHE_MAX_ENTRIES,
                           default_ttl=CATEGORY_CACHE_TTL_DEFAULT)
    return _CACHE
def cache_ttl() -> float:
    return ttl_from_env(CATEGORY_CACHE_TTL_ENV, CATEGORY_CACHE_TTL_DEFAULT)
def cache_prefix(site: str, account_id: int | None = None) -> str:
    scope = int(account_id) if account_id else GLOBAL_SCOPE
    return f"site:{(site or 'MY').upper()}:scope:{scope}:"
def invalidate(site: str = "", account_id: int | None = None) -> int:
    if not site:
        return _cache().clear()
    return _cache().invalidate(cache_prefix(site, account_id))
def flatten_tree(tree: Any, *, site: str = "MY", parent_cid: str | None = None,
                 prefix: list[str] | None = None, depth: int = 0,
                 account_id: int = GLOBAL_SCOPE, stamp: float | None = None,
                 sort_counter: list[int] | None = None
                 ) -> list[dict[str, Any]]:
    nodes: list[Any] = []
    if isinstance(tree, Mapping):
        nodes = list(tree.values())
    elif isinstance(tree, list):
        nodes = list(tree)
    rows: list[dict[str, Any]] = []
    if sort_counter is None:
        sort_counter = [0]
    current_sort = sort_counter[0]
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        cid = str(node.get("cid") or "").strip()
        if not cid:
            continue
        name = first_text(node.get("name"))
        name_cn = first_text(node.get("nameChinese"), node.get("nameCn"))
        label = name_cn or name or cid
        path = (prefix or []) + [label]
        children = node.get("children")
        child_rows = flatten_tree(children, site=site, parent_cid=cid, prefix=path,
                                 depth=depth + 1, account_id=account_id, stamp=stamp,
                                 sort_counter=sort_counter)
        is_leaf = not child_rows
        rows.append({
            "account_id": account_id,
            "cid": cid,
            "parent_cid": parent_cid,
            "site": site.upper(),
            "name": name,
            "name_cn": name_cn,
            "path": "/".join(path),
            "depth": depth,
            "is_leaf": bool(node.get("isLastLevel") == "1") or is_leaf,
            "sort": current_sort,
            "disabled": bool(node.get("disabled")) or str(node.get("disabled")) == "1",
            "aid": first_text(node.get("aid")) or None,
            "fid": first_text(node.get("fid")) or None,
            "synced_at": stamp or now_ts(),
        })
        rows.extend(child_rows)
        sort_counter[0] += 1
        current_sort = sort_counter[0]
    return rows
def sync_from_response(db: Session, response: Mapping[str, Any], *, site: str,
                       account_id: int | None = None) -> dict[str, Any]:
    data = (response or {}).get("data") or response or {}
    tree = data.get("cateTree") if isinstance(data, Mapping) else None
    if tree is None:
        tree = data.get("tree") or data.get("list")
    if tree in (None, {}, []):
        raise errors.upstream("妙手没有返回类目树", reason="cateTree_missing")
    scope = int(account_id) if account_id else GLOBAL_SCOPE
    site_code = (site or "MY").upper()
    stamp = now_ts()
    rows = flatten_tree(tree, site=site_code, account_id=scope, stamp=stamp)
    if not rows:
        raise errors.upstream("妙手返回的类目树为空", reason="cateTree_empty")
    report = validate_rows(rows, root_cid=_guess_root_cid(rows))
    if report["duplicateCidTotal"] or report["parentErrorTotal"]:
        raise errors.upstream(
            "妙手返回的类目树有问题，已放弃本次同步（避免写坏本地类目缓存）",
            reason="cateTree_invalid",
            duplicateCidTotal=report["duplicateCidTotal"],
            duplicateCids=report["duplicateCids"][:5],
            parentErrorTotal=report["parentErrorTotal"],
            parentErrors=report["parentErrors"][:5],
        )
    db.query(Category).filter(Category.account_id == scope,
                              Category.site == site_code).delete(synchronize_session=False)
    db.bulk_insert_mappings(Category, rows)
    db.flush()
    leaves = sum(1 for row in rows if row["is_leaf"])
    return {
        "site": site_code,
        "accountId": str(scope) if scope else None,
        "total": len(rows),
        "leaf": leaves,
        "syncedAt": stamp,
        "validate": report,
    }
def sync(db: Session, client: MiaoshouClient, *, site: str,
         account_id: int | None = None) -> dict[str, Any]:
    try:
        response = client.category_tree(site)
    except MiaoshouError as exc:
        raise map_upstream_error(exc) from None
    return sync_from_response(db, response, site=site, account_id=account_id)
def scope_rows(db: Session, site: str, account_id: int | None = None) -> tuple[list[Category], int]:
    site_code = (site or "MY").upper()
    scope = int(account_id) if account_id else GLOBAL_SCOPE
    rows = (db.query(Category)
            .filter(Category.account_id == scope, Category.site == site_code)
            .order_by(Category.sort.asc(), Category.id.asc()).all())
    if rows:
        return rows, scope
    rows = (db.query(Category)
            .filter(Category.account_id == GLOBAL_SCOPE, Category.site == site_code)
            .order_by(Category.sort.asc(), Category.id.asc()).all())
    return rows, GLOBAL_SCOPE if rows else scope
def build_tree(rows: list[Category], *, root_cid: str | None = None,
               depth: int = 2, leaf_only: bool = False) -> list[dict[str, Any]]:
    by_parent: dict[str | None, list[Category]] = {}
    by_cid: dict[str, Category] = {}
    for row in rows:
        by_cid[row.cid] = row
        by_parent.setdefault(row.parent_cid or None, []).append(row)
    if root_cid:
        root = by_cid.get(str(root_cid))
        if root is None:
            raise errors.not_found(f"类目 {root_cid} 不在当前类目树里",
                                   rootCid=str(root_cid))
        start = [root]
        base_level = max(0, int(root.depth))
    else:
        start = by_parent.get(None, [])
        base_level = 0
    def node_of(row: Category, level: int) -> dict[str, Any]:
        children: list[dict[str, Any]] = []
        if level < depth:
            for child in by_parent.get(row.cid, []):
                if leaf_only and not child.is_leaf:
                    deeper = node_of(child, level + 1)
                    children.extend(deeper.get("children") or [])
                    continue
                children.append(node_of(child, level + 1))
        return {
            "cid": row.cid,
            "parentCid": row.parent_cid or None,
            "name": row.name,
            "nameZh": row.name_cn,
            "path": row.path,
            "depth": row.depth,
            "isLeaf": bool(row.is_leaf),
            "disabled": bool(row.disabled),
            "aid": row.aid or None,
            "fid": row.fid or None,
            "children": children,
        }
    result = [node_of(row, base_level) for row in start]
    if leaf_only:
        result = _flatten_leaves(result)
    return result
def _flatten_leaves(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    leaves: list[dict[str, Any]] = []
    for node in nodes:
        if node["isLeaf"] or not node["children"]:
            leaves.append({**node, "children": []})
        else:
            leaves.extend(_flatten_leaves(node["children"]))
    return leaves
def find_by_cid(db: Session, cid: str, *, site: str = "",
                account_id: int | None = None) -> Category | None:
    query = db.query(Category).filter(Category.cid == str(cid))
    if site:
        query = query.filter(Category.site == site.upper())
    if account_id:
        scoped = query.filter(Category.account_id == int(account_id)).first()
        if scoped is not None:
            return scoped
    return query.order_by(Category.account_id.asc().nullsfirst()).first()
def path_of(db: Session, cid: str, *, site: str = "",
            account_id: int | None = None) -> str:
    row = find_by_cid(db, cid, site=site, account_id=account_id)
    return row.path if row is not None else ""
def label_of(db: Session, cid: str, *, site: str = "",
             account_id: int | None = None) -> str:
    row = find_by_cid(db, cid, site=site, account_id=account_id)
    if row is None:
        return ""
    return row.name_cn or row.name or row.cid
def resolve(db: Session, cid: Any, *, site: str = "", account_id: int | None = None
            ) -> tuple[Category | None, bool]:
    text = str(cid or "").strip()
    if not text:
        return None, False
    row = find_by_cid(db, text, site=site, account_id=account_id)
    if row is None:
        return None, True
    stale = (now_ts() - float(row.synced_at or 0)) > CATEGORY_STALE_SECONDS
    return row, stale
def _guess_root_cid(rows: list[dict[str, Any]]) -> str:
    depths = [int(row.get("depth") or 0) for row in rows]
    if not depths:
        return ""
    shallowest = min(depths)
    for row in rows:
        if int(row.get("depth") or 0) == shallowest:
            return str(row.get("cid") or "")
    return ""
def validate_rows(rows: list[dict[str, Any]], *, root_cid: str = ""
                  ) -> dict[str, Any]:
    by_cid: dict[str, dict[str, Any]] = {}
    duplicates: list[str] = []
    for row in rows:
        cid = str(row.get("cid") or "")
        if not cid:
            continue
        if cid in by_cid:
            duplicates.append(cid)
        by_cid[cid] = row
    root = str(root_cid or "")
    parent_errors: list[str] = []
    for cid, row in by_cid.items():
        parent = row.get("parent_cid")
        if cid == root:
            if parent not in (None, "", 0, "0"):
                parent_errors.append(f"根节点 {cid} 带了父节点 {parent}")
        elif parent in (None, "", 0, "0"):
            continue
        elif str(parent) not in by_cid:
            parent_errors.append(f"{cid} 的父节点 {parent} 不存在")
    missing_root = bool(root) and root not in by_cid
    return {
        "total": len(rows),
        "uniqueCid": len(by_cid),
        "leafTotal": sum(1 for row in rows if row.get("is_leaf")),
        "disabledTotal": sum(1 for row in rows if row.get("disabled")),
        "duplicateCids": duplicates[:20],
        "duplicateCidTotal": len(duplicates),
        "parentErrors": parent_errors[:20],
        "parentErrorTotal": len(parent_errors),
        "missingRoot": missing_root,
        "ok": not duplicates and not parent_errors and not missing_root,
    }
def counts(db: Session, site: str = "", account_id: int | None = None) -> dict[str, Any]:
    rows, scope = scope_rows(db, site or "MY", account_id)
    synced = max((row.synced_at or 0) for row in rows) if rows else None
    return {
        "total": len(rows),
        "leaf": sum(1 for row in rows if row.is_leaf),
        "disabledTotal": sum(1 for row in rows if row.disabled),
        "uniqueCid": len({row.cid for row in rows}),
        "cached": bool(rows),
        "scope": scope,
        "syncedAt": synced,
    }
CATEGORY_RULES = (
    (("暴走鞋", "轮滑鞋", "溜冰鞋", "滑冰", "滚轴", "旱冰", "heelys",
      "kasut roda", "roller", "skate"),
     ("轮滑鞋与溜冰鞋", "Kasut Roda & Ais")),
    (("洞洞鞋", "果冻鞋", "沙滩鞋", "凉鞋", "凉拖", "拖鞋", "人字拖",
      "家居拖", "slipper", "sandal", "selipar", "clog"),
     ("运动拖鞋", "Sandal Sukan")),
    (("雨鞋", "雨靴", "溯溪", "涉水", "防水靴", "kasut air"),
     ("溯溪鞋", "Kasut air")),
    (("雪地靴", "雪地鞋", "雪靴", "salji"),
     ("雪地行走用品", "Berkasut Salji")),
    (("跑步鞋", "跑鞋", "慢跑", "running", "kasut larian", "jogging", "lari"),
     ("跑步鞋", "Kasut Lari")),
    (("帆布鞋", "板鞋", "布鞋", "canvas", "kanvas", "papan selaju"),
     ("运动板鞋", "Kasut Papan Selaju")),
    (("篮球鞋", "篮球", "basketball", "bola keranjang"),
     ("篮球鞋", "Kasut Bola Keranjang")),
    (("足球鞋", "足球", "football", "soccer", "bola sepak"),
     ("足球鞋", "But Bola Sepak")),
    (("五人足球", "室内足球", "futsal"),
     ("五人足球鞋", "Kasut Futsal")),
    (("网球鞋", "网球", "tennis"),
     ("网球鞋", "Kasut Tenis")),
    (("羽毛球鞋", "羽毛球", "badminton"),
     ("羽毛球鞋", "Kasut Badminton")),
    (("排球鞋", "排球", "bola tampar"),
     ("排球鞋", "Kasut Bola Tampar")),
    (("棒球鞋", "棒球", "besbol"),
     ("棒球鞋", "Kasut Besbol")),
    (("高尔夫", "golf"),
     ("高尔夫球鞋", "Kasut Golf")),
    (("舞鞋", "舞蹈鞋", "芭蕾", "menari", "dance"),
     ("舞鞋", "Kasut Menari")),
    (("骑行鞋", "自行车鞋", "berbasikal", "cycling"),
     ("骑行鞋", "Kasut Berbasikal")),
    (("登山鞋", "徒步鞋", "登山靴", "马丁靴", "工装靴", "靴", "hiking",
      "mendaki", "boot"),
     ("登山鞋", "Kasut Mendaki")),
    (("健走鞋", "健步鞋", "walking", "berjalan"),
     ("健走鞋", "Kasut Berjalan")),
    (("训练鞋", "健身鞋", "training", "gym"),
     ("训练鞋与健身鞋", "Kasut Training & Gim")),
    (("儿童运动鞋", "童鞋", "kanak-kanak"),
     ("儿童运动鞋", "Kasut Sukan Kanak-kanak")),
    (("运动鞋", "休闲鞋", "波鞋", "球鞋", "sneaker", "kasut sukan",
      "男鞋", "女鞋", "鞋", "shoe", "kasut"),
     ("跑步鞋", "Kasut Lari")),
)
CATEGORY_KEYWORDS = tuple(word for words, _names in CATEGORY_RULES for word in words)
CATEGORY_FALLBACK_NAMES = tuple(
    dict.fromkeys(name for _words, names in CATEGORY_RULES for name in names))
MANUAL_CATEGORY_MESSAGE = (
    "该商品还没有选类目，妙手的 AI 也匹配不出来。"
    "请在妙手给这件商品手动选好类目后再处理；"
    "没选类目时颜色、尺码、重量都不会正常显示"
)
NOT_UNIQUE_MESSAGE = "AI 类目匹配未返回唯一类目，请在妙手页面选择后再保存"
def _fold(value: Any) -> str:
    return str(value or "").strip().casefold()
def _iter_mappings(value: Any):
    if isinstance(value, Mapping):
        yield value
        for nested in value.values():
            yield from _iter_mappings(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _iter_mappings(nested)
def extract_category_id(response: Mapping[str, Any]) -> str:
    data = (response or {}).get("data", response) or {}
    found: list[str] = []
    for mapping in _iter_mappings(data):
        for key in ("cid", "categoryId", "category_id", "targetCid"):
            value = mapping.get(key)
            if value not in (None, "", 0, "0"):
                found.append(str(value))
    unique = list(dict.fromkeys(found))
    if len(unique) != 1:
        raise errors.AppError(
            errors.UNPROCESSABLE, NOT_UNIQUE_MESSAGE, status=422,
            details={"candidateCids": unique[:20], "candidateCount": len(unique)})
    return unique[0]
def name_index(db: Session, account_id: int | None = None, *,
               site: str = "") -> dict[str, list[str]]:
    query = db.query(Category)
    if site:
        query = query.filter(Category.site == site.upper())
    if account_id:
        scope = int(account_id)
        own = query.filter(Category.account_id == scope).count()
        if own == 0:
            pass
        else:
            query = query.filter(Category.account_id == scope)
    index: dict[str, list[str]] = {}
    for row in query.all():
        if not row.is_leaf or row.disabled:
            continue
        cid = str(row.cid or "")
        if not cid:
            continue
        for label in (row.name_cn, row.name):
            folded = _fold(label)
            if folded:
                bucket = index.setdefault(folded, [])
                if cid not in bucket:
                    bucket.append(cid)
    return index
def fallback_by_keyword(db: Session, text: Any, *, account_id: int | None = None,
                        site: str = "") -> str:
    title = _fold(text)
    if not title:
        raise errors.AppError(
            errors.UNPROCESSABLE, "商品标题为空，无法匹配类目",
            status=422, details={})
    tried: list[str] = []
    blocked: list[str] = []
    index = name_index(db, account_id, site=site)
    for words, names in CATEGORY_RULES:
        if not any(_fold(word) in title for word in words):
            continue
        matches: list[str] = []
        for name in names:
            for cid in index.get(_fold(name), []):
                if cid not in matches:
                    matches.append(cid)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            blocked.append(
                f"{words[0]}→{len(matches)}个候选({','.join(matches[:4])})")
        tried.append(words[0])
    if not tried:
        raise errors.AppError(
            errors.UNPROCESSABLE,
            "AI 类目匹配失败，且标题未命中任何已确认的本地类目规则",
            status=422, details={"keywords": list(CATEGORY_KEYWORDS)[:20]})
    raise errors.AppError(
        errors.UNPROCESSABLE,
        f"类目树中未找到唯一的末级类目（尝试过 {','.join(tried)}"
        + (f"；不唯一：{'; '.join(blocked)}" if blocked else "") + "）",
        status=422,
        details={"tried": tried, "blocked": blocked,
                 "candidateCount": sum(int(part.split("→")[1].split("个")[0])
                                       for part in blocked) if blocked else 0})
def resolve_category(db: Session, *, client: Any, detail_id: Any, shop_id: Any,
                     info: Mapping[str, Any], account_id: int | None = None,
                     site: str = "") -> dict[str, Any]:
    current = str((info or {}).get("cid") or "").strip()
    if current:
        row = find_by_cid(db, current, site=site, account_id=account_id)
        return {
            "cid": current,
            "source": "existing",
            "message": "",
            "name": (row.name if row is not None else "") or "",
            "nameChinese": (row.name_cn if row is not None else "") or "",
        }
    ai_error = ""
    ambiguous: list[str] = []
    ai_cid = ""
    if client is not None:
        try:
            ai_cid = extract_category_id(client.match_category(detail_id, [int(shop_id)]))
        except errors.AppError as exc:
            ai_error = str(exc)
            ambiguous = [str(c) for c in
                         ((getattr(exc, "details", None) or {}).get("candidateCids") or [])]
        except Exception as exc:  # noqa: BLE001 - 上游任何失败都要能落下一档
            ai_error = str(exc)
        if ai_cid:
            row = find_by_cid(db, ai_cid, site=site, account_id=account_id)
            return {
                "cid": ai_cid,
                "source": "ai",
                "message": "",
                "name": (row.name if row is not None else "") or "",
                "nameChinese": (row.name_cn if row is not None else "") or "",
            }
    title = _fold((info or {}).get("title"))
    library_error = ""
    if title:
        index = name_index(db, account_id, site=site)
        hits: list[str] = []
        for name, cids in index.items():
            if len(name) >= 2 and name in title:
                for cid in cids:
                    if cid not in hits:
                        hits.append(cid)
        if len(hits) == 1:
            cid = hits[0]
            row = find_by_cid(db, cid, site=site, account_id=account_id)
            return {
                "cid": cid,
                "source": "library",
                "message": "",
                "name": (row.name if row is not None else "") or "",
                "nameChinese": (row.name_cn if row is not None else "") or "",
            }
        library_error = (f"本地类目库命中 {len(hits)} 个末级类目"
                         if hits else "本地类目库里没有与标题匹配的末级类目")
    try:
        cid = fallback_by_keyword(db, title, account_id=account_id, site=site)
    except errors.AppError as exc:
        reason = " / ".join(item for item in (ai_error, library_error, str(exc)) if item)
        if ambiguous:
            reason = f"AI 候选不唯一：{','.join(ambiguous[:10])}；{reason}"
        return {
            "cid": "",
            "source": "",
            "message": MANUAL_CATEGORY_MESSAGE,
            "reason": reason,
        }
    row = find_by_cid(db, cid, site=site, account_id=account_id)
    return {
        "cid": cid,
        "source": "keyword",
        "message": "",
        "name": (row.name if row is not None else "") or "",
        "nameChinese": (row.name_cn if row is not None else "") or "",
    }
_MANDATORY_FLAGS = ("isMandatory", "required", "isRequired")
def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return _fold(value) in {"1", "true", "yes", "y", "t"}
def _attr_name(attr: Mapping[str, Any]) -> str:
    for key in ("name", "attrName", "attributeName", "attributeNameAlias", "attrId"):
        text = str(attr.get(key) or "").strip()
        if text:
            return text
    return ""
def extract_requirements(meta: Any) -> dict[str, Any]:
    data = (meta or {}).get("data", meta) if isinstance(meta, Mapping) else meta
    if not isinstance(data, Mapping):
        return {"packageDimensionRequired": False, "requiredAttributes": []}
    body = data.get("categoryMetadata") or data.get("metadata") or data
    if not isinstance(body, Mapping):
        return {"packageDimensionRequired": False, "requiredAttributes": []}
    config = body.get("categoryConfig") or {}
    if not isinstance(config, Mapping):
        config = {}
    if "packageDimensionIsRequired" in config:
        package_required = _truthy(config.get("packageDimensionIsRequired"))
    else:
        package_required = _truthy(body.get("packageDimensionIsRequired"))
    sale = body.get("categorySaleAttrList") or body.get("saleAttributeList") or []
    product = body.get("categoryProductAttrList") or body.get("productAttributeList") or []
    names: list[str] = []
    for attr in [*(sale if isinstance(sale, list) else []),
                 *(product if isinstance(product, list) else [])]:
        if not isinstance(attr, Mapping):
            continue
        if not any(_truthy(attr.get(flag)) for flag in _MANDATORY_FLAGS):
            continue
        label = _attr_name(attr)
        if label and label not in names:
            names.append(label)
    return {
        "packageDimensionRequired": package_required,
        "requiredAttributes": names,
    }
_PACKAGE_KEYS = ("packageLength", "packageWidth", "packageHeight")
def _filled_names(payload: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    for key in ("productAttributes", "productAttributeList"):
        for attr in (payload.get(key) or []):
            if isinstance(attr, Mapping):
                label = _attr_name(attr)
                if label:
                    names.add(_fold(label))
    for prop in (payload.get("skuPropertyList") or []):
        if isinstance(prop, Mapping):
            label = _attr_name(prop)
            if label:
                names.add(_fold(label))
    return names
def validate_requirements(info: Mapping[str, Any], requirements: Any) -> list[str]:
    req = requirements
    if not isinstance(req, Mapping) or "requiredAttributes" not in req:
        req = extract_requirements(req)
    issues: list[str] = []
    payload = info or {}
    if (req.get("packageDimensionRequired")
            and any(_ci_value(payload, key) in (None, "") for key in _PACKAGE_KEYS)):
        issues.append("类目要求包裹长宽高，当前商品未填完整")
    filled = _filled_names(payload)
    missing: list[str] = []
    for label in (req.get("requiredAttributes") or []):
        text = str(label or "").strip()
        if text and _fold(text) not in filled and text not in missing:
            missing.append(text)
    if missing:
        issues.append("类目必填属性未填：" + "、".join(missing))
    return issues
def _ci_value(payload: Mapping[str, Any], key: str) -> Any:
    if key in payload:
        return payload.get(key)
    lowered = key.casefold()
    for name, value in payload.items():
        if str(name).casefold() == lowered:
            return value
    return None
