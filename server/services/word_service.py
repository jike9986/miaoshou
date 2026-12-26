from __future__ import annotations
import logging
import math
import re
import threading
import time
import unicodedata
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlparse
from sqlalchemy.orm import Session
from core import errors
from core.constants import WORD_LIMIT
from core.utils import clean_text, now_ts
from models.violation_word import ViolationWord
logger = logging.getLogger(__name__)
ACTIONS = ("remove",)
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
IMPORT_LIMIT = 500
LINE_SPLIT = re.compile(r"\r\n|\r|\n")
WORD_SPLIT = re.compile(r"[,，、;；\t]")
_building_count = 0
_building_since = 0.0
_building_lock = threading.Lock()
BUILDING_STALE_SECONDS = 30 * 60
SEED_WORDS = (
    "最好", "最佳", "最优", "最强", "最高", "最低", "最便宜", "最先进",
    "最高级", "国家级", "世界级", "顶级", "顶尖", "极致", "唯一", "第一品牌",
    "销量第一", "排名第一", "全国第一", "全球第一", "绝对", "100%",
    "独一无二", "史无前例", "前所未有", "万能", "永久", "终身",
    "免邮", "包邮", "全网最低价", "最低价", "史上最低", "亏本甩卖", "赔本",
    "零利润", "骨折价", "白菜价", "跳楼价", "清仓", "清仓大甩卖", "限时特价",
    "秒杀", "抢购", "限时抢购", "倒计时", "仅此一天", "最后一天", "今日特价",
    "买一送一", "买就送", "免费送", "0元购", "一元购", "返现", "好评返现",
    "刷单", "刷好评", "返红包", "加微信领红包",
    "厂家直销", "工厂直销", "源头工厂", "工厂直供", "厂家直供", "一件代发",
    "招商加盟", "招收代理", "诚招代理", "招代理", "代理加盟", "批发",
    "批发价", "量大从优", "起批量", "来图定制", "来样定制", "支持定制",
    "OEM", "ODM", "代加工", "贴牌",
    "治疗", "治愈", "疗效", "根治", "药效", "医用", "处方", "抗癌",
    "降血压", "降血糖", "减肥特效", "瘦身特效", "无副作用", "纯天然无害",
    "包治百病", "神效", "特效药",
    "正品保证", "假一赔十", "假一罚十", "官方认证", "权威认证", "国家免检",
    "质量免检", "CCTV", "央视上榜", "品牌授权", "专柜正品", "原单", "尾单",
    "外贸原单", "海关罚没",
    "Nike", "Adidas", "Puma", "Under Armour", "New Balance", "Skechers",
    "Chanel", "Gucci", "Louis Vuitton", "Hermes", "Dior", "Prada", "Burberry",
    "Rolex", "Apple", "Samsung", "Disney", "Hello Kitty", "Marvel", "Pokemon",
    "wholesale", "drop shipping", "dropshipping", "free shipping", "best price",
    "cheapest", "100% original", "top quality", "high quality guaranteed",
    "no.1", "number one", "best seller", "factory direct", "OEM available",
    "MOQ", "sample order", "bulk order", "contact us on whatsapp",
    "微信", "加微信", "微信号", "QQ", "加QQ", "电话", "手机号", "WhatsApp",
    "whatsapp", "Telegram", "LINE", "扫码", "扫一扫", "二维码", "私聊",
    "站外", "线下交易", "转账", "支付宝",
    "跨境", "跨境专供", "跨境款", "外贸", "外贸款", "出口", "出口单",
    "内销", "韩式", "韩版", "韩国", "韩国版", "日式", "日版", "日本版",
    "欧美", "欧美风", "英伦", "英伦风", "ins风", "ins风格", "ins款",
    "网红同款", "网红款", "抖音同款", "快手同款", "小红书同款", "拼多多同款",
    "淘宝同款", "爆款同款", "直播同款",
    "法式", "法国", "意式", "意大利", "德式", "德国", "美式", "美国",
    "英式", "英国", "泰式", "泰国", "越式", "越南", "西班牙", "葡萄牙",
    "荷兰", "瑞典", "瑞士", "北欧", "地中海", "法式复古", "美式复古",
    "cross-border", "cross border", "crossboard", "foreign trade",
    "gaya british", "gaya inggeris", "gaya eropah", "gaya amerika",
    "gaya korea", "gaya jepun", "versi korea", "versi jepun",
    "gaya perancis", "gaya itali", "gaya jerman", "gaya sepanyol",
    "gaya thai", "gaya vietnam", "gaya nordic", "gaya skandinavia",
    "korean style", "korea style", "korean version", "korea version",
    "japanese style", "japan style", "instagram style", "ins style",
    "ins fashion", "european style", "american style", "british style",
    "french style", "italian style", "german style", "spanish style",
    "thai style", "vietnamese style", "nordic style", "scandinavian style",
    "english style", "export only", "domestic sales",
    "yang popular",
    "ins", "instagram", "korean", "japanese", "european", "american", "british",
    "overseas", "japan", "rentas sempadan", "merentas sempadan",
    "perancis", "itali", "jerman", "sepanyol", "skandinavia",
    "french", "italian", "german", "spanish", "vietnamese", "nordic",
    "kilang", "harga kilang", "keluaran kilang", "terus dari kilang",
    "borong", "stok borong", "jualan borong", "jualan terus",
    "dijual secara borong",
    "淘宝", "淘宝网", "天猫", "taobao", "tmall",
)
_REGION_NAMES = (
    "korea", "korean", "jepun", "japan", "japanese",
    "perancis", "french", "itali", "italian",
    "jerman", "german", "sepanyol", "spanish",
    "british", "inggeris", "english",
    "amerika", "american", "eropah", "european",
    "thai", "vietnam", "vietnamese", "nordic", "skandinavia",
    "arab", "afrika", "african",
)
_STYLE_LEADS = ("gaya", "bergaya", "rekaan", "versi", "corak", "fesyen")
_STYLE_TAILS = ("style", "version", "design", "fashion", "type")
def _style_combinations() -> tuple[str, ...]:
    out: list[str] = []
    for lead in _STYLE_LEADS:
        for region in _REGION_NAMES:
            out.append(f"{lead} {region}")
    for region in _REGION_NAMES:
        for tail in _STYLE_TAILS:
            out.append(f"{region} {tail}")
    return tuple(dict.fromkeys(out))
SEED_WORDS = SEED_WORDS + _style_combinations() + _REGION_NAMES
def normalize(word: Any) -> str:
    return clean_text(word, 64).casefold()
def mark_building(value: bool) -> None:
    global _building_count, _building_since
    with _building_lock:
        if value:
            if _building_count <= 0:
                _building_since = time.monotonic()
            _building_count += 1
        else:
            _building_count = max(0, _building_count - 1)
            if _building_count == 0:
                _building_since = 0.0
def is_building() -> bool:
    global _building_count, _building_since
    with _building_lock:
        if _building_count <= 0:
            return False
        if _building_since and (time.monotonic() - _building_since) > BUILDING_STALE_SECONDS:
            logger.warning("批次运行标志超龄 %ss 未归零，按空闲处理（进程可能被强杀）",
                           BUILDING_STALE_SECONDS)
            _building_count = 0
            _building_since = 0.0
            return False
        return True
def reset_building() -> None:
    global _building_count, _building_since
    with _building_lock:
        _building_count = 0
        _building_since = 0.0
def require_idle() -> None:
    if is_building():
        raise errors.busy("批次运行中，暂不能修改词库，请等本轮结束")
def _validate_word(word: Any) -> tuple[str, str]:
    text = clean_text(word, 64)
    if not text:
        raise errors.validation("词不能为空", field="word")
    if len(text) > 64:
        raise errors.validation("词不能超过 64 个字符", field="word", value=len(text))
    if CONTROL.search(str(word or "")):
        raise errors.validation("词不能包含控制字符", field="word")
    return text, text.casefold()
def _counts(db: Session) -> dict[str, Any]:
    remove = db.query(ViolationWord).count()
    return {"remove": remove, "review": 0, "limit": WORD_LIMIT,
            "remaining": max(0, WORD_LIMIT - remove)}
def serialize(row: ViolationWord) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "word": row.word,
        "normalized": row.normalized,
        "action": "remove",
        "source": row.source,
        "siteScope": row.site_scope,
        "sourceUrl": row.source_url,
        "ruleVersion": row.rule_version,
        "enabled": bool(row.enabled),
        "createdAt": row.created_at,
    }
def list_words(db: Session, *, action: str | None = None, q: str | None = None,
               page: int = 1, page_size: int = 200) -> dict[str, Any]:
    if action is not None and action not in ACTIONS:
        raise errors.validation("action 只能是 remove", field="action", value=action)
    if page < 1:
        raise errors.validation("页码必须不小于 1", field="page", value=page)
    if not 1 <= page_size <= 500:
        raise errors.validation("每页数量必须在 1 到 500 之间", field="pageSize", value=page_size)
    query = db.query(ViolationWord)
    if action == "remove":
        query = query.filter(ViolationWord.action.in_(("remove", "review")))
    if q:
        query = query.filter(ViolationWord.word.ilike(f"%{str(q).strip()}%"))
    total = query.count()
    rows = (query.order_by(ViolationWord.id.asc())
            .offset((page - 1) * page_size).limit(page_size).all())
    return {
        "items": [serialize(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
        "hasMore": page * page_size < total,
        "counts": _counts(db),
    }
def export_words(db: Session) -> dict[str, Any]:
    rows = db.query(ViolationWord).order_by(ViolationWord.id.asc()).all()
    return {
        "format": "aohuang.violation-words",
        "version": 1,
        "items": [
            {
                "word": row.word,
                "action": row.action,
                "source": row.source,
                "siteScope": row.site_scope,
                "sourceUrl": row.source_url,
                "ruleVersion": row.rule_version,
                "enabled": bool(row.enabled),
                "createdAt": row.created_at,
            }
            for row in rows
        ],
    }
def _exists(db: Session, normalized: str) -> ViolationWord | None:
    return db.query(ViolationWord).filter(ViolationWord.normalized == normalized).one_or_none()
def _check_limit(db: Session, adding: int, action: str) -> None:
    if action != "remove":
        return
    current = db.query(ViolationWord).filter(ViolationWord.action == "remove").count()
    if current + adding > WORD_LIMIT:
        raise errors.AppError(
            errors.WORD_LIMIT_EXCEEDED,
            f"删除类词条已达上限 {WORD_LIMIT} 条（当前 {current} 条，本次要加 {adding} 条）",
            status=422,
            details={"limit": WORD_LIMIT, "current": current, "adding": adding},
        )
def _provenance(site_scope: Any = None, source_url: Any = None,
                rule_version: Any = None) -> tuple[str | None, str | None, str | None]:
    from core.constants import SITE_LANGUAGES
    site = str(site_scope or "").strip().upper() or None
    if site and site not in SITE_LANGUAGES:
        raise errors.validation("站点必须是当前支持的目标站点", field="siteScope", value=site)
    url = str(source_url or "").strip() or None
    parsed_url = urlparse(url) if url else None
    if url and (len(url) > 512 or parsed_url.scheme != "https"
                or not parsed_url.hostname or any(char.isspace() for char in url)):
        raise errors.validation("规则出处必须是有效的 HTTPS 链接", field="sourceUrl")
    version = str(rule_version or "").strip() or None
    if version and len(version) > 64:
        raise errors.validation("规则版本不能超过 64 个字符", field="ruleVersion")
    return site, url, version
def add(db: Session, word: Any, *, action: str = "remove", source: str = "manual",
        site_scope: Any = None, source_url: Any = None,
        rule_version: Any = None
        ) -> dict[str, Any]:
    if action not in ACTIONS:
        raise errors.validation("category 只能是 remove", field="category", value=action)
    text, normalized = _validate_word(word)
    existing = _exists(db, normalized)
    if existing is not None:
        if existing.action != action:
            raise errors.AppError(
                errors.WORD_CONFLICT,
                f"「{text}」已存在于「{'删除' if existing.action == 'remove' else '复核'}」分类",
                status=409,
                details={"existing": existing.action, "word": text},
            )
        raise errors.AppError(errors.DUPLICATE_WORD, f"「{text}」已在词库里",
                              status=409, details={"existing": existing.action})
    _check_limit(db, 1, action)
    site, url, version = _provenance(site_scope, source_url, rule_version)
    row = ViolationWord(word=text, normalized=normalized, action=action,
                        source=source, site_scope=site, source_url=url,
                        rule_version=version, enabled=True, created_at=now_ts())
    db.add(row)
    db.flush()
    return {"word": serialize(row), "counts": _counts(db)}
def remove(db: Session, word: Any) -> dict[str, Any]:
    text, normalized = _validate_word(word)
    row = _exists(db, normalized)
    if row is None:
        raise errors.not_found(f"词库里没有「{text}」", word=text)
    payload = serialize(row)
    db.delete(row)
    db.flush()
    return {"removed": payload, "counts": _counts(db)}
def remove_many(db: Session, words: Iterable[Any]) -> dict[str, Any]:
    removed = 0
    missing: list[str] = []
    for word in words:
        try:
            text, normalized = _validate_word(word)
        except errors.AppError:
            continue
        row = _exists(db, normalized)
        if row is None:
            missing.append(text)
            continue
        db.delete(row)
        removed += 1
    db.flush()
    return {"removed": removed, "missing": missing, "counts": _counts(db)}
def split_text(value: Any) -> list[str]:
    words: list[str] = []
    for line in LINE_SPLIT.split(str(value or "")):
        code = line.split("#", 1)[0]
        for piece in WORD_SPLIT.split(code):
            piece = piece.strip()
            if piece:
                words.append(piece)
    return words
def normalize_input(words: Any) -> tuple[list[Any], bool, list[str]]:
    if isinstance(words, str):
        candidates: list[Any] = split_text(words)
        textual = True
    elif isinstance(words, (list, tuple)):
        candidates = list(words)
        textual = False
    else:
        raise errors.validation("words 必须是数组或纯文本", field="words")
    usable: list[Any] = []
    dropped: list[str] = []
    for word in candidates:
        text = word if isinstance(word, str) else ""
        if not text.strip():
            dropped.append(str(word or ""))
            continue
        if len(text.strip()) > 64:
            dropped.append(text.strip())
            continue
        usable.append(word)
    return usable, textual, dropped
def import_words(db: Session, words: Any, *, action: str = "remove",
                 mode: str = "append", site_scope: Any = None,
                 source_url: Any = None, rule_version: Any = None) -> dict[str, Any]:
    if action not in ACTIONS:
        raise errors.validation("category 只能是 remove", field="category", value=action)
    if mode not in ("append", "replace"):
        raise errors.validation("mode 只能是 append / replace", field="mode", value=mode)
    require_idle()
    default_provenance = _provenance(site_scope, source_url, rule_version)
    if isinstance(words, dict):
        items = words.get("items")
        if (words.get("format") != "aohuang.violation-words"
                or words.get("version") != 1 or not isinstance(items, list)):
            raise errors.validation("JSON 词库备份格式无效或版本不受支持", field="words")
        if len(items) > WORD_LIMIT:
            raise errors.validation("JSON 词库备份超过词库容量上限", field="words")
        restored: list[tuple[str, str, str, bool, float, str | None, str | None, str | None]] = []
        seen: set[str] = set()
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise errors.validation("JSON 备份词条格式无效", field=f"words.items.{index}")
            text, normalized = _validate_word(item.get("word"))
            if normalized in seen:
                raise errors.validation("JSON 备份包含重复词条", field=f"words.items.{index}.word")
            seen.add(normalized)
            item_action = item.get("action")
            if item_action not in ("remove", "review"):
                raise errors.validation(
                    "JSON 备份词条 action 无效",
                    field=f"words.items.{index}.action",
                )
            source = item.get("source")
            if not isinstance(source, str) or len(source) > 16:
                raise errors.validation(
                    "JSON 备份词条 source 无效",
                    field=f"words.items.{index}.source",
                )
            provenance = _provenance(item.get("siteScope"), item.get("sourceUrl"),
                                     item.get("ruleVersion"))
            enabled = item.get("enabled")
            if not isinstance(enabled, bool):
                raise errors.validation("JSON 备份词条 enabled 必须是布尔值",
                                        field=f"words.items.{index}.enabled")
            created_at = item.get("createdAt")
            if (isinstance(created_at, bool) or not isinstance(created_at, (int, float))
                    or not math.isfinite(created_at)):
                raise errors.validation("JSON 备份词条 createdAt 无效",
                                        field=f"words.items.{index}.createdAt")
            restored.append((text, normalized, source, enabled, float(created_at),
                             *provenance))
        if mode == "replace":
            db.query(ViolationWord).delete(synchronize_session=False)
            db.flush()
        existing = {row.normalized for row in db.query(ViolationWord).all()}
        fresh = [item for item in restored if item[1] not in existing]
        skipped = [item[0] for item in restored if item[1] in existing]
        if len(existing) + len(fresh) > WORD_LIMIT:
            raise errors.AppError(
                errors.WORD_LIMIT_EXCEEDED,
                f"删除类词条已达上限 {WORD_LIMIT} 条",
                status=422,
                details={"limit": WORD_LIMIT, "current": len(existing),
                         "adding": len(fresh)},
            )
        for text, normalized, source, enabled, created_at, site, url, version in fresh:
            db.add(ViolationWord(
                word=text, normalized=normalized,
                action="remove", source=source, enabled=enabled,
                site_scope=site, source_url=url, rule_version=version,
                created_at=created_at,
            ))
        db.flush()
        return {
            "added": len(fresh), "skipped": skipped,
            "skippedCount": len(skipped), "truncated": False,
            "processed": len(restored), "limit": WORD_LIMIT,
            "textual": False, "counts": _counts(db),
        }
    usable, textual, dropped = normalize_input(words)
    skipped: list[str] = list(dropped)
    truncated = False
    processed = len(usable)
    if processed > IMPORT_LIMIT:
        truncated = True
        processed = IMPORT_LIMIT
        skipped.extend(str(word) for word in usable[IMPORT_LIMIT:])
        usable = usable[:IMPORT_LIMIT]
        if not usable:
            raise errors.validation("没有可导入的有效词", field="words")
    cleaned: list[tuple[str, str]] = []
    for word in usable:
        try:
            cleaned.append(_validate_word(word))
        except errors.AppError:
            if isinstance(word, str) and word.strip():
                skipped.append(word.strip())
            continue
    unique: dict[str, str] = {}
    for text, normalized in cleaned:
        if normalized in unique:
            skipped.append(text)
            continue
        unique[normalized] = text
    if not unique:
        raise errors.validation("没有可导入的有效词", field="words")
    if mode == "replace":
        db.query(ViolationWord).delete(synchronize_session=False)
        db.flush()
    existing = {row.normalized for row in db.query(ViolationWord).all()}
    fresh: dict[str, str] = {}
    for normalized, text in unique.items():
        if normalized in existing:
            skipped.append(text)
            continue
        fresh[normalized] = text
    if action == "remove":
        current = db.query(ViolationWord).count()
        remaining = max(0, WORD_LIMIT - current)
        if len(fresh) > remaining:
            truncated = True
            overflow = list(fresh.items())[remaining:]
            for _normalized, text in overflow:
                skipped.append(text)
            fresh = dict(list(fresh.items())[:remaining])
            if not fresh:
                raise errors.AppError(
                    errors.WORD_LIMIT_EXCEEDED,
                    f"删除类词条已达上限 {WORD_LIMIT} 条，本次没有可导入的词",
                    status=422,
                    details={"limit": WORD_LIMIT, "current": current,
                             "skipped": len(skipped)},
                )
    for normalized, text in fresh.items():
        db.add(ViolationWord(word=text, normalized=normalized, action=action,
                             source="import", site_scope=default_provenance[0],
                             source_url=default_provenance[1],
                             rule_version=default_provenance[2],
                             enabled=True, created_at=now_ts()))
    db.flush()
    return {
        "added": len(fresh),
        "skipped": skipped,
        "skippedCount": len(skipped),
        "truncated": truncated,
        "processed": processed,
        "limit": IMPORT_LIMIT,
        "textual": textual,
        "counts": _counts(db),
    }
def clear(db: Session, *, action: str = "remove", confirm: bool = False) -> dict[str, Any]:
    if confirm is not True:
        raise errors.AppError(errors.CONFIRM_REQUIRED,
                              "清空词库需要 confirm: true", status=400)
    require_idle()
    removed = db.query(ViolationWord).delete(synchronize_session=False)
    db.flush()
    return {"removed": int(removed or 0), "counts": _counts(db)}
def set_enabled(db: Session, word: Any = None, *, enabled: bool,
                words: Iterable[Any] | None = None) -> dict[str, Any]:
    require_idle()
    targets: list[str] = []
    if words:
        for item in words:
            try:
                _text, normalized = _validate_word(item)
            except errors.AppError:
                continue
            targets.append(normalized)
    elif word not in (None, ""):
        try:
            _text, normalized = _validate_word(word)
        except errors.AppError:
            raise
        targets.append(normalized)
    if not targets:
        raise errors.validation("请提供要启停的词", field="word")
    rows = (db.query(ViolationWord)
            .filter(ViolationWord.normalized.in_(targets)).all())
    for row in rows:
        row.enabled = bool(enabled)
    db.flush()
    missing = sorted(set(targets) - {row.normalized for row in rows})
    return {
        "updated": len(rows),
        "missing": missing,
        "enabled": bool(enabled),
        "counts": _counts(db),
    }
def apply_action(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    action = str(payload.get("action") or "").strip()
    category = str(payload.get("category") or "remove").strip() or "remove"
    if not action:
        raise errors.validation("action 不能为空", field="action")
    if action == "add":
        require_idle()
        result = add(db, payload.get("word"), action=category,
                     site_scope=payload.get("site_scope"),
                     source_url=payload.get("source_url"),
                     rule_version=payload.get("rule_version"))
        return {"items": [result["word"]], "added": 1, "removed": 0, "skipped": [],
                "counts": result["counts"]}
    if action == "remove":
        require_idle()
        result = remove(db, payload.get("word"))
        return {"items": [], "removedItem": result["removed"], "added": 0,
                "removed": 1, "skipped": [], "counts": result["counts"]}
    if action == "import":
        raw = payload.get("words")
        if raw in (None, "", []):
            raise errors.validation("words 必须是非空数组或纯文本", field="words")
        result = import_words(db, raw, action=category,
                              mode=str(payload.get("mode") or "append"),
                              site_scope=payload.get("site_scope"),
                              source_url=payload.get("source_url"),
                              rule_version=payload.get("rule_version"))
        return {"items": [], "added": result["added"], "removed": 0,
                "skipped": result["skipped"], "skippedCount": result["skippedCount"],
                "truncated": result["truncated"], "processed": result["processed"],
                "counts": result["counts"]}
    if action == "remove-many":
        require_idle()
        words = payload.get("words")
        if isinstance(words, str):
            words = split_text(words)
        if not isinstance(words, list) or not words:
            raise errors.validation("words 必须是非空数组或纯文本", field="words")
        result = remove_many(db, words)
        return {"items": [], "added": 0, "removed": result["removed"],
                "skipped": list(result["missing"]), "missing": result["missing"],
                "counts": result["counts"]}
    if action in ("enable", "disable"):
        result = set_enabled(db, payload.get("word"),
                             enabled=(action == "enable"),
                             words=payload.get("words"))
        return {"items": [], "added": 0, "removed": 0, "skipped": list(result["missing"]),
                "updated": result["updated"], "enabled": result["enabled"],
                "missing": result["missing"], "counts": result["counts"]}
    if action == "clear":
        result = clear(db, action=category, confirm=payload.get("confirm") is True)
        return {"items": [], "added": 0, "removed": result["removed"], "skipped": [],
                "counts": result["counts"]}
    raise errors.validation(
        "action 只能是 add / remove / import / remove-many / clear / enable / disable",
        field="action", value=action)
def seed(db: Session) -> int:
    db.query(ViolationWord).filter(ViolationWord.action == "review").update(
        {ViolationWord.action: "remove"}, synchronize_session=False
    )
    existing = {row.normalized for row in db.query(ViolationWord).all()}
    added = 0
    for word in SEED_WORDS:
        text, normalized = _validate_word(word)
        if normalized in existing:
            continue
        db.add(ViolationWord(word=text, normalized=normalized, action="remove",
                             source="seed", enabled=True, created_at=now_ts()))
        existing.add(normalized)
        added += 1
    db.flush()
    return added
def validate_library(pairs: Iterable[tuple[str, str]]) -> list[str]:
    remove: set[str] = set()
    review: set[str] = set()
    for word, action in pairs:
        key = str(word or "").strip().casefold()
        if not key:
            continue
        if action == "remove":
            remove.add(key)
        elif action == "review":
            review.add(key)
    return sorted(remove & review)
def matcher(db: Session) -> list[tuple[str, str]]:
    rows = (db.query(ViolationWord)
            .filter(ViolationWord.enabled.is_(True)).all())
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        normalized = row.normalized
        key = str(normalized or "").strip().casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        result.append((normalized, "remove"))
    return result
def library(db: Session) -> dict[str, Any]:
    rows = (db.query(ViolationWord)
            .filter(ViolationWord.enabled.is_(True)).all())
    result: dict[str, Any] = {"remove": [], "review": [], "conflicts": []}
    for row in rows:
        word = str(row.word or row.normalized or "").strip()
        if word:
            result["remove"].append(word)
    return result
def _word_pattern(word: str) -> re.Pattern[str]:
    normalized_word = unicodedata.normalize("NFKC", str(word or "")).casefold()
    characters = [char for char in normalized_word
                  if char not in " \t\r\n-‐‑‒–—"]
    separator = r"[\s\-‐‑‒–—\u00ad\u200b-\u200f\u2060\ufeff]*"
    pattern = separator.join(re.escape(char) for char in characters) or re.escape(normalized_word)
    if normalized_word and normalized_word[0].isascii() and normalized_word[0].isalnum():
        pattern = r"(?<![A-Za-z0-9_])" + pattern
    if normalized_word and normalized_word[-1].isascii() and normalized_word[-1].isalnum():
        pattern += r"(?![A-Za-z0-9_])"
    return re.compile(pattern, flags=re.IGNORECASE)
def _nfkc_view(text: str) -> tuple[str, list[tuple[int, int]]]:
    current = ""
    source_spans: list[tuple[int, int]] = []
    prefix = ""
    for index, char in enumerate(text):
        prefix += char
        normalized = unicodedata.normalize("NFKC", prefix)
        common_prefix = 0
        while (common_prefix < min(len(current), len(normalized))
               and current[common_prefix] == normalized[common_prefix]):
            common_prefix += 1
        common_suffix = 0
        max_suffix = min(len(current) - common_prefix, len(normalized) - common_prefix)
        while (common_suffix < max_suffix
               and current[len(current) - common_suffix - 1]
               == normalized[len(normalized) - common_suffix - 1]):
            common_suffix += 1
        old_end = len(current) - common_suffix
        new_end = len(normalized) - common_suffix
        changed_spans = source_spans[common_prefix:old_end]
        start = min((span[0] for span in changed_spans), default=index)
        end = max((span[1] for span in changed_spans), default=index + 1)
        end = max(end, index + 1)
        source_spans = (
            source_spans[:common_prefix]
            + [(start, end)] * (new_end - common_prefix)
            + (source_spans[len(current) - common_suffix:] if common_suffix else [])
        )
        current = normalized
    return current, source_spans
TITLE_MAX_LEN = 255
def clean_title(title: str, words: Iterable[tuple[str, str]]) -> tuple[str, list[str]]:
    text = str(title or "")
    removed: list[str] = []
    match_text, source_indexes = _nfkc_view(text)
    targets = [(n, a) for n, a in words if n]
    targets.sort(key=lambda pair: (-len(pair[0]), pair[0]))
    for normalized, _action in targets:
        pattern = _word_pattern(normalized)
        matches = list(pattern.finditer(match_text))
        if not matches:
            continue
        covered: set[int] = set()
        for match in matches:
            start, end = match.span()
            if start < end:
                match_spans = source_indexes[start:end]
                source_start = min(span[0] for span in match_spans)
                source_end = max(span[1] for span in match_spans)
                covered.update(range(source_start, source_end))
        text = "".join(" " if index in covered else char
                       for index, char in enumerate(text))
        match_text, source_indexes = _nfkc_view(text)
        removed.append(normalized)
    text = re.sub(r"[【\[（(]\s*[】\]）)]", " ", text)
    _DANGLING = re.compile(
        r"(?:^|(?<=[\s,，;；:：]))(?:yang|di|dan|atau|untuk|dengan|secara|gaya|"
        r"versi|style|for|and|with|dijual|sesuai)\s*(?=[,，;；:：.。|]|$)",
        re.IGNORECASE)
    for _ in range(4):
        collapsed = _DANGLING.sub("", text)
        collapsed = re.sub(r"\s{2,}", " ", collapsed)
        if collapsed == text:
            break
        text = collapsed
    text = re.sub(r"\s+([,，;；:：.。])", r"\1", text)
    text = re.sub(r"([,，;；:：|/-])(?:\s*[,，;；:：|/-])+",
                  lambda m: m.group(1) + " ", text)
    text = re.sub(r"[,，;；:：]\s*(?=[,，;；:：])", "", text)
    text = re.sub(r"^[\s\-–—·|/\,，、]+|[\s\-–—·|/\,，、]+$", "", text)
    text = re.sub(r"\s{2,}", " ", text)
    if len(text) > TITLE_MAX_LEN:
        cut = text[:TITLE_MAX_LEN]
        space = cut.rfind(" ")
        if space >= TITLE_MAX_LEN - 20:
            cut = cut[:space]
        text = cut
    return text.strip(), removed
def matched_words(text: str, words: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    value = unicodedata.normalize("NFKC", str(text or ""))
    hits: list[tuple[str, str]] = []
    for normalized, _action in words:
        if normalized and _word_pattern(normalized).search(value):
            hits.append((normalized, "remove"))
    return hits
