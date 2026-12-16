"""商品解析：妙手采集箱详情 → Product 记录。

硬规则（docs/api.md / architecture.md 3.6，不可回归）：
  · 主图上限 MAIN_IMAGE_LIMIT = 9，入库时截断；
  · 详情图软限 9、平台硬限 30，硬限必须在入库前校验；
  · 采购价取 SKU originPrice 的 min/max，币种默认 CNY；
  · 有效 SKU 只算 isDelete != "1" 的；
  · 商品身份 = (account_id, detailId, shopId)，仓库键 = `{detailId}:{shopId}`。
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from sqlalchemy.orm import Session

from core import errors
from core.constants import (
    DETAIL_IMAGE_HARD_LIMIT,
    MAIN_IMAGE_LIMIT,
    TITLE_MAX_LENGTH,
    TITLE_MIN_LENGTH,
)
from core.utils import (
    detail_image_urls,
    first_text,
    image_url,
    image_urls,
    to_decimal,
    to_int,
)
from models.product import Product
from services import price_template

SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"


# --- 上游结构 -------------------------------------------------------------
def detail_block(response: Mapping[str, Any], mode: str = "shop") -> dict[str, Any]:
    data = (response or {}).get("data") or {}
    key = "siteCollectItemInfo" if mode == "site" else "shopCollectItemInfo"
    # 翻译接口把结果放在 data.collectItemInfo，采集箱详情放在 data.shopCollectItemInfo。
    # 只认后两者的话，译文整个被丢掉：title 拿不到、sku 属性也拿不到，
    # 后果是覆盖检查永远报「skuPropertyList 缺失」，所有商品都存不进去。
    info = (data.get(key) or data.get("collectItemInfo") or {})
    return {
        "info": info if isinstance(info, dict) else {},
        "ossMd5": str(data.get("ossMd5") or ""),
        "editModel": str(data.get("editModel") or ""),
    }


def active_skus(info: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    sku_map = info.get("skuMap") or {}
    if not isinstance(sku_map, Mapping):
        return {}
    return {str(key): value for key, value in sku_map.items()
            if isinstance(value, Mapping) and str(value.get("isDelete", "0")) != "1"}


def purchase_range(info: Mapping[str, Any]) -> tuple[float | None, float | None]:
    """采购价区间：有效 SKU 的 originPrice 最小 / 最大值。

    只认 originPrice（CNY 拿货价）。**不再回退到 `price`**（2026-11-25）：

    `price` 是目标站点币种的售价 —— 历史数据里它可能是入仓时套模板算出的
    售价，也可能是认领时按汇率换算的值，两种都不是拿货价。原来拿它兜底，
    结果拿货价缺失的商品在仓库卡片上显示出一个「看起来像拿货价」的售价，
    负责人核对时发现「成品仓库里面有些价格不对」，却查不到钱从哪来的。

    缺失就拿不到，宁可让卡片留空，也不要显示一个错的数字。
    """
    values: list[float] = []
    for sku in active_skus(info).values():
        number = to_decimal(sku.get("originPrice"))
        if number is not None and number > 0:
            values.append(float(number))
    if not values:
        return None, None
    return min(values), max(values)


def total_stock(info: Mapping[str, Any]) -> int:
    total = 0
    for sku in active_skus(info).values():
        value = to_int(sku.get("stock"))
        if value and value > 0:
            total += value
    return total


def sku_rows(info: Mapping[str, Any], *, limit: int = 200) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for key, sku in active_skus(info).items():
        rows.append({
            "skuKey": key,
            "price": str(sku.get("price") if sku.get("price") is not None else ""),
            "priceIncludeVat": (str(sku.get("priceIncludeVat"))
                                if sku.get("priceIncludeVat") is not None else None),
            "originPrice": (str(sku.get("originPrice"))
                            if sku.get("originPrice") is not None else None),
            "stock": to_int(sku.get("stock")) or 0,
            "weight": str(sku.get("weight") if sku.get("weight") is not None else ""),
            "isDelete": str(sku.get("isDelete") or "0"),
        })
        if len(rows) >= limit:
            break
    return rows


def sku_properties(info: Mapping[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for prop in info.get("skuPropertyList") or []:
        if not isinstance(prop, Mapping):
            continue
        values = []
        for value in prop.get("attrValueList") or []:
            if not isinstance(value, Mapping):
                continue
            values.append({
                "attrValueId": str(value.get("attrValueId") or ""),
                "attrValue": str(value.get("attrValue") or ""),
                "imgUrl": image_url(value.get("imgUrl")) or None,
            })
        result.append({"attrName": str(prop.get("attrName") or ""),
                       "attrValueList": values})
    return result


def main_images(info: Mapping[str, Any], *, limit: int = MAIN_IMAGE_LIMIT) -> list[str]:
    return image_urls(info.get("imgUrls"), limit=limit)


def all_main_images(info: Mapping[str, Any]) -> list[str]:
    return image_urls(info.get("imgUrls"))


def detail_images(info: Mapping[str, Any]) -> list[str]:
    return detail_image_urls(info.get("notes"), limit=DETAIL_IMAGE_HARD_LIMIT)


def validate_image_limits(info: Mapping[str, Any]) -> None:
    """详情图超过平台硬限 30 张时拒绝（关闭图片处理也要校验）。"""
    urls = detail_image_urls(info.get("notes"))
    if len(urls) > DETAIL_IMAGE_HARD_LIMIT:
        raise errors.AppError(
            "DETAIL_IMAGE_LIMIT_EXCEEDED",
            f"详情图 {len(urls)} 张，超过平台硬限 {DETAIL_IMAGE_HARD_LIMIT} 张，请先删图",
            status=422,
            details={"count": len(urls), "limit": DETAIL_IMAGE_HARD_LIMIT},
        )


# --- 诊断 -----------------------------------------------------------------
def diagnose(info: Mapping[str, Any]) -> list[dict[str, str]]:
    """12 项检查（缺一不可：标题/描述/图/类目/重量/包裹尺寸/SKU/价格/
    含税价/库存/SKU 重量/标题长度）。"""
    issues: list[dict[str, str]] = []

    def check(condition: bool, code: str, message: str,
              severity: str = SEVERITY_ERROR) -> None:
        if condition:
            issues.append({"severity": severity, "code": code, "message": message})

    def number(value: Any) -> float:
        parsed = to_decimal(value)
        return float(parsed) if parsed is not None else 0.0

    title = first_text(info.get("title"))
    check(not title, "missing_title", "标题为空")
    if title and not (TITLE_MIN_LENGTH <= len(title) <= TITLE_MAX_LENGTH):
        check(True, "title_length",
              f"标题长度为 {len(title)}，不符合 {TITLE_MIN_LENGTH} 到 {TITLE_MAX_LENGTH} 字符",
              SEVERITY_WARNING)
    check(not info.get("notes"), "missing_notes", "商品描述为空")
    check(not all_main_images(info), "missing_images", "商品图片为空")
    check(not str(info.get("cid") or "").strip(), "missing_category", "类目为空")
    check(not info.get("weight") or number(info.get("weight")) <= 0,
          "missing_weight", "商品重量未填写或不大于 0")
    for field in ("packageLength", "packageWidth", "packageHeight"):
        check(not info.get(field) or number(info.get(field)) <= 0,
              f"missing_{field}", f"包裹尺寸字段 {field} 未填写或不大于 0")
    sku_map = info.get("skuMap") or {}
    check(not sku_map, "missing_sku", "SKU 为空")
    for sku_key, sku in (sku_map.items() if isinstance(sku_map, Mapping) else []):
        if not isinstance(sku, Mapping) or str(sku.get("isDelete", "0")) == "1":
            continue
        check(number(sku.get("price")) <= 0, "invalid_sku_price",
              f"SKU {sku_key} 价格不大于 0")
        if sku.get("priceIncludeVat") not in (None, ""):
            check(number(sku.get("priceIncludeVat")) <= 0, "invalid_sku_price_include_vat",
                  f"SKU {sku_key} 含税价不大于 0")
        check(number(sku.get("stock")) < 0, "invalid_sku_stock", f"SKU {sku_key} 库存小于 0")
        check(number(sku.get("weight")) <= 0, "missing_sku_weight",
              f"SKU {sku_key} 重量未填写或不大于 0")
    return issues


def detail_summary(response: Mapping[str, Any], *, detail_id: Any, shop_id: Any,
                   mode: str = "shop", category_path: str = "") -> dict[str, Any]:
    """GET /collect-box/{detailId} 的响应体（不含 payload 全量）。"""
    block = detail_block(response, mode)
    info = block["info"]
    if not info:
        raise errors.not_found(f"上游查无明细 {detail_id}（店铺 {shop_id}）",
                               detailId=str(detail_id), shopId=str(shop_id))
    if not block["ossMd5"]:
        raise errors.unprocessable("商品详情缺少 ossMd5，可能是妙手侧草稿不完整")
    expected_detail = info.get("detailId")
    if expected_detail not in (None, "") and str(expected_detail) != str(detail_id):
        raise errors.unprocessable("商品详情身份字段不一致（detailId）",
                                  expected=str(detail_id), actual=str(expected_detail))
    expected_shop = info.get("shopId")
    if mode == "shop" and expected_shop not in (None, "") and str(expected_shop) != str(shop_id):
        raise errors.unprocessable("商品详情身份字段不一致（shopId）",
                                  expected=str(shop_id), actual=str(expected_shop))

    images = main_images(info)
    details = detail_images(info)
    price_min, price_max = purchase_range(info)
    sku_count = len(active_skus(info))
    notes = info.get("notes")
    diagnostics = diagnose(info)
    ready = not any(item["severity"] == SEVERITY_ERROR for item in diagnostics)
    return {
        "detailId": str(detail_id),
        "shopId": str(shop_id),
        "mode": mode,
        "ossMd5": block["ossMd5"],
        "editModel": block["editModel"] or "shop",
        "title": first_text(info.get("title")),
        "site": str(block["info"].get("site") or ""),
        "cid": str(info.get("cid") or ""),
        "categoryPath": category_path,
        "language": str(info.get("language") or ""),
        "images": images,
        "imageCount": len(all_main_images(info)),
        "detailImages": details,
        "skuCount": sku_count,
        "skuProperties": sku_properties(info),
        "skus": sku_rows(info),
        "purchasePrice": {
            "min": _money(price_min),
            "max": _money(price_max),
            "currency": "CNY",
        },
        "weight": _text_or_none(info.get("weight")),
        "packageDimensions": {
            "length": _num_or_none(info.get("packageLength")),
            "width": _num_or_none(info.get("packageWidth")),
            "height": _num_or_none(info.get("packageHeight")),
        },
        "sizeChartUrl": first_text(info.get("sizeChart")) or None,
        "notes": notes if isinstance(notes, str) else "",
        "diagnostics": diagnostics,
        "readyToProcess": ready,
        "mainImageLimit": MAIN_IMAGE_LIMIT,
        "detailImageLimit": DETAIL_IMAGE_HARD_LIMIT,
    }


def _money(value: float | None) -> Any:
    if value is None:
        return None
    from core.utils import money as money_str

    return money_str(value)


def _text_or_none(value: Any) -> str | None:
    if value in (None, ""):
        return None
    return str(value)


def _num_or_none(value: Any) -> float | None:
    number = to_decimal(value)
    return float(number) if number is not None else None


# --- 入库 -----------------------------------------------------------------
def build_product(*, info: Mapping[str, Any], detail_id: Any, shop_id: Any,
                  account_id: int | None, shop_name: str = "", language: str = "",
                  category_id: int | None = None, category_name: str = "",
                  title: str = "", site: str = "") -> dict[str, Any]:
    """把 finish 后的 payload 变成 Product 字段字典（不含 ORM 会话操作）。"""
    validate_image_limits(info)
    images = main_images(info)
    details = detail_images(info)
    price_min, price_max = purchase_range(info)
    cid = str(info.get("cid") or "").strip()
    resolved_title = first_text(title, info.get("title"))
    # 上游采集偶尔只给占位标题（单个字母 "A"、纯符号、空白），或者商品在上游
    # 已被删除、拿不到真标题。这种标题存进库后运营在列表里认不出是哪件，
    # 所以先退到 oriTitle（原始货源标题）；连它也没有就明确标成「无标题」，
    # 让运营知道该删掉或重新采集，而不是看到一个看不出含义的占位字符串。
    if len(resolved_title.strip()) < 4:
        fallback = first_text(info.get("oriTitle"), info.get("sourceTitle"))
        if len(fallback.strip()) >= 4:
            resolved_title = fallback
        else:
            lang = str(language or info.get("language") or "").strip().lower()
            resolved_title = ("(untitled)" if lang in ("en", "ms", "vi", "id", "th")
                              else "（无标题）")
    return {
        "detail_id": str(detail_id),
        "shop_id": str(shop_id),
        "shop_name": shop_name,
        "account_id": account_id,
        "title": resolved_title[:TITLE_MAX_LENGTH],
        "language": language or str(info.get("language") or ""),
        "site": site or str(info.get("site") or ""),
        "cover": images[0] if images else (image_url(info.get("mainImgUrl")) or ""),
        "cid": cid,
        "category_id": category_id,
        "category_name": category_name,
        "images": images,
        "detail_images": details,
        "sku_properties": sku_properties(info),
        "sku_count": len(active_skus(info)),
        "price_min": price_min,
        "price_max": price_max,
        "price_currency": "CNY",
        "stock": total_stock(info),
        "payload": dict(info),
    }


def upsert_product(db: Session, account_id: int | None, fields: dict[str, Any], *,
                   warehouse_key: str) -> Product:
    """按 (account_id, detailId, shopId) upsert；重复保存保留认领状态与分组。"""
    query = db.query(Product).filter(Product.warehouse_key == warehouse_key)
    # warehouse_key is a legacy display key, not a global identity. Once two
    # Miaoshou accounts expose the same detail/shop pair, matching globally
    # would update another account's row (or raise MultipleResultsFound).
    if account_id is not None:
        query = query.filter(Product.account_id == account_id)
    product = query.one_or_none()
    if product is None:
        product = Product(warehouse_key=warehouse_key)
        db.add(product)
    else:
        # 命中已软删的那一行时必须先复活：删除是软删（deleted_at + status=archived），
        # 而这里按 warehouse_key 查是不带 deleted_at 条件的。如果不显式清掉，
        # 删掉商品再重新处理同一个 detailId:shopId 会返回 200、字段也都写进去了，
        # 但列表和详情都被 active_query 过滤掉——看起来就是「处理成功却找不到」。
        product.deleted_at = None
        if product.status in (None, "", "archived"):
            product.status = "ready"
    for key, value in fields.items():
        setattr(product, key, value)
    product.warehouse_key = warehouse_key
    from core.utils import now_ts

    product.updated_at = now_ts()
    if product.saved_at is None:
        product.saved_at = now_ts()
    if not product.status:
        product.status = "ready"
    # 乐观锁版本号：入仓/重复入仓都会整份覆盖 payload，是最典型的「静默覆盖」路径
    # （A 在改标题，B 重新入仓同一件，A 保存时把整份 payload 写回旧内容）。
    # 这里推进版本号，让 A 手上那份过期数据在下一次保存时被 409 拦住。
    product.revision = int(product.revision or 0) + 1
    db.flush()
    return product


def process_price(payload: Mapping[str, Any], *, template: Mapping[str, Any] | None,
                  exchange_rate: Any = None) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """按定价模板给 payload 重算售价（模板为空时原样返回）。"""
    if not template:
        return dict(payload), None
    try:
        priced, report = price_template.apply_template(payload, template, rate=exchange_rate)
    except price_template.PriceTemplateError as exc:
        raise errors.AppError(errors.TEMPLATE_INVALID,
                              f"定价模板不可用：{exc}", status=422,
                              details={"field": "template"}) from None
    return priced, report


# 已知类目 cid → 中文名。上游详情只给 cid 不给名字时用它兜底，
# 否则重量/包裹规格会一律按默认「鞋 1.2kg」判定（轮滑鞋 1.5kg 会被误拦）。
KNOWN_CATEGORY_NAMES: dict[str, str] = {
    # 2026-12-15：603171 是「舞鞋」（Kasut Menari）—— 妙手类目树里
    # 运动鞋(834696) 的**第一个孩子**就是它；原来这里写成「运动鞋」是把
    # 父级名写到了子类目上，界面看着像运动鞋、妙手那边其实是舞鞋。
    "603171": "舞鞋",
    # 603751 的正确名字是「跑步鞋」（本地类目表 name_cn）
    # 之前写成「鞋子」，导致卡片右下角显示的不是平台类目名。
    "603751": "跑步鞋",
    "836488": "轮滑鞋与溜冰鞋",
    "1000584": "运动拖鞋",
}

# 妙手类目树里有一批叶子的 nameChinese 本身就是英文（name_cn == name）——
# 2026-12-15 实测 **111 个**（水果类、家居类、Inline & Roller Skating…）。
# 卡片右下角直接显示 name_cn 就是英文，负责人：「你这个都要显示中文啊」。
# 这张表只在**展示层**用（不改 categories/products 表里的真值 ——
# 类目树同步时妙手会把 name_cn 重新写回英文）。
# 键 = 妙手给的 name_cn（英文名），值 = 中文展示名。
CATEGORY_CN_DISPLAY: dict[str, str] = {
    "Hand Sanitizers": "免洗洗手液",
    "Apples, Salak & Pears": "苹果、蛇皮果和梨",
    "Bananas": "香蕉",
    "Citrus": "柑橘",
    "Grapes": "葡萄",
    "Melons": "瓜类",
    "Mango": "芒果",
    "Lychee & Rambutan": "荔枝与红毛丹",
    "Durian": "榴莲",
    "Avocado": "牛油果",
    "Dragon Fruit": "火龙果",
    "Mangosteen": "山竹",
    "Jujube": "枣",
    "Berries": "莓果",
    "Peach": "桃",
    "Plum": "李子",
    "Kiwi": "猕猴桃",
    "Coconut": "椰子",
    "Pineapple": "菠萝",
    "Papaya": "木瓜",
    "Longan": "龙眼",
    "Wax Apple": "莲雾",
    "Jackfruit": "菠萝蜜",
    "Passion Fruit": "百香果",
    "Guava": "番石榴",
    "Star Fruit": "杨桃",
    "Pomegranate": "石榴",
    "Persimmon": "柿子",
    "Cherries": "樱桃",
    "Figs": "无花果",
    "Others (Fruits)": "其他水果",
    "Trade-in": "以旧换新",
    "Herbal Supplements": "草本保健品",
    "Blind box": "盲盒",
    "DVDs": "DVD 光盘",
    "VHS": "VHS 录像带",
    "Baking Tins & Molds": "烘焙模具",
    "Specialty Kitchen Utensils": "特色厨具",
    "Kitchen Linens": "厨房布艺",
    "Carpets & Rugs": "地毯",
    "Moth, Mold & Damp Proofing": "防蛀防霉防潮用品",
    "Rain Shoes & Covers": "雨鞋与鞋套",
    "Pants": "长裤",
    "Women's Suits": "女士西装套装",
    "Palazzo Pants": "阔腿裤",
    "Men's Boots": "男靴",
    "Men's Crossbody & Shoulder Bags": "男式斜挎包与单肩包",
    "Men's Wallets": "男式钱包",
    "Men's Clutches": "男式手拿包",
    "Women's Crossbody & Shoulder Bags": "女式斜挎包与单肩包",
    "Women's Clutches & Wristlets": "女式手拿包与手腕包",
    "Foot Treatments & Remedies": "足部护理用品",
    "Contact Lens Care Accessories": "隐形眼镜护理配件",
    "Intimate Washes & Wipes": "私处清洁与湿巾",
    "Pads, Liners & Protectors": "护垫与防护用品",
    "Hair Color": "染发",
    "BB & CC Creams": "BB霜与CC霜",
    "Makeup Fixing Spray": "定妆喷雾",
    "Blush": "腮红",
    "Equestrian": "马术用品",
    "Gym Bags": "健身包",
    "Sports Outerwear": "运动外套",
    "Cushions & Accessories": "坐垫及配件",
    "Hair Styling Tools": "美发造型工具",
    "Fashion Watch Accessories": "时尚手表配件",
    "Duvets & Sets": "被子与套装",
    "Bedspreads & Coverlets": "床罩与床盖",
    "Duvet Covers & Sets": "被套与套装",
    "Childrens' Bedding": "儿童床品",
    "Shirts & Vests": "衬衫与背心",
    "Sweaters & Hoodies": "毛衣与连帽衫",
    "Sweaters": "毛衣",
    "Training & Behavior Aids": "训练与行为辅助用品",
    "Hair Removal Devices": "脱毛仪",
    "CPU": "处理器",
    "Desk Organizers & Accessories": "桌面收纳与配件",
    "Deodorizing Sprays & Colognes": "除味喷雾与古龙水",
    "Pajamas & Loungewear": "睡衣与家居服",
    "Hair Extensions & Wigs Accessories": "接发与假发配件",
    "Swim shorts & trunks": "泳裤",
    "Swimdresses": "泳装裙",
    "Manual Transmission Motorcycles": "手动挡摩托车",
    "Automatic Transmission Motorcycles": "自动挡摩托车",
    "Electric Motorcycles": "电动摩托车",
    "Refrigerator Magnets": "冰箱贴",
    "Cards & Card Stock": "卡片与卡纸",
    "Nutrition & Health Care Supplies": "营养与保健用品",
    "Kitchen Scales": "厨房秤",
    "Body Sunscreen": "身体防晒",
    "Menstrual Cups & Discs": "月经杯与月经盘",
    "Soda Makers": "苏打水机",
    "Ice Makers": "制冰机",
    "Air Cooler": "冷风扇",
    "Micro SD Cards": "Micro SD 存储卡",
    "Gaming Furniture": "电竞家具",
    "Fresh Flowers": "鲜花",
    "Wedding Shoes": "婚鞋",
    "Toll Readers": "收费站读卡器",
    "Women's Fanny Packs & Belt Bags": "女式腰包与腰带包",
    "Men's Tote Bags": "男式托特包",
    "Men's Briefcases": "男式公文包",
    "Fashion Gloves": "时尚手套",
    "Cuff Links, Shirt Studs & Tie Clips": "袖扣、衬衫扣与领带夹",
    "Keychains": "钥匙扣",
    "Action Cameras & Accessories": "运动相机及配件",
    "GPS, Finders & Accessories": "GPS、定位器及配件",
    "Interior Moldings": "室内装饰线条",
    "Inline & Roller Skating": "直排轮滑鞋",
    "Tanning": "美黑",
    "Hair Oils & Treatments": "护发精油与护理",
    "CD": "CD 光盘",
}


def category_cn_display(name: str) -> str:
    """类目展示名：含中文原样返回；纯英文的用 CATEGORY_CN_DISPLAY 换成中文。"""
    text = str(name or "").strip()
    if not text:
        return ""
    if re.search(r"[\u4e00-\u9fff]", text):
        return text
    return CATEGORY_CN_DISPLAY.get(text, text)




# cid -> 类目中文名缓存。类目表是低频变更的字典表，一次进程号查一遍就够；
# category_label 在热路径上每件商品要调用好几次，不能每次都开 Session。
_CATEGORY_NAME_CACHE: dict[str, str] = {}


def _category_name_from_db(cid: str) -> str:
    """从本地类目表取类目中文名（带进程内缓存）。查不到返回空串。"""
    key = str(cid or "").strip()
    if not key:
        return ""
    cached = _CATEGORY_NAME_CACHE.get(key)
    if cached is not None:
        return cached
    name = ""
    try:
        from db.session import SessionLocal
        from models.category import Category

        db = SessionLocal()
        try:
            row = db.query(Category).filter(Category.cid == key).first()
            if row is not None:
                name = (getattr(row, "name_cn", "") or
                        getattr(row, "name", "") or "").strip()
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - 查表失败不该拖垮处理链
        return ""
    _CATEGORY_NAME_CACHE[key] = name
    return name

def category_label(info: Mapping[str, Any]) -> str:
    """类目展示名：优先平台中文名，其次英文名，最后按 cid 查表，再退回 cid。

    上游详情经常只给 cid、不给类目名（categoryName=None），这时退回
    「类目 836488」。但重量/包裹规格是按类目名判定的，拿不到名字就会
    一律按「鞋 1.2kg」处理，把轮滑鞋 1.5kg 这种正常重量判成异常。
    所以这里补一层 cid → 类目名 的已知映射兜底。
    """
    name_cn = first_text(info.get("categoryNameChinese"), info.get("cidNameCn"))
    name = first_text(info.get("categoryName"), info.get("cidName"))
    cid = str(info.get("cid") or "").strip()
    if name_cn or name:
        # 妙手有一批叶子的中文名本身就是英文（name_cn == name），
        # 展示前过一遍中文映射表（2026-12-15「都要显示中文」）。
        return category_cn_display(name_cn or name)
    known = KNOWN_CATEGORY_NAMES.get(cid)
    if known:
        return known
    # 再查本地类目表：这张表是从妙手同步下来的真实类目（name_cn 是中文名）。
    # 只靠上面的硬编码表覆盖不全，缺了的会退化成「类目 603751」这种，
    # 卡片右下角显示成一串数字（2026-11-12 负责人指出）。
    if cid:
        name_from_db = _category_name_from_db(cid)
        if name_from_db:
            return category_cn_display(name_from_db)
    return f"类目 {cid}" if cid else "未分类"


# 目标语言默认马来语（与老版一致）；妙手支持 ms/en/th/vi/zh
DEFAULT_LANGUAGE = "ms"


def translated_info(client, info: Mapping[str, Any], language: str = ""
                    ) -> tuple[dict[str, Any], dict[str, Any]]:
    """把商品文案翻译成目标语言（标题、描述、SKU 属性）。

    老版的核心步骤：1688 的标题是中文，直接上架等于没做本地化。翻译失败时
    保留原文并回报原因，不阻断入仓（少翻一次可以补，卡住整批不行）。
    """
    target = str(language or DEFAULT_LANGUAGE).strip() or DEFAULT_LANGUAGE
    try:
        response = client.translate_collect_item(dict(info), target_language=target,
                                                 translate_sku_property=True)
    except Exception as exc:  # noqa: BLE001 - 翻译失败不应阻断入仓
        return dict(info), {"translated": False, "language": target,
                            "error": f"{type(exc).__name__}: {exc}"[:160]}
    block = detail_block(response, mode="shop")
    merged = dict(info)
    for key in ("title", "description", "notes"):
        value = block["info"].get(key)
        if value:
            merged[key] = value
    # SKU 属性名与值（颜色/尺码）也要跟着翻
    props = block["info"].get("skuPropertyList")
    if props:
        merged["skuPropertyList"] = props
    # 商品属性（产地/性别/材质…）同理。上游翻了但这里不合并，
    # 覆盖检查就会报 productAttributes 缺失，把商品挡在保存之外。
    attributes = block["info"].get("productAttributes")
    if attributes:
        merged["productAttributes"] = attributes
    # 卖点短句同样是可翻译文本
    features = block["info"].get("keyProductFeatures")
    if features:
        merged["keyProductFeatures"] = features
    changed = sum(1 for k in ("title", "description") if merged.get(k) != info.get(k))
    return merged, {"translated": True, "language": target, "changedFields": changed}


# 中文颜色词表（与老版 shoe_workflow.COLOR_NAMES 对齐，含深浅前缀）
_COLOR_NAMES = (
    "咖啡", "卡其", "藏青", "米白", "乳白", "玫红", "酒红", "天蓝", "宝蓝", "墨绿",
    "军绿", "杏", "棕", "褐", "驼", "青", "黑", "白", "灰", "红", "橙", "黄",
    "绿", "蓝", "紫", "粉", "金", "银", "米",
)
_COLOR_TOKEN = re.compile(r"(?:浅|深|暗|亮|荧光)?(?:" + "|".join(_COLOR_NAMES) + r")色?")
_EN_COLORS = (
    "black", "white", "beige", "grey", "gray", "apricot", "nude", "pink", "red",
    "blue", "green", "brown", "khaki", "navy", "purple", "yellow", "orange",
    "silver", "gold", "cream", "coffee", "wine", "rose", "leopard", "camel",
    "ivory", "burgundy", "olive", "tan", "multicolor",
)
# 马来语颜色词（翻译后商品的属性值大量是马来语，审查 P2-5）
_MY_COLORS = (
    "hitam", "putih", "kelabu", "kelabu", "merah", "biru", "hijau", "kuning",
    "ungu", "oren", "jingga", "emas", "perak", "perang", "coklat", "krem",
    "merah jambu", "biru muda", "hijau muda",
)
_ALL_COLORS = tuple(dict.fromkeys(_EN_COLORS + _MY_COLORS))
_COLOR_ALT = "|".join(sorted(_ALL_COLORS, key=len, reverse=True))
_MODIFIER_ALT = "dark|light|deep|pale|bright|pastel|gelap|cerah|muda|tua"
_EN_COLOR_RE = re.compile(
    r"\b(?:(?P<mod>" + _MODIFIER_ALT + r")\s+)?(?P<color>" + _COLOR_ALT + r")\b", re.I)
# 无空格拼接词（Ankle-lengthpantsblack / Nine-pointstylenordicgray）：
# 颜色词出现在词尾，无法用 \b 命中，单独用后缀匹配兜底
_SUFFIX_COLOR_RE = re.compile(r"(" + _COLOR_ALT + r")$", re.I)


def clean_color(value: Any) -> str:
    """把供应商写的颜色收敛成可读名称。

    供应商导出常见 `Y18[beige]`、`Beige + Black [Two-Piece Set]`、`1987白色`
    这类写法。取不到颜色时返回原文（不抛错），避免整批卡在一个奇怪的颜色上。
    """
    original = str(value or "").strip()
    if not original:
        return ""
    text = re.sub(r"\s+", "", original)
    found_cn = _COLOR_TOKEN.findall(text)
    if found_cn:
        return "".join(dict.fromkeys(found_cn))
    found_en = list(_EN_COLOR_RE.finditer(original))
    if found_en:
        names: list[str] = []
        for match in found_en:
            color = match.group("color").capitalize()
            if match.group("mod"):
                color = f"{match.group('mod').capitalize()} {color}"
            if color not in names:
                names.append(color)
        return " ".join(names)[:40]
    suffix = _SUFFIX_COLOR_RE.search(original)
    if suffix:
        return suffix.group(1).capitalize()
    # 型号 / 编码 / 括号备注：原样返回，避免把 ABC123 改成 Abc123
    if re.search(r"\d", original) or re.search(r"[\[\]()（）]", original):
        return original[:40]
    if re.search(r"[A-Za-z]", original):
        return " ".join(w.capitalize() for w in original.split())[:40]
    return original[:40]


def clean_color_strict(value: Any) -> str:
    """严格版颜色清洗：认不出就抛 `color_service.ColorError`（审查 P0-3）。

    和上面的 `clean_color` 是刻意并存的两条路，不能合并：
      · `clean_color` 是「尽力抽取」，取不到就原样返回。它服务于展示类场景
        （列表页文案），宁可有噪音也不能让一行数据消失；
      · `clean_color_strict` 是「认不出就停」，服务于入仓/上架。颜色错了
        会在平台侧被拒，或者更糟——两个不同颜色被合并成一个 SKU 卖出去。
    实现在 `services/color_service.py`，这里只做转发：颜色常量与正则集中在
    那个模块，`warehouse_service` 下一轮接线时不必反向依赖 product_service。
    """
    from services.color_service import clean_color_strict as _strict

    return _strict(value)


def scan_violation_words(db: Session, text: str) -> list[dict[str, str]]:
    """按词库扫描标题/描述，返回命中项（供入仓时提示）。"""
    from services import word_service

    if not text:
        return []
    hits: list[dict[str, str]] = []
    for word, action in word_service.matched_words(text, word_service.matcher(db)):
        hits.append({"word": word, "action": action})
    return hits
