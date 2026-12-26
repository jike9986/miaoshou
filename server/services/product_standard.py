from __future__ import annotations  # noqa: I001
import re
from decimal import Decimal, ROUND_HALF_UP
from html import unescape
from statistics import median
from typing import Any, Mapping  # noqa: UP035
PRICE_BUMP_MYR = Decimal("2.00")
EXCHANGE_RATE = Decimal("1.633")
RATE_MIN = Decimal("1.2")
RATE_MAX = Decimal("2.2")
MAX_MAIN_IMAGES = 9
MAX_DETAIL_IMAGES = 9
MAX_ATTR_VALUE_LEN = 60
MAX_ITEM_NUM_LEN = 50
TITLE_MIN_LEN = 4
TITLE_MAX_LEN = 255
WEIGHT_MIN = 0.4
FREIGHT_LIGHT = Decimal("10.62")
FREIGHT_HEAVY = Decimal("20.00")
PROP_ID_COLOR = "1000000001"
PROP_ID_SIZE = "1000000002"
CATEGORY_SPECS: dict[str, tuple[tuple[int, int, int], float]] = {
    "运动鞋": ((33, 22, 12), 1.2),
    "运动拖鞋": ((33, 22, 12), 1.2),
    "轮滑鞋与溜冰鞋": ((35, 24, 14), 2.0),
    "暴走鞋": ((35, 24, 14), 2.0),
    "运动服饰": ((30, 24, 6), 1.2),
    "海外仓定制款": ((33, 22, 12), 1.2),
}
DEFAULT_DIMS = (33, 22, 12)
DEFAULT_CAP = 1.2
SIZE_HINTS = {
    "34", "35", "36", "37", "38", "39", "40", "41", "42", "43", "44", "45",
    "46", "47", "48", "XS", "S", "M", "L", "XL", "XXL", "XXXL", "2XL", "3XL",
    "FREE", "F",
}
JUNK_TITLES = {"a", "test", "null", "none", "n/a", "-", "--", "无", "无标题"}
URL_RE = re.compile(r"https?://[^\s\"'<>\\]+", re.I)
CJK_RE = re.compile(r"[\u4e00-\u9fa5]")
def _num(value: Any) -> float | None:
    try:
        number = float(value)
        return number if number > 0 else None
    except (TypeError, ValueError):
        return None
def _dec(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
        return number if number > 0 else None
    except Exception:
        return None
def _looks_like_size(text: str) -> bool:
    value = str(text or "").strip().upper()
    if not value:
        return False
    return value in SIZE_HINTS or (any(c.isdigit() for c in value) and len(value) <= 6)
def detail_image_urls(notes: Any) -> list[str]:
    return URL_RE.findall(str(notes or ""))
def detail_image_unique(notes: Any) -> list[str]:
    return list(dict.fromkeys(detail_image_urls(notes)))
def _clean_notes_html(notes: str) -> str:
    text = str(notes or "")
    if not text:
        return text
    text = re.sub(r"<p>(?:\s|&nbsp;|<br\s*/?>)*</p>", "", text, flags=re.I)
    text = re.sub(
        r"<p>((?:\s|&nbsp;)*(?:<img[^>]*>(?:\s|&nbsp;)*)+)</p>",
        lambda m: "".join(re.findall(r"<img[^>]*>", m.group(1), flags=re.I)),
        text, flags=re.I,
    )
    text = re.sub(r"(\s|&nbsp;){2,}", " ", text)
    return text.strip()
def _images_html(urls: list[str]) -> str:
    return "".join('<p><img src="%s" /></p>' % str(u) for u in urls if str(u).strip())  # noqa: UP031
def category_spec(category_name: str) -> tuple[tuple[int, int, int], float]:
    return CATEGORY_SPECS.get(str(category_name or "").strip(), (DEFAULT_DIMS, DEFAULT_CAP))
def validate(payload: Mapping[str, Any], *, category_name: str = "",
             language: str = "") -> dict[str, Any]:
    issues: list[str] = []
    fixable: list[str] = []
    blocked: list[str] = []
    need_recollect: list[str] = []
    data = dict(payload or {})
    title = str(data.get("title") or "").strip()
    if not title:
        issues.append("标题为空")
        need_recollect.append("标题为空")
    elif len(title) < TITLE_MIN_LEN:
        issues.append("标题过短(%r)" % title)  # noqa: UP031
        fixable.append("标题过短")
    elif title.casefold() in JUNK_TITLES:
        issues.append("标题是占位值(%r)" % title)  # noqa: UP031
        fixable.append("标题占位")
    if len(title) > TITLE_MAX_LEN:
        issues.append("标题超长(%d)" % len(title))  # noqa: UP031
        fixable.append("标题超长")
    lang = str(language or data.get("language") or "").lower()
    if lang in ("ms", "en", "vi", "id", "th") and CJK_RE.search(title):
        issues.append("外语商品标题含中文")
        fixable.append("标题含中文")
    main_imgs = [u for u in (data.get("imgUrls") or []) if str(u).startswith("http")]
    if not main_imgs:
        issues.append("无主图")
        need_recollect.append("无主图")
    elif len(main_imgs) > MAX_MAIN_IMAGES:
        issues.append("主图%d张超限" % len(main_imgs))  # noqa: UP031
        fixable.append("主图超限")
    if len(set(main_imgs)) != len(main_imgs):
        issues.append("主图有重复")
        fixable.append("主图重复")
    det_imgs = detail_image_unique(data.get("notes"))
    if len(det_imgs) > MAX_DETAIL_IMAGES:
        issues.append("详情图%d张超限" % len(det_imgs))  # noqa: UP031
        fixable.append("详情图超限")
    if not str(data.get("cid") or "").strip():
        issues.append("缺类目")
        need_recollect.append("缺类目")
    sku_map = data.get("skuMap") or {}
    active_skus = [v for v in sku_map.values()
                   if isinstance(v, dict) and str(v.get("isDelete", "0")) != "1"] \
        if isinstance(sku_map, dict) else []
    if not active_skus:
        issues.append("无有效SKU")
        need_recollect.append("无有效SKU")
    else:
        price_low = 0
        for sku in active_skus:
            origin = _dec(sku.get("originPrice"))
            price = _dec(sku.get("price"))
            vat = _dec(sku.get("priceIncludeVat"))
            if origin is None and price is None:
                price_low += 1
                continue
            base = None
            if origin is not None:
                base = (origin / EXCHANGE_RATE).quantize(Decimal("0.01"),
                                                         rounding=ROUND_HALF_UP)
            elif price is not None:
                base = price
            if base is None:
                continue
            target = (base + PRICE_BUMP_MYR).quantize(Decimal("0.01"),
                                                      rounding=ROUND_HALF_UP)
            if vat is None or vat < target:
                price_low += 1
        if price_low:
            issues.append("售价低于标准(%d条SKU)" % price_low)  # noqa: UP031
            fixable.append("价格偏低")
    dims = [_num(data.get(k)) for k in
            ("packageLength", "packageWidth", "packageHeight")]
    if any(d is None for d in dims):
        issues.append("缺包裹尺寸")
        fixable.append("缺尺寸")
    elif max(dims) > 80 or sum(dims) > 150:
        issues.append("尺寸不合理(%s)" % dims)  # noqa: UP031
        fixable.append("尺寸异常")
    weight = _num(data.get("weight"))
    _, cap = category_spec(category_name)
    if weight is None:
        sku_weights = [_num(s.get("weight")) for s in active_skus]
        sku_weights = [w for w in sku_weights if w]
        if sku_weights:
            issues.append("缺重量(可从SKU补)")
            fixable.append("缺重量可补")
        else:
            issues.append("缺重量且无依据")
            fixable.append("缺重量需估算")
    elif weight < WEIGHT_MIN:
        issues.append("重量过轻(%.2f)" % weight)  # noqa: UP031
        fixable.append("重量过轻")
    elif weight > cap:
        issues.append("重量超品类上限(%.2f>%.2f)" % (weight, cap))  # noqa: UP031
        fixable.append("重量超限")
    props = [p for p in (data.get("skuPropertyList") or []) if isinstance(p, dict)]
    if not props:
        issues.append("无规格信息(skuPropertyList)")
        need_recollect.append("无规格信息")
    else:
        known_ids: set[str] = set()
        for dim, prop in enumerate(props):
            if not str(prop.get("propName") or "").strip():
                issues.append("维度%d缺propName" % dim)  # noqa: UP031
                fixable.append("缺propName")
            if not str(prop.get("propId") or "").strip():
                issues.append("维度%d缺propId" % dim)  # noqa: UP031
                fixable.append("缺propId")
            values = [av for av in (prop.get("attrValueList") or [])
                      if isinstance(av, dict)]
            if not values:
                issues.append("维度%d无属性值" % dim)  # noqa: UP031
                need_recollect.append("维度%d无属性值" % dim)  # noqa: UP031
                continue
            seen: dict[str, int] = {}
            for av in values:
                label = str(av.get("attrValue") or "").strip()
                vid = str(av.get("attrValueId") or "").strip()
                if vid:
                    known_ids.add(vid)
                if not label:
                    issues.append("维度%d有空属性值" % dim)  # noqa: UP031
                    fixable.append("空属性值")
                    continue
                if len(label) > MAX_ATTR_VALUE_LEN:
                    issues.append("属性值超长(%d)" % len(label))  # noqa: UP031
                    fixable.append("属性值超长")
                key = label.casefold()
                seen[key] = seen.get(key, 0) + 1
            dup = [k for k, c in seen.items() if c > 1]
            if dup:
                issues.append("维度%d属性值重复%s" % (dim, dup[:2]))  # noqa: UP031
                fixable.append("属性值重复")
            name = str(prop.get("propName") or "")
            if name not in ("尺码", "尺寸"):
                for av in values:
                    if not (av.get("imgUrl") or av.get("imageUrl")
                            or (av.get("imgUrls") or [])):
                        issues.append("维度%d颜色值缺图" % dim)  # noqa: UP031
                        fixable.append("颜色缺图")
                        break
        if isinstance(sku_map, dict) and sku_map:
            dim_ids: list[set[str]] = []
            for prop in props:
                ids = set()
                for av in (prop.get("attrValueList") or []):
                    if isinstance(av, dict):
                        vid = str(av.get("attrValueId") or "").strip()
                        if vid:
                            ids.add(vid)
                dim_ids.append(ids)
            referenced: set[str] = set()
            pos_errors = 0
            for key in sku_map.keys():  # noqa: SIM118
                parts = [x.strip() for x in str(key).split(";") if x.strip()]
                for part in parts:
                    referenced.add(part)
                if len(parts) != len(dim_ids):
                    pos_errors += 1
                    continue
                for pos, part in enumerate(parts):
                    if part not in dim_ids[pos]:
                        pos_errors += 1
                        break
            if pos_errors:
                issues.append("skuMap 有%d条key的段位置与规格维度错位" % pos_errors)  # noqa: UP031
                blocked.append("skuMap段位置错位")
            missing = referenced - known_ids
            if missing:
                issues.append("skuMap引用不存在的属性值%s" % sorted(missing)[:3])  # noqa: UP031
                blocked.append("skuMap引用缺失")
        for sku in active_skus:
            item_num = sku.get("itemNum")
            if item_num is not None and len(str(item_num)) > MAX_ITEM_NUM_LEN:
                issues.append("itemNum超长(%d)" % len(str(item_num)))  # noqa: UP031
                fixable.append("itemNum超长")
                break
    cod = data.get("isCodOpen")
    if not (isinstance(cod, str) and cod in ("0", "1")):
        issues.append("isCodOpen不是字符串'0'/'1'(%r)" % (cod,))  # noqa: UP031
        fixable.append("COD格式")
    if not str(data.get("notes") or "").strip():
        issues.append("缺描述")
        fixable.append("缺描述")
    else:
        notes_text = str(data.get("notes") or "")
        visible = re.sub(r"<[^>]*>", "", notes_text)
        visible = unescape(visible).replace("&nbsp;", " ").strip()
        if visible:
            issues.append("描述含文字(%r)" % visible[:20])  # noqa: UP031
            fixable.append("描述含文字")
        if _clean_notes_html(notes_text) != notes_text:
            issues.append("描述结构需清理")
            fixable.append("描述结构需清理")
        if not detail_image_urls(notes_text):
            issues.append("描述无图片")
            fixable.append("描述无图片")
    return {
        "ok": not issues,
        "issues": issues,
        "fixable": fixable,
        "blocked": blocked,
        "needsRecollect": need_recollect,
    }
def _title_is_mostly_localized(title: str) -> bool:
    cjk = len(CJK_RE.findall(title or ""))
    latin = len(re.findall(r"[A-Za-z]", title or ""))
    return bool(latin) and latin > cjk
def repair(payload: Mapping[str, Any], *, category_name: str = "",
           language: str = "") -> tuple[dict[str, Any], list[str]]:
    data = dict(payload or {})
    done: list[str] = []
    dims_spec, cap = category_spec(category_name)
    main_imgs = [u for u in (data.get("imgUrls") or []) if str(u).startswith("http")]
    title = str(data.get("title") or "").strip()
    if title and len(title) > TITLE_MAX_LEN:
        data["title"] = title[:TITLE_MAX_LEN]
        done.append("标题截断")
    elif title and title.casefold() in JUNK_TITLES:
        data["needsRecollect"] = True
        data["needsRecollectReason"] = "标题是占位值(%r)" % title  # noqa: UP031
        done.append("标题占位→标记重采")
    lang = str(language or data.get("language") or "").lower()
    raw_title = str(data.get("title") or "")
    if (lang in ("ms", "en", "vi", "id", "th")
            and CJK_RE.search(raw_title)
            and _title_is_mostly_localized(raw_title)):
        data["title"] = CJK_RE.sub("", raw_title).strip() or raw_title
        done.append("标题去中文")
    if main_imgs:
        unique = list(dict.fromkeys(main_imgs))
        if len(unique) != len(main_imgs):
            done.append("主图去重")
        if len(unique) > MAX_MAIN_IMAGES:
            unique = unique[:MAX_MAIN_IMAGES]
            done.append("主图裁到%d" % MAX_MAIN_IMAGES)  # noqa: UP031
        data["imgUrls"] = unique
        main_imgs = unique
    notes = str(data.get("notes") or "")
    if notes:
        urls = detail_image_unique(notes)
        if len(urls) > MAX_DETAIL_IMAGES:
            last = notes.rfind(urls[MAX_DETAIL_IMAGES - 1])
            if last > 0:
                data["notes"] = notes[:last + len(urls[MAX_DETAIL_IMAGES - 1])]
                done.append("详情图裁到%d" % MAX_DETAIL_IMAGES)  # noqa: UP031
    notes_raw = str(data.get("notes") or "")
    if notes_raw:
        cleaned_notes = _clean_notes_html(notes_raw)
        if cleaned_notes != notes_raw:
            data["notes"] = cleaned_notes
            done.append("描述结构清理")
    else:
        cleaned_notes = ""
    if not detail_image_urls(cleaned_notes) and main_imgs:
        data["notes"] = _images_html(main_imgs[:MAX_DETAIL_IMAGES])
        done.append("描述用主图补图(%d张)" % min(len(main_imgs), MAX_DETAIL_IMAGES))  # noqa: UP031
    if any(_num(data.get(k)) is None
           for k in ("packageLength", "packageWidth", "packageHeight")):
        for key, value in zip(("packageLength", "packageWidth", "packageHeight"), dims_spec):  # noqa: B905
            if _num(data.get(key)) is None:
                data[key] = value
        done.append("补包裹尺寸%s" % (dims_spec,))  # noqa: UP031
    weight = _num(data.get("weight"))
    sku_map = data.get("skuMap") or {}
    active = [v for v in sku_map.values()
              if isinstance(v, dict) and str(v.get("isDelete", "0")) != "1"] \
        if isinstance(sku_map, dict) else []
    if weight is None:
        sku_weights = [_num(s.get("weight")) for s in active]
        sku_weights = [w for w in sku_weights if w]
        if sku_weights:
            data["weight"] = round(median(sku_weights), 2)
            done.append("从SKU补重量(中位数)")
            weight = data["weight"]
        else:
            data["weight"] = max(WEIGHT_MIN, min(0.6, cap))
            data["weightEstimated"] = True
            done.append("重量估算(标记)")
            weight = data["weight"]
    if weight is not None and weight < WEIGHT_MIN:
        data["weightBeforeFix"] = weight
        data["weight"] = WEIGHT_MIN
        done.append("重量抬到%.2f" % WEIGHT_MIN)  # noqa: UP031
        weight = WEIGHT_MIN
    if weight is not None and weight > cap:
        data["weightBeforeCap"] = weight
        data["weight"] = cap
        done.append("重量压到上限%.2f" % cap)  # noqa: UP031
    if isinstance(sku_map, dict):
        changed = 0
        for sku in sku_map.values():
            if not isinstance(sku, dict) or str(sku.get("isDelete", "0")) == "1":
                continue
            origin = _dec(sku.get("originPrice"))
            price = _dec(sku.get("price"))
            vat = _dec(sku.get("priceIncludeVat"))
            base = None
            if origin is not None:
                base = (origin / EXCHANGE_RATE).quantize(Decimal("0.01"),
                                                         rounding=ROUND_HALF_UP)
            elif price is not None:
                base = price
            elif vat is not None:
                base = vat
            if base is None:
                continue
            target = (base + PRICE_BUMP_MYR).quantize(Decimal("0.01"),
                                                      rounding=ROUND_HALF_UP)
            if vat is None or vat < target:
                sku["priceIncludeVat"] = format(target, ".2f")
                changed += 1
        if changed:
            done.append("价格+2MYR(%d条)" % changed)  # noqa: UP031
    cod = data.get("isCodOpen")
    if isinstance(cod, bool):
        data["isCodOpen"] = "1" if cod else "0"
        done.append("COD转字符串")
    elif not (isinstance(cod, str) and cod in ("0", "1")):
        data["isCodOpen"] = "1"
        done.append("COD补默认值")
    props = [p for p in (data.get("skuPropertyList") or []) if isinstance(p, dict)]
    if props:
        for dim, prop in enumerate(props):  # noqa: B007
            values = [av for av in (prop.get("attrValueList") or []) if isinstance(av, dict)]
            size_like = sum(1 for av in values
                            if _looks_like_size(str(av.get("attrValue") or "")))
            is_size = bool(values) and size_like * 2 >= len(values)
            if not str(prop.get("propName") or "").strip():
                prop["propName"] = "尺码" if is_size else "颜色"
                done.append("补propName")
            if not str(prop.get("propId") or "").strip():
                prop["propId"] = PROP_ID_SIZE if is_size else PROP_ID_COLOR
                done.append("补propId")
            for av in values:
                label = str(av.get("attrValue") or "").strip()
                if len(label) > MAX_ATTR_VALUE_LEN:
                    av["attrValue"] = label[:MAX_ATTR_VALUE_LEN]
                    done.append("属性值截断")
            if str(prop.get("propName")) not in ("尺码", "尺寸"):
                for index, av in enumerate(values):
                    if (av.get("imgUrl") or av.get("imageUrl")
                            or (av.get("imgUrls") or [])):
                        continue
                    if main_imgs:
                        url = main_imgs[index % len(main_imgs)]
                        av["imageUrl"] = url
                        av["imgUrls"] = [url]
                        if not av.get("imgUrl"):
                            av["imgUrl"] = url
                        done.append("颜色补图")
            prop["attrValueList"] = values
        data["skuPropertyList"] = props
        color_map: dict[str, Any] = {}
        size_map: dict[str, Any] = {}
        for prop in props:
            name = str(prop.get("propName") or prop.get("attrName")
                       or prop.get("attrNameCn") or "").strip().lower()
            is_size = name in ("尺码", "尺寸", "尺寸表", "size", "saiz", "ukuran")
            if not is_size and not name:
                values = [v for v in (prop.get("attrValueList") or [])
                          if isinstance(v, dict)]
                is_size = bool(values) and not any(
                    v.get("imgUrl") or v.get("imageUrl") for v in values)
            for av in (prop.get("attrValueList") or []):
                if not isinstance(av, dict):
                    continue
                label = str(av.get("attrValue") or "").strip()
                if not label:
                    continue
                if is_size:
                    size_map[label] = {"name": label}
                else:
                    url = (av.get("imgUrl") or av.get("imageUrl")
                           or (av.get("imgUrls") or [None])[0])
                    entry: dict[str, Any] = {"name": label}
                    if url:
                        entry["imgUrls"] = [url]
                        entry["imgUrl"] = url
                    color_map[label] = entry
        if color_map:
            data["colorMap"] = color_map
            data["colorPropName"] = "颜色"
        if size_map:
            data["sizeMap"] = size_map
            data["sizePropName"] = "尺码"
    if isinstance(sku_map, dict):
        for sku in sku_map.values():
            if not isinstance(sku, dict):
                continue
            item_num = sku.get("itemNum")
            if item_num is not None and len(str(item_num)) > MAX_ITEM_NUM_LEN:
                sku["itemNum"] = str(item_num)[:MAX_ITEM_NUM_LEN]
                done.append("itemNum截断")
    props_now = [p for p in (data.get("skuPropertyList") or []) if isinstance(p, dict)]
    if props_now and isinstance(sku_map, dict) and sku_map:
        dim_ids: list[set[str]] = []
        for prop in props_now:
            ids = set()
            for av in (prop.get("attrValueList") or []):
                if isinstance(av, dict):
                    vid = str(av.get("attrValueId") or "").strip()
                    if vid:
                        ids.add(vid)
            dim_ids.append(ids)
        reordered = 0
        dropped = 0
        new_map: dict[str, Any] = {}
        for key, value in sku_map.items():
            parts = [x.strip() for x in str(key).split(";") if x.strip()]
            if len(parts) != len(dim_ids):
                dropped += 1
                continue
            ordered: list[str | None] = [None] * len(dim_ids)
            leftover: list[str] = []
            for part in parts:
                placed = False
                for dim, ids in enumerate(dim_ids):
                    if ordered[dim] is None and part in ids:
                        ordered[dim] = part
                        placed = True
                        break
                if not placed:
                    leftover.append(part)
            if any(o is None for o in ordered):
                for dim, ids in enumerate(dim_ids):  # noqa: B007
                    if ordered[dim] is None and leftover:
                        ordered[dim] = leftover.pop(0)
            if any(o is None for o in ordered):
                dropped += 1
                continue
            new_key = ";" + ";".join(str(o) for o in ordered) + ";"
            if new_key != key:
                reordered += 1
            new_map[new_key] = value
        if reordered or dropped:
            data["skuMap"] = new_map
            if reordered:
                done.append("skuMap段位置重排(%d条)" % reordered)  # noqa: UP031
            if dropped:
                done.append("skuMap丢弃无法对齐的key(%d条)" % dropped)  # noqa: UP031
    return data, done
def compare(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    old_d = dict(old or {})
    new_d = dict(new or {})
    decisions: dict[str, str] = {}
    def score(data: Mapping[str, Any]) -> int:
        total = 0
        if str(data.get("title") or "").strip():
            total += 2
        if [u for u in (data.get("imgUrls") or []) if u]:
            total += 2
        if detail_image_unique(data.get("notes")):
            total += 1
        if str(data.get("cid") or "").strip():
            total += 2
        if isinstance(data.get("skuMap"), dict) and data["skuMap"]:
            total += 3
        if [p for p in (data.get("skuPropertyList") or []) if isinstance(p, dict)]:
            total += 3
        if _num(data.get("weight")):
            total += 2
        if all(_num(data.get(k)) for k in
               ("packageLength", "packageWidth", "packageHeight")):
            total += 2
        return total
    old_score = score(old_d)
    new_score = score(new_d)
    for field in ("title", "cid", "imgUrls", "notes", "skuMap",
                  "skuPropertyList", "weight", "packageLength",
                  "packageWidth", "packageHeight", "colorMap", "sizeMap"):
        old_val = old_d.get(field)
        new_val = new_d.get(field)
        old_has = bool(old_val) if not isinstance(old_val, (int, float)) else bool(_num(old_val))
        new_has = bool(new_val) if not isinstance(new_val, (int, float)) else bool(_num(new_val))
        if new_has and not old_has:
            decisions[field] = "new"
        elif old_has and not new_has:
            decisions[field] = "old"
        elif new_has and old_has:
            decisions[field] = "new"
        else:
            decisions[field] = "none"
    return {
        "oldScore": old_score,
        "newScore": new_score,
        "prefer": "new" if new_score >= old_score else "old",
        "decisions": decisions,
    }
def merge(old: Mapping[str, Any], new: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    result = dict(old or {})
    verdict = compare(old, new)
    changes: list[str] = []
    for field, choice in verdict["decisions"].items():
        if choice == "new":  # noqa: SIM102
            if result.get(field) != (new or {}).get(field):
                result[field] = (new or {}).get(field)
                changes.append("更新%s" % field)  # noqa: UP031
    for field in ("shopId", "language", "site", "detailId"):
        if (new or {}).get(field) not in (None, ""):
            result[field] = new[field]
    result.pop("needsRecollect", None)
    result.pop("needsRecollectReason", None)
    return result, changes
