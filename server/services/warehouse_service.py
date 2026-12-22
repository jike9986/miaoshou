"""成品仓库：分页查询（含 facets）、详情、改类目/分组、删除、批量操作。

分类计数规则（硬性要求）：**自定义分组优先于平台类目**——一个商品只算一个
标签。有分组就计入分组桶，没有分组才计入平台类目桶，避免同一件商品被数两次。
"""
from __future__ import annotations

import logging
import hashlib
import re
import threading
import time
import zlib
from collections.abc import Iterable, Mapping
from copy import deepcopy
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import and_, false, func, or_, select
from sqlalchemy import update as sql_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core import errors
from core.constants import (
    DETAIL_IMAGE_HARD_LIMIT,
    MAIN_IMAGE_LIMIT,
    NEAR_LIMIT_RATIO,
    WAREHOUSE_MAX_ITEMS,
)
from core.utils import (
    money,
    now_ts,
    product_key,
)
from models.account import Account
from models.automation_run import AutomationRun, AutomationRunItem
from models.batch import Batch
from models.category import Category
from models.draft_mark import DraftMark
from models.group import Group
from models.image_job import ImageJob
from models.product import Product
from models.product_claim import ProductClaim
from models.publish_log import PublishLog
from models.setting import CUSTOM_CATEGORIES_KEY
from services import (
    category_service,
    gate_service,
    pre_save_check,
    setting_service,
    title_save_service,
    translation_coverage,
)
from services.miaoshou import MiaoshouClient, MiaoshouError

# 剩余容量低于总上限的这个比例时，界面该开始提醒「快满了」。
# 阈值统一在 core/constants.py 里（NEAR_LIMIT_RATIO），不在这里再定义一份：
# 这里曾经本地写过 `NEAR_LIMIT_RATIO = 0.1`，跟常量表的 0.8 相反 ——
# 同一个名字两个值，stats() 的 `total >= MAX * RATIO` 就会在「只装了 10%」
# 的时候就报「快满了」。两处只留一处，判定式与常量同源。

SORTS = {
    "savedDesc": (Product.saved_at.desc(), Product.id.desc()),
    "savedAsc": (Product.saved_at.asc(), Product.id.asc()),
    "priceAsc": (Product.price_min.asc(), Product.id.asc()),
    "priceDesc": (Product.price_min.desc(), Product.id.desc()),
    "titleAsc": (Product.title.asc(), Product.id.asc()),
}
STATUSES = {"ready", "claimed", "published", "archived"}
_SENSITIVE_PAYLOAD_KEY_PARTS = (
    "secret", "password", "token", "authorization", "credential", "cookie",
)
_MEMBER_PRIVATE_PAYLOAD_KEYS = {
    "accountid", "accountname", "operatorid", "owneroperatorid",
    "boundbyoperatorid",
}

logger = logging.getLogger(__name__)

# 商品正被另一个任务处理时，等多久再放弃（2026-12-05）。
#
# 一件商品正常处理 2~6 分钟（OCR 占 74%）。前端 300 秒超时后重试同一件时，
# 锁往往还没释放 —— 立刻报「正在处理中」会让用户以为出错了。
#
# 步长 15 秒、上限 5 分钟：够等到前一轮结束；再久说明前一轮真的卡住了，
# 那时报错是对的。注意每次重试之间要 rollback 把数据库连接还回池子，
# 否则等待本身会把连接池占干（2026-12-05 连接池耗尽事故的另一半原因）。
AUTOMATION_LOCK_WAIT_STEP = 15
AUTOMATION_LOCK_WAIT_SECONDS = 5 * 60


def _redact_payload(value: Any, *, member_view: bool = False) -> Any:
    if isinstance(value, dict):
        safe: dict[str, Any] = {}
        for key, item in value.items():
            normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if any(part in normalized for part in _SENSITIVE_PAYLOAD_KEY_PARTS):
                continue
            if normalized in {"appkey", "accesskey", "privatekey"}:
                continue
            if member_view and normalized in _MEMBER_PRIVATE_PAYLOAD_KEYS:
                continue
            safe[str(key)] = _redact_payload(item, member_view=member_view)
        return safe
    if isinstance(value, list):
        return [_redact_payload(item, member_view=member_view) for item in value]
    return value


# --- 序列化 ---------------------------------------------------------------
def _category_display_name(name: str) -> str:
    """类目展示名：含中文原样返回，纯英文的换成中文（2026-12-15「都要显示中文」）。"""
    from services.product_service import category_cn_display

    return category_cn_display(name)


def serialize(product: Product, *, account_name: str = "",
              include_payload: bool = False, operator_name: str = "",
              claim: ProductClaim | None = None,
              operator_id: int | None = None,
              member_view: bool = False,
              account_claim: dict[str, Any] | None = None,
              collected: dict[str, Any] | None = None,
              publish_log: PublishLog | None = None,
              published_shop_ids: list[str] | None = None,
              has_successful_publish: bool = False) -> dict[str, Any]:
    # 列表页图片**直接从 payload 现算**，不再读 `product.images` 这个缓存列
    # （2026-12-01 根因修复）。
    #
    # 负责人：「为什么成品仓库图片点击进去商品详情图片不是有吗为什么看不到，
    # 之后怎么避免」。
    #
    # 现场：255 件商品（罗蔓账号）
    #     payload.imgUrls = 9 张   ← 详情页读这个，有图
    #     product.images  = []     ← 列表页读这个，空的
    #
    # 图片在库里存了两份：payload 里的 `imgUrls` 是**真身**，
    # `product.images` / `cover` 是按 payload 算出来的**派生缓存列**。
    # 派生列靠各写入点手工同步，只要有一条路径改了 payload 忘了同步，
    # 两边就永久不一致 —— 详情页有图、列表页空白，用户看到「明明有图却看不到」。
    #
    # 「以后怎么避免」的答案是：**不要让列表依赖缓存列**。
    # 直接从 payload 算，多算一次 main_images 的开销可以忽略（纯内存过滤），
    # 却彻底消除了"忘记同步"这类 bug。派生列仍然保留（DB 查询、排序要用），
    # 但展示路径不再信任它。
    from services import product_fields

    derived = product_fields.derived_values(product.payload)
    images = derived["images"] or (
        product.images if isinstance(product.images, list) else [])
    quality_review_status, quality_review_reasons = _quality_review_summary(product)
    is_claimed = (bool(account_claim) if account_claim is not None else
                  (bool(claim) if operator_id is not None else bool(product.claimed)))
    claimed_at = (account_claim.get("at") if account_claim is not None else
                  (claim.claimed_at if claim else
                   (product.claimed_at if operator_id is None else None)))
    body: dict[str, Any] = {
        "id": str(product.id),
        "key": product.warehouse_key,
        "detailId": product.detail_id,
        "shopId": product.shop_id,
        "shopName": product.shop_name or "",
        "accountId": str(product.account_id) if product.account_id else None,
        "account": account_name,
        "title": product.title or "",
        "language": product.language or "",
        "site": product.site or "",
        "images": images,
        "image": images[0] if images else (derived["cover"] or product.cover or ""),
        # 列表页专用缩略图（200px）。取不到就空串，前端回退到原图。
        # 一张卡片只显示 200×200，加载 654 KB 原图纯属浪费带宽
        # （一页 20 件 = 13 MB，走的是服务器出口）。
        "imageThumb": _thumb_url_of(images[0]) if images else "",
        "imageCount": len(images),
        # 详情图同样现算，理由同 images（不再信任缓存列）
        "detailImageCount": len(derived["detail_images"] or []),
        "skuCount": int(product.sku_count or 0),
        # 包裹重量（kg）：卡片右下角要显示，不用为这一项再拉详情
        "weight": _payload_weight(product),
        "purchasePriceMin": money(product.price_min),
        "purchasePriceMax": money(product.price_max),
        "purchaseCurrency": product.price_currency or "CNY",
        "cid": product.cid or "",
        "categoryId": str(product.category_id) if product.category_id else None,
        # 妙手有一批叶子的中文名本身就是英文（Inline & Roller Skating…）。
        # 卡片右下角直接显示 product.category_name 就成了英文 ——
        # 负责人 2026-12-15：「你这个都要显示中文啊」。展示前过中文映射表，
        # 表在 product_service.CATEGORY_CN_DISPLAY（只改展示，不改库里的真值）。
        "categoryName": _category_display_name(product.category_name),
        "groupId": str(product.group_id) if product.group_id else None,
        "group": product.group_name or "",
        "savedAt": product.saved_at,
        "updatedAt": product.updated_at,
        # 最后改这件商品的人，给前端显示「14:32 由张三修改」。
        # 空字符串（不是 null）表示「不知道/老数据」：老库补列后这一列全是 NULL，
        # 前端只要判空串就能统一处理，不用区分 null 与 ""。
        # 人不在了（离职被删）也显示空——悬空的 id 查不出名字，比显示一个
        # 猜出来的名字诚实。
        "updatedBy": operator_name or "",
        # 乐观锁版本号。前端改完要把它原样带回来（PATCH 的 expectedRevision），
        # 服务端比对不上就 409 —— 这就是「两个人同时改同一件商品」的拦截点。
        "revision": int(product.revision or 0),
        "claimed": is_claimed,
        "claimedAt": claimed_at,
        "claimedShopId": (account_claim.get("shopId") if account_claim is not None else
                          (product.claimed_shop_id if operator_id is None else None)),
        "claimStatus": ("claimed" if account_claim else None) if account_claim is not None else (
            claim.status if claim else None),
        "legacyClaimed": bool(product.claimed),
        "collected": (collected if collected is not None else
                      (product.collected if isinstance(product.collected, dict) else {})),
        "salesLast30": int(product.sales_last_30 or 0),
        "stock": int(product.stock or 0),
        "status": (
            "published" if member_view and (has_successful_publish or
                (publish_log is not None and publish_log.status == "success")) else
            ("archived" if member_view and product.status == "archived" else
             ("claimed" if member_view and is_claimed else
              ("ready" if member_view else (product.status or "ready"))))
        ),
        "publishStatus": publish_log.status if member_view and publish_log else None,
        "publishShopId": publish_log.shop_id if member_view and publish_log else None,
        "publishedShopIds": published_shop_ids or [] if member_view else [],
        "skuProperties": product.sku_properties if isinstance(product.sku_properties, list) else [],
        "qualityReviewStatus": quality_review_status,
        "qualityReviewReasons": quality_review_reasons,
        # 产品标准标记：product_standard 判定「数据缺失必须重新采集」时
        # 会往 payload 里写这两个键。之前只留在 payload 里，列表和卡片都看不到，
        # 于是这类商品和正常商品长得一模一样，直到认领时才被静默跳过。
        # 提到顶层后前端才能在卡片上打标记、在筛选里单独找出来。
        "needsRecollect": bool(_payload_flag(product, "needsRecollect")),
        "needsRecollectReason": str(_payload_flag(product, "needsRecollectReason") or ""),
    }
    if include_payload:
        payload = product.payload if isinstance(product.payload, dict) else {}
        body["payload"] = _redact_payload(payload, member_view=member_view)
        body["qualityReview"] = product.quality_review
    # 成品仓库是跨学员共享的商品目录。学员可以看到并认领商品，
    # 但不能从返回体或筛选面板反推出商品最初绑定的妙手账号。
    if member_view:
        body["accountId"] = None
        body["account"] = ""
        body["collected"] = {}
    return body


def _payload_flag(product: Product, key: str) -> Any:
    """从商品 payload 里取一个标记字段（payload 可能不是 dict，统一兜底）。"""
    payload = product.payload if isinstance(product.payload, dict) else {}
    return payload.get(key)


def _positive_measure(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 and number < float("inf") else None


def _payload_weight(product: Product) -> float | None:
    """payload 里的包裹重量（kg）；没有或非法返回 None。给商品卡显示用。"""
    payload = product.payload if isinstance(product.payload, dict) else {}
    raw = payload.get("weight")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value != value or value <= 0 or value == float("inf"):
        return None
    return round(value, 3)


def _quality_review_summary(product: Product) -> tuple[str, list[str]]:
    review = product.quality_review
    if isinstance(review, dict) and review:
        try:
            verified_revision = int(review.get("verifiedRevision"))
        except (TypeError, ValueError):
            verified_revision = None
        if verified_revision == int(product.revision or 0):
            return "verified", []
        return "needs_review", ["stale_review"]

    payload = product.payload if isinstance(product.payload, dict) else {}
    reasons: list[str] = []
    weight = _positive_measure(payload.get("weight"))
    if weight is None:
        reasons.append("missing_weight")

    dimensions = [
        _positive_measure(payload.get(key))
        for key in ("packageLength", "packageWidth", "packageHeight")
    ]
    if any(value is None for value in dimensions):
        reasons.append("missing_dimensions")
    elif dimensions == [30, 20, 10]:
        # 老默认值：可能是「没按品类填」，仍提示一次
        reasons.append("default_dimensions")

    if not reasons:
        reasons.append("unverified")

    # 合理区间或品类默认值不能证明实物规格已核验；只认与当前版本关联的来源记录。
    return "needs_review", reasons


# 按品类给包裹规格。鞋子是鞋盒，服饰是软包装，尺寸差别很大；
# 用错规格会直接算错跨境运费（按体积重计费时差得更多）。
# 重量区间对应「这类商品正常打包后的实际重量」：
#   · 暴走鞋/轮滑鞋自带轮子与支架，比普通鞋沉，上限放到 1.5kg（负责人明确）；
#   · 普通运动鞋/帆布鞋 0.2~1.2kg；
#   · 服饰类软包装 0.1~1.0kg。
CATEGORY_PACKAGE_SPECS: dict[str, dict[str, Any]] = {
    # 轮滑/暴走/旱冰：整双含轮架与鞋盒，1.6~2.0kg 属正常（负责人 2026-11-05 确认），
    # 不能按普通鞋类 1.2kg 卡住。
    "暴走": {"length": 35, "width": 24, "height": 16, "weightRange": (0.3, 2.0)},
    "轮滑": {"length": 35, "width": 24, "height": 16, "weightRange": (0.3, 2.0)},
    "旱冰": {"length": 35, "width": 24, "height": 16, "weightRange": (0.3, 2.0)},
    "鞋": {"length": 33, "width": 22, "height": 12, "weightRange": (0.2, 1.2)},
    "服饰": {"length": 30, "width": 24, "height": 6, "weightRange": (0.1, 1.0)},
    "包": {"length": 32, "width": 24, "height": 10, "weightRange": (0.1, 1.2)},
    "配件": {"length": 20, "width": 15, "height": 8, "weightRange": (0.05, 1.0)},
}
DEFAULT_PACKAGE_SPEC = {"length": 30, "width": 20, "height": 10, "weightRange": (0.05, 1.2)}

# 重量为空时按品类补的默认值（负责人同意：不用人工填，自动补一个合理重量）。
CATEGORY_DEFAULT_WEIGHT: dict[str, float] = {
    "暴走": 0.8,
    "轮滑": 0.8,
    "旱冰": 0.8,
    "鞋": 0.6,
    "服饰": 0.3,
    "包": 0.4,
    "配件": 0.2,
}
DEFAULT_WEIGHT_KG = 0.6


def category_default_weight(category_name: Any) -> float:
    """重量为空时按品类给的默认重量（kg）。认不出品类就用通用 0.6kg。"""
    name = str(category_name or "").strip()
    for keyword, weight in CATEGORY_DEFAULT_WEIGHT.items():
        if keyword in name:
            return weight
    for keyword in ("裤", "衣", "裙", "袜", "帽"):
        if keyword in name:
            return CATEGORY_DEFAULT_WEIGHT["服饰"]
    return DEFAULT_WEIGHT_KG


def category_min_weight(category_name) -> float:
    """Allowed lightest source weight (kg) for this category."""
    name = str(category_name or "").strip().casefold()
    for keyword, weight in CATEGORY_MIN_WEIGHT.items():
        if keyword.casefold() in name:
            return weight
    return WEIGHT_AUTO_MIN


def _weight_hard_max_for(category_name: Any = "", override: Any = None) -> float:
    """原重上限（kg）：优先用处理设置里配的值，没配才按品类。

    这个上限只比「上游原重」，重量增量不算在内 —— 增量是发给平台的报价参数，
    跟「采集重量是否填错」是两件事，混在一起会让正常重量被误拦
    （2026-11-09 负责人明确）。
    """
    if override not in (None, ""):
        try:
            value = float(override)
            if WEIGHT_LIMIT_RANGE[0] <= value <= WEIGHT_LIMIT_RANGE[1]:
                return value
        except (TypeError, ValueError):
            pass
    spec = category_package_spec(category_name)
    if spec:
        # 品类表里的值也统一抬到 1.5 下限：老表里普通鞋给的是 1.2，
        # 会把 1.27kg 的厚底老爹鞋这种正常货拦下来（负责人 2026-11-09 定）。
        return max(WEIGHT_HARD_MAX, float(spec["weightRange"][1]))
    return WEIGHT_HARD_MAX


def category_package_spec(category_name: Any) -> dict[str, Any] | None:
    """按品类名给出包裹规格（长宽高 + 合理重量区间）。

    类目名是中文自由文本（「成品鞋」「运动服饰」「瑜伽裤」…），按关键词归类；
    归不上就退到通用规格，避免把「认不出品类」当成异常一直挂着待核验。
    """
    name = str(category_name or "").strip()
    if not name:
        return dict(DEFAULT_PACKAGE_SPEC)
    for keyword, spec in CATEGORY_PACKAGE_SPECS.items():
        if keyword in name:
            return dict(spec)
    # 裤子/衣服类关键词兜底
    for keyword in ("裤", "衣", "裙", "袜", "帽"):
        if keyword in name:
            return dict(CATEGORY_PACKAGE_SPECS["服饰"])
    return dict(DEFAULT_PACKAGE_SPEC)


def account_names(db: Session) -> dict[int, str]:
    return {row.id: row.name for row in db.query(Account).all()}


def operator_names(db: Session) -> dict[int, str]:
    """operators.id → 显示名，供列表页一次性取名。

    一次查全表而不是每行 join：操作员就几个人，几十行；而列表页有 24~100 行
    商品，逐行查会把一次查询变成上百次。
    """
    from models.operator import Operator

    return {row.id: (row.name or "") for row in db.query(Operator).all()}


def _is_member(db: Session, operator_id: int | None) -> bool:
    if operator_id is None:
        return False
    from services import operator_service

    return operator_service.role_of(operator_service.get(db, operator_id)) == (
        operator_service.ROLE_MEMBER)


def _assert_member_account_access(db: Session, account_id: int | None,
                                  operator_id: int | None) -> None:
    if not _is_member(db, operator_id):
        return
    from services import account_service

    if not account_service.has_account_access(db, account_id, operator_id):
        raise errors.AppError(errors.FORBIDDEN,
                              "无权访问其他学员的仓库商品", status=403)


def _owned_account_ids(db: Session, operator_id: int):
    """Return accounts visible to one student, with legacy fallback scoped safely."""
    from services import account_service

    return account_service.visible_account_ids_for_member(db, operator_id)


def _source_owned_product_ids(db: Session, operator_id: int):
    # A run's original owner is not sufficient authorization after its Miaoshou
    # account binding has been revoked. Keep only results from accounts this
    # member can access now.
    from services import account_service

    account_ids = account_service.visible_account_ids_for_member(db, operator_id)
    return (db.query(AutomationRunItem.product_id)
            .join(AutomationRun, AutomationRun.id == AutomationRunItem.run_id)
            .filter(AutomationRun.owner_operator_id == operator_id,
                    AutomationRun.account_id.in_(account_ids),
                    AutomationRunItem.product_id.is_not(None)))


def _assert_member_product_access(db: Session, product: Product,
                                  operator_id: int | None) -> None:
    if not _is_member(db, operator_id) or not product.automation_result:
        return
    from services import account_service

    if (product.account_id is None
            or not account_service.has_account_access(
                db, product.account_id, int(operator_id))):
        raise errors.AppError(errors.FORBIDDEN,
                              "无权访问其他学员的自动化处理结果", status=403)
    source_run = (db.query(AutomationRunItem.id)
                  .join(AutomationRun, AutomationRun.id == AutomationRunItem.run_id)
                  .filter(AutomationRunItem.product_id == product.id,
                          AutomationRun.owner_operator_id == operator_id)
                  .first())
    if source_run is None:
        raise errors.AppError(errors.FORBIDDEN,
                              "无权访问其他学员的自动化处理结果", status=403)


def _apply_visible_groups(db: Session, query, viewer=None, *,
                          operator_id: int | None = None):
    """套用受限分组过滤：非管理员看不到 restricted 分组里的商品。

    ## 为什么抽成函数（2026-12-01）

    这个过滤原来只写在 `list_products` 里，`stats()` 没写 —— 于是同一个
    页面出现两个口径。实测：

        受限分组 group 1/2/3 = 3 + 6 + 10 = 19 件   ← 学员看不到
        其余商品                            = 480 件  ← 学员应该看到

        学员看到「全部 499」= 480 + 19，多算了那 19 件。

    界面上「全部 499」这个 chip 用的是 stats，全选也用同一份数据源，
    于是学员虽然**看不到**那 19 件，却能通过全选把它们选上。
    负责人：「学员账号虽然看不到隐藏的三个但是能在全选里面选择对应的
    鞋子啊，为什么能看到」。

    抽成一个函数，任何新的统计/列表口径都必须调它，否则又会漏。

    ## 两种调用方式都要支持

    `list_products` 里已经解析好了 `viewer`（完整 Operator，角色决定能不能
    看精品组）；`stats()` 手上只有 `operator_id`。两种都收。

    **注意 `viewer=None` 时仍然要过滤**：`group_access.visible_group_ids`
    对 None 返回「受限」，语义是「没有身份信息就没有特权」。抽函数时
    不能因为拿不到对象就放行 —— 那会让学员（或未鉴权调用）直接看到
    受限商品。第一版就是漏了这条，`test_member_list_excludes_restricted_products`
    立刻挂了。

    注意 `visible_group_ids` 返回的是**受限**分组 ID（学员看不到的那些），
    所以用 `notin_`。老代码把返回值叫 `visible` 是反的，容易读错方向。
    """
    from services import group_access, operator_service

    op = viewer
    if op is None and operator_id not in (None, ""):
        try:
            op = operator_service.get(db, operator_id)
        except Exception:  # noqa: BLE001 - id 非法或操作员已删除
            op = None
    restricted = group_access.visible_group_ids(db, op)
    if not restricted:
        return query
    return query.filter(or_(Product.group_id.is_(None),
                            Product.group_id.notin_(restricted)))


def _scope_member_products(db: Session, query, operator_id: int | None):
    if _is_member(db, operator_id):
        # automation_result=False 表示已进入共享成品仓库；此时不能按来源
        # account_id 过滤，否则老师入仓的成品会对其他学员完全消失。未入仓
        # 的自动化结果仅允许来源任务的学员看到。
        query = query.filter(or_(
            Product.automation_result.is_(False),
            Product.id.in_(_source_owned_product_ids(db, int(operator_id))),
        ))
    return query


def _claim_account_keys(db: Session, operator_id: int | None,
                        claim_account_id: Any = None) -> list[str] | None:
    member_view = _is_member(db, operator_id)
    if claim_account_id not in (None, ""):
        text = str(claim_account_id)
        if not text.isdigit():
            raise errors.validation("claimAccountId 须为数字", field="claimAccountId")
        account = db.get(Account, int(text))
        if account is None:
            raise errors.not_found("妙手账号不存在", accountId=text)
        _assert_member_account_access(db, account.id, operator_id)
        if member_view:
            return [f"operator:{operator_id}:account:{account.id}"]
        keys = [f"account:{account.id}"]
        if (account.name and
                db.query(Account.id).filter(Account.name == account.name).count() == 1):
            keys.append(account.name)
        return keys
    if member_view:
        owned_ids = _owned_account_ids(db, int(operator_id))
        # Accounts with no bindings is a legacy/unconnected context. Keep the
        # per-student ProductClaim state visible there; once an account is
        # selected, claim state is account-specific and comes only from a
        # confirmed collect-box import.
        if not owned_ids:
            return None
        return [f"operator:{operator_id}:account:{ident}" for ident in owned_ids]
    return None


def reconcile_member_claims(db: Session, *, operator_id: int,
                            account_id: Any) -> dict[str, int]:
    """Reconcile this member's saved claim markers with the live collect box.

    老师/管理员也会走到这里：前端在「仓库页加载」时会无条件核对一次，
    而角色刚被提升（member → teacher）的那一刻，浏览器里缓存的旧身份
    仍是 member，于是继续打这个接口。原先这里硬性要求 `_is_member`，
    老师一调就 403，界面弹出「无权访问该妙手账号，原有认领标记已保留」
    —— 用户看到的就是一个莫名其妙的报错，而且认领状态从此不再自动核对。

    正确语义：能不能访问这个妙手账号，取决于**账号绑定**，与角色无关。
    所以这里只校验归属；老师有绑定就照常核对。
    """
    from services import account_service, collect_box_service

    text = str(account_id or "")
    if not text.isdigit():
        raise errors.validation("accountId 须为数字", field="accountId")
    account = db.get(Account, int(text))
    if account is None:
        raise errors.not_found("妙手账号不存在", accountId=text)
    if not account_service.has_account_access(db, account.id, operator_id):
        raise errors.AppError(errors.FORBIDDEN, "无权访问该妙手账号", status=403)

    claim_key = f"operator:{operator_id}:account:{account.id}"
    products = _scope_member_products(
        db, active_query(db).filter(Product.automation_result.is_(False)), operator_id
    ).all()
    candidates: dict[tuple[str, str], list[Product]] = {}
    for product in products:
        collected = product.collected if isinstance(product.collected, dict) else {}
        marker = collected.get(claim_key)
        if not isinstance(marker, dict):
            continue
        detail_id = str(marker.get("detailId") or "")
        shop_id = str(marker.get("shopId") or "")
        if detail_id.isdigit() and shop_id.isdigit():
            candidates.setdefault((shop_id, detail_id), []).append(product)

    present: set[tuple[str, str]] = set()
    if candidates:
        from services.miaoshou import MiaoshouError

        client = account_service.account_client(account)
        try:
            for shop_id in {shop for shop, _ in candidates}:
                detail_ids = {detail for shop, detail in candidates if shop == shop_id}
                found = collect_box_service.verify_items_present(client, detail_ids, shop_id)
                present.update((shop_id, detail_id) for detail_id in found)
        except MiaoshouError as exc:
            raise account_service.map_upstream_error(exc) from None
        finally:
            client.close()

    cleared = 0
    for (shop_id, detail_id), rows in candidates.items():
        is_present = (shop_id, detail_id) in present
        for product in rows:
            collected = dict(product.collected or {})
            marker = collected.get(claim_key)
            if not isinstance(marker, dict):
                continue
            if is_present:
                claim_product(db, product.id, operator_id)
                continue
            collected.pop(claim_key, None)
            account_key = f"account:{account.id}"
            account_marker = collected.get(account_key)
            account_detail_id = str(account_marker.get("detailId") or "") if isinstance(
                account_marker, dict) else ""
            account_shop_id = str(account_marker.get("shopId") or "") if isinstance(
                account_marker, dict) else ""
            if account_detail_id == detail_id and account_shop_id == shop_id:
                collected.pop(account_key, None)
            product.collected = collected
            claim = db.query(ProductClaim).filter(
                ProductClaim.product_id == product.id,
                ProductClaim.owner_operator_id == operator_id,
            ).one_or_none()
            if claim is not None:
                claim.status = "released"
            bump_revision(product)
            cleared += 1

    return {"checked": sum(len(rows) for rows in candidates.values()),
            "present": sum(len(rows) for key, rows in candidates.items() if key in present),
            "cleared": cleared}


def _claim_expression(keys: list[str] | None):
    if keys is None:
        return None
    return or_(*(and_(Product.collected[key]["detailId"].as_string().is_not(None),
                      Product.collected[key]["detailId"].as_string() != "")
                 for key in keys)) if keys else false()


def _legacy_member_claim_expression(db: Session, operator_id: int):
    """Preserve legacy claims only for products not tied to an inaccessible account."""
    return db.query(ProductClaim.id).filter(
        ProductClaim.product_id == Product.id,
        ProductClaim.owner_operator_id == operator_id,
        Product.account_id.is_(None),
    ).exists()


def _claim_record(product: Product, keys: list[str] | None) -> dict[str, Any] | None:
    if keys is None:
        return None
    collected = product.collected if isinstance(product.collected, dict) else {}
    return next((value for key in keys if isinstance(value := collected.get(key), dict)
                 and value.get("detailId") not in (None, "")), {})


def _visible_collected(product: Product, keys: list[str] | None) -> dict[str, Any]:
    collected = product.collected if isinstance(product.collected, dict) else {}
    if keys is None:
        return collected
    return {key: collected[key] for key in keys if key in collected}


def _formal_publish_query(db: Session):
    # 认领日志可能由旧版写成 success，但它不是正式上架回执。
    marker = PublishLog.detail["claimOnly"].as_boolean()
    legacy_claim = db.query(Batch.id).filter(
        Batch.id == PublishLog.batch_id,
        Batch.settings["kind"].as_string() == "warehouse_claim",
    ).exists()
    return db.query(PublishLog).filter(~or_(
        marker.is_(True), and_(marker.is_(None), legacy_claim)))


def _latest_operator_publish_logs(db: Session, operator_id: int | None,
                                  product_ids: list[int],
                                  account_ids: list[int] | None = None
                                  ) -> dict[int, PublishLog]:
    if operator_id is None or not product_ids:
        return {}
    owned_accounts = (_owned_account_ids(db, operator_id)
                      if account_ids is None else account_ids)
    rows = (_formal_publish_query(db)
            .filter(PublishLog.operator_id == operator_id,
                    PublishLog.account_id.in_(owned_accounts),
                    PublishLog.product_id.in_(product_ids))
            .order_by(PublishLog.requested_at.desc(), PublishLog.id.desc()).all())
    latest: dict[int, PublishLog] = {}
    for row in rows:
        if row.product_id is not None:
            latest.setdefault(row.product_id, row)
    return latest


def _successful_operator_publish_shops(
    db: Session, operator_id: int | None, product_ids: list[int],
    account_ids: list[int] | None = None,
) -> dict[int, list[str]]:
    if operator_id is None or not product_ids:
        return {}
    owned_accounts = (_owned_account_ids(db, operator_id)
                      if account_ids is None else account_ids)
    rows = (_formal_publish_query(db).with_entities(PublishLog.product_id, PublishLog.shop_id)
            .filter(PublishLog.operator_id == operator_id,
                    PublishLog.account_id.in_(owned_accounts),
                    PublishLog.product_id.in_(product_ids),
                    PublishLog.status == "success").all())
    shops: dict[int, set[str]] = {}
    for product_id, shop_id in rows:
        if product_id is not None:
            published_shops = shops.setdefault(product_id, set())
            if shop_id:
                published_shops.add(str(shop_id))
    return {product_id: sorted(shop_ids) for product_id, shop_ids in shops.items()}


def active_query(db: Session):
    return db.query(Product).filter(Product.deleted_at.is_(None))


def resolve_product(db: Session, ident: Any, *, account_id: int | None = None) -> Product:
    """按数字 id 或 `{detailId}:{shopId}` 取商品；软删除视为不存在。

    Numeric warehouse ids are globally unique. A legacy ``detailId:shopId``
    key can now occur in multiple Miaoshou accounts, so callers with account
    context should pass ``account_id``. Older key-only callers receive a clear
    409 instead of an ORM ``MultipleResultsFound`` 500.
    """
    text = str(ident or "").strip()
    if not text:
        raise errors.validation("商品标识不能为空", field="id")
    query = active_query(db)
    if text.isdigit():
        product = query.filter(Product.id == int(text)).one_or_none()
    else:
        key_query = query.filter(Product.warehouse_key == text)
        if account_id is not None:
            product = key_query.filter(Product.account_id == account_id).one_or_none()
        else:
            matches = key_query.limit(2).all()
            if len(matches) > 1:
                raise errors.AppError(
                    errors.AMBIGUOUS_PRODUCT,
                    "商品键在多个妙手账号下重复，请使用仓库商品 ID",
                    status=409,
                    details={"warehouseKey": text, "hint": "useWarehouseId"},
                )
            product = matches[0] if matches else None
    if product is None:
        raise errors.not_found(f"仓库里没有商品 {text}", id=text)
    return product


# --- 列表 -----------------------------------------------------------------
def list_products(db: Session, *, page: int = 1, page_size: int = 24,
                  category_id: Any = None, cid: Any = None, group_id: Any = None,
                  group: str | None = None, q: str | None = None,
                  account_id: Any = None, status: str | None = None,
                  quality_status: str | None = None,
                  source_status: str | None = None,
                  claimed: bool | None = None, sort: str = "savedDesc",
                  operator_id: int | None = None,
                  claim_account_id: Any = None,
                  operator: Any = None,
                  ) -> dict[str, Any]:
    if page < 1:
        raise errors.validation("页码必须不小于 1", field="page", value=page)
    if not 1 <= page_size <= 1000:
        raise errors.validation("每页数量必须在 1 到 1000 之间", field="pageSize", value=page_size)
    if sort not in SORTS:
        raise errors.validation("排序方式无效", field="sort", value=sort)
    if status is not None and status not in STATUSES:
        raise errors.validation("状态筛选无效", field="status", value=status)
    if quality_status not in (None, "verified", "needs_review"):
        raise errors.validation("规格核验状态无效", field="qualityStatus", value=quality_status)
    if source_status not in (None, "missing", "present"):
        raise errors.validation("货源状态无效", field="sourceStatus", value=source_status)
    if q is not None and len(str(q)) > 64:
        raise errors.validation("搜索词不能超过 64 个字符", field="q")

    query = active_query(db).filter(Product.automation_result.is_(False))
    reviewed_revision = Product.quality_review["verifiedRevision"].as_integer()
    if quality_status == "verified":
        query = query.filter(Product.quality_review.is_not(None),
                             reviewed_revision == Product.revision)
    if source_status:
        # 货源链接存在 payload JSON 里（`sourceUrl` / `sourceItemId`）。
        #
        # 为什么用 json_extract 而不是取出来在 Python 里筛：这要参与分页，
        # 内存里筛会让 total 和页数全部错位。SQLite 与 PostgreSQL 都支持
        # json_extract（PG 上是 -> 的语法糖），一份表达式两边都能跑。
        #
        # 负责人 2026-11-23：「在前面全部状态这个筛选里面加上仅老师可见可用的
        # 一个，就是看哪些产品的货源链接没有或者失效的这种」。
        # 方言差异：SQLite 用 json_extract(col, "$.k")，PostgreSQL 用
        # col ->> 'k'（返回 text）。`func.json_extract` 在 PG 上不存在 —
        # 实测报 `function json_extract(json, character varying) does not exist`，
        # 所以按 dialect 分两套表达式。
        if db.bind.dialect.name == "postgresql":
            _url = func.coalesce(
                Product.payload.op("->>")("sourceUrl"),
                Product.payload.op("->>")("sourceItemId"),
            )
        else:
            _url = func.coalesce(
                func.json_extract(Product.payload, "$.sourceUrl"),
                func.json_extract(Product.payload, "$.sourceItemId"),
            )
        has_source = and_(_url.is_not(None), _url != "")
        query = query.filter(has_source if source_status == "present"
                             else ~has_source)
    elif quality_status == "needs_review":
        query = query.filter(or_(Product.quality_review.is_(None),
                                 reviewed_revision.is_(None),
                                 reviewed_revision != Product.revision))
    member_view = _is_member(db, operator_id)
    # 受限分组判权限要用完整操作员（角色决定能不能看精品组）。
    # 老调用方只传 operator_id，这里按需补查一次，避免改所有调用点。
    viewer = operator
    if viewer is None and operator_id not in (None, ""):
        from models.operator import Operator as _Operator

        viewer = db.get(_Operator, int(operator_id))
    account_claim_keys = _claim_account_keys(db, operator_id, claim_account_id)
    account_claim_expr = _claim_expression(account_claim_keys)
    owned_accounts = (([int(claim_account_id)] if claim_account_id not in (None, "") else
                       _owned_account_ids(db, int(operator_id))) if member_view else [])
    # 学员也能看到成品仓库的全部商品（负责人口径 2026-11-12：
    # 「学员也能看到成品仓库的全部东西，仓库就是给多个人导入采集箱用的」）。
    #
    # 原来这里对学员做账号归属校验（_assert_member_account_access），
    # 学员只能看自己绑定账号的商品，于是老师用别的账号入的 70 多件成品
    # 对学员完全不可见 —— 但成品仓库本来就是共享货源池，
    # 学员的用途是「从这里挑货导入自己的采集箱」，看不到就挑不了。
    #
    # 账号参数仍然接受（用于「认领状态」这类按账号区分的展示），
    # 但不再作为可见性门槛。真正的权限边界是 _scope_member_products：
    # 学员看得到所有成品（automation_result=False），
    # 未入仓的自动化结果仍只对来源学员可见。
    if member_view and account_id not in (None, ""):
        text = str(account_id)
        if not text.isdigit():
            raise errors.validation("accountId 须为数字", field="accountId")
    query = _scope_member_products(db, query, operator_id)
    # 受限分组（自营海外仓 / 海外仓定制款 / 精品）只对老师和管理员可见。
    #
    # 负责人 2026-11-19：「学员账号都看不到这三个分组也上不了这三个分组的鞋子」。
    # 这三组的成品走合作厂家、不走采购，拿货价是标高的，学员按它发出去
    # 看起来就是卖一件亏一件（实测这三组 18 件 100% 售价 < 拿货价）。
    #
    # 过滤放在 SQL 层而不是查出来再筛：分页总数、分组计数（facets）
    # 都要跟着一起变，只筛列表会导致「显示 20 件、总数 38 件」这种对不上的状态。
    query = _apply_visible_groups(db, query, viewer)
    if category_id not in (None, ""):
        cid_value = str(category_id)
        if cid_value.isdigit():
            query = query.filter(or_(Product.category_id == int(cid_value),
                                     Product.cid == cid_value))
        else:
            query = query.filter(Product.cid == cid_value)
    if cid not in (None, ""):
        query = query.filter(Product.cid == str(cid))
    if group_id not in (None, ""):
        text = str(group_id)
        if text.isdigit():
            query = query.filter(Product.group_id == int(text))
        else:
            query = query.filter(Product.group_name == text)
    if group:
        query = query.filter(Product.group_name == str(group))
    # 成品仓库列表**不按妙手账号过滤**（负责人口径 2026-11-12：
    # 「从自动化结果把鞋加入成品仓库之后怎么只显示这个了其他的都不显示了」）。
    #
    # 顶部账号下拉只是「用哪个账号的妙手接口」的选择器，不是仓库的数据边界 ——
    # 仓库里同时躺着罗蔓 / 蒋新宇 / 赖彩红三个账号入库的商品，
    # 切个账号就把其他账号的 71 件藏起来，运营会以为商品丢了。
    # 分组计数（facets）本来就不按账号过滤，两边不一致也会让人困惑。
    # 真需要按账号看的时候，搜索框里输入账号名对应的商品即可。
    # （member_view 学员视角的隔离逻辑不受影响 —— 那是权限边界，保留。）
    if status:
        if member_view and status == "published":
            own_success = _formal_publish_query(db).filter(
                PublishLog.product_id == Product.id,
                PublishLog.operator_id == operator_id,
                PublishLog.account_id.in_(owned_accounts),
                PublishLog.status == "success",
            ).exists()
            query = query.filter(own_success)
        elif not member_view and account_claim_expr is not None and status == "claimed":
            query = query.filter(account_claim_expr)
        elif not member_view and account_claim_expr is not None and status == "ready":
            query = query.filter(~account_claim_expr, Product.status != "archived")
        elif member_view and status == "claimed":
            own_success = _formal_publish_query(db).filter(
                PublishLog.product_id == Product.id,
                PublishLog.operator_id == operator_id,
                PublishLog.account_id.in_(owned_accounts),
                PublishLog.status == "success",
            ).exists()
            query = query.filter(account_claim_expr, ~own_success)
        elif member_view and status == "ready":
            own_success = _formal_publish_query(db).filter(
                PublishLog.product_id == Product.id,
                PublishLog.operator_id == operator_id,
                PublishLog.account_id.in_(owned_accounts),
                PublishLog.status == "success",
            ).exists()
            query = query.filter(~own_success, ~account_claim_expr,
                                 Product.status != "archived")
        else:
            query = query.filter(Product.status == status)
    if claimed is not None:
        if account_claim_expr is not None:
            query = query.filter(account_claim_expr if claimed else ~account_claim_expr)
        elif operator_id is None:
            query = query.filter(Product.claimed.is_(bool(claimed)))
        else:
            owned_claim = (_legacy_member_claim_expression(db, operator_id)
                           if member_view else db.query(ProductClaim.id).filter(
                               ProductClaim.product_id == Product.id,
                               ProductClaim.owner_operator_id == operator_id,
                           ).exists())
            query = query.filter(owned_claim if claimed else ~owned_claim)
    needle = str(q or "").strip()
    if needle:
        # Escape LIKE special characters so a literal search for "%" or "_"
        # doesn't become a wildcard and match everything.
        escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        query = query.filter(or_(Product.title.ilike(pattern, escape="\\"),
                                 Product.detail_id.like(pattern, escape="\\"),
                                 Product.category_name.ilike(pattern, escape="\\")))

    total = query.count()
    rows = (query.order_by(*SORTS[sort])
            .offset((page - 1) * page_size).limit(page_size).all())
    names = account_names(db)
    operators = operator_names(db)
    claims = {}
    if operator_id is not None and rows:
        claim_query = db.query(ProductClaim).filter(
            ProductClaim.owner_operator_id == operator_id,
            ProductClaim.product_id.in_([item.id for item in rows]),
        )
        if member_view and account_claim_keys is None:
            legacy_product_ids = [item.id for item in rows if item.account_id is None]
            claim_query = claim_query.filter(
                ProductClaim.product_id.in_(legacy_product_ids or [-1]))
        claims = {row.product_id: row for row in claim_query.all()}
    publish_logs = (_latest_operator_publish_logs(
        db, operator_id, [item.id for item in rows], owned_accounts) if member_view else {})
    successful_publish_shops = (_successful_operator_publish_shops(
        db, operator_id, [item.id for item in rows], owned_accounts) if member_view else {})
    items = [serialize(row, account_name=names.get(row.account_id or 0, ""),
                       operator_name=operators.get(row.operator_id or 0, ""),
                       claim=claims.get(row.id), operator_id=operator_id,
                       member_view=member_view, publish_log=publish_logs.get(row.id),
                       account_claim=_claim_record(row, account_claim_keys),
                       collected=_visible_collected(row, account_claim_keys),
                       published_shop_ids=successful_publish_shops.get(row.id, []),
                       has_successful_publish=row.id in successful_publish_shops)
             for row in rows]
    # stats 按当前列表的 account_id 过滤：多账号共用时，
    # 「已认领」显示的是当前账号的数字，不是全账号加总。
    stats_account_id: int | None = None
    if account_id not in (None, ""):
        try:
            stats_account_id = int(str(account_id))
        except (TypeError, ValueError):
            stats_account_id = None
    return {
        "items": items,
        "page": page,
        "pageSize": page_size,
        "total": total,
        "hasMore": page * page_size < total,
        "facets": facets(db, operator_id=operator_id),
        "stats": stats(db, account_id=stats_account_id, operator_id=operator_id,
                       account_claim_expr=account_claim_expr,
                       claim_account_id=claim_account_id),
    }


def _label_key(label: str) -> int:
    """分组名 → 稳定的伪 id（不能用内置 hash：PYTHONHASHSEED 会让跨进程不一致）。"""
    return -abs(zlib.crc32(str(label or "").encode("utf-8"))) % 100000


def _merge_same_name(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同名只出一条；count 相加。

    只有「涉及自定义标签（cid 为空）」的同名才合并。两个**真实平台类目**用同一个
    中文名是上游常态（不同 cid、同一中文），把它们并成一条会让其中一半商品失去
    按 cid 筛选的能力——那是比面板难看严重得多的损失，所以照旧各出一条。
    """
    order: list[str] = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        name = str(entry.get("name") or "").strip()
        if name not in grouped:
            grouped[name] = []
            order.append(name)
        grouped[name].append(entry)

    merged: list[dict[str, Any]] = []
    for name in order:
        items = grouped[name]
        if len(items) == 1:
            merged.append(dict(items[0], name=name))
            continue
        tagged = [item for item in items if not item.get("cid")]
        if not tagged:
            # 全是带 cid 的真类目：保留每一条，筛选才准
            merged.extend(dict(item, name=name) for item in items)
            continue
        head = dict(items[0])
        head["name"] = name
        head["count"] = sum(int(item.get("count") or 0) for item in items)
        # cid 取真类目那条的：比自定义标签的空 cid 有信息量
        for item in items:
            if item.get("cid"):
                head["cid"] = item["cid"]
                head["categoryId"] = item.get("categoryId")
                break
        merged.append(head)
    return merged


# --- 自定义分类标签（老版 warehouse.custom_categories）---------------------
# 老版把标签存成 warehouse-categories.json 里的名字数组。新版不引入运行时
# 文件：设置表本来就是「键 + 任意 JSON」，备份/迁移跟着 app.db 一起走。
# 上限 200 与仓库批量操作的上限同量级，防止面板被几千个标签撑爆。
CUSTOM_CATEGORY_MAX = 200
CUSTOM_CATEGORY_NAME_MAX = 30


def custom_categories(db: Session) -> list[dict[str, Any]]:
    """运营自定义的分类标签，独立于妙手 cid。

    读不到、读坏了（不是数组 / 数组里混了非字符串）一律当空：设置是用户可手改
    的，读坏就报错会让整个仓库面板打不开。
    """
    raw = setting_service.get(db, CUSTOM_CATEGORIES_KEY, None)
    if not isinstance(raw, list):
        return []
    names: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if name and name not in names:
            names.append(name)
    return [{"name": name, "cid": "", "count": 0} for name in names]


def _save_custom_categories(db: Session, names: list[str]) -> list[dict[str, Any]]:
    setting_service.put(db, CUSTOM_CATEGORIES_KEY, list(names))
    return custom_categories(db)


def add_custom_category(db: Session, name: Any) -> list[dict[str, Any]]:
    """加一个标签；同名不重复加（幂等），返回完整列表。

    幂等是给界面连点两下用的：第二次点不该报「已存在」，也不该出现两条。
    """
    text = str(name or "").strip()[:CUSTOM_CATEGORY_NAME_MAX]
    if not text:
        raise errors.validation("分类名不能为空", field="name")
    names = [item["name"] for item in custom_categories(db)]
    if text in names:
        return custom_categories(db)
    if len(names) >= CUSTOM_CATEGORY_MAX:
        raise errors.validation(f"自定义分类最多 {CUSTOM_CATEGORY_MAX} 个",
                                field="name", value=len(names))
    names.append(text)
    return _save_custom_categories(db, names)


def remove_custom_category(db: Session, name: Any) -> list[dict[str, Any]]:
    """删一个标签；不存在不报错（幂等，前端重复点删除不会被 404 打断）。"""
    text = str(name or "").strip()
    names = [item["name"] for item in custom_categories(db)]
    # 前缀截断过的名字也可能被传进来：先按原样匹配，再按截断后的形式匹配
    target = text[:CUSTOM_CATEGORY_NAME_MAX]
    remaining = [item for item in names if item != text and item != target]
    if len(remaining) == len(names):
        return custom_categories(db)
    return _save_custom_categories(db, remaining)


def rename_custom_category(db: Session, old: Any, new: Any) -> list[dict[str, Any]]:
    """改名：改名而不是「删旧加新」，商品行上的 categoryName 才能跟着对上。

    改成一个已存在的名字时按「合并」处理（旧名消失），否则列表里会出现
    两条同名标签，facets 还得再合一次。
    """
    old_text = str(old or "").strip()
    old_key = old_text[:CUSTOM_CATEGORY_NAME_MAX]
    new_text = str(new or "").strip()[:CUSTOM_CATEGORY_NAME_MAX]
    if not new_text:
        raise errors.validation("分类名不能为空", field="name")
    names = [item["name"] for item in custom_categories(db)]
    if old_key not in names:
        raise errors.not_found(f"自定义分类「{old_text}」不存在", name=old_text)
    if old_key == new_text:
        return custom_categories(db)
    updated: list[str] = []
    for name in names:
        if name == old_key:
            if new_text not in updated:
                updated.append(new_text)
            continue
        if name not in updated:
            updated.append(name)
    return _save_custom_categories(db, updated)


def facets(db: Session, *, operator_id: int | None = None) -> dict[str, Any]:
    """筛选面板计数：分组优先，未分组的商品才计入平台类目。

    运营自定义标签（`warehouse.customCategories`）也是类目维度的一条：商品的
    `categoryName` 等于某个自定义标签时计入该标签桶，`cid` 留空——自定义标签
    本来就没有平台 cid，塞个假 cid 会让前端拿去调类目接口。
    """
    visible = _scope_member_products(
        db, active_query(db).filter(Product.automation_result.is_(False)), operator_id)
    rows = (visible
            .with_entities(Product.group_id, Product.group_name, Product.cid,
                           Product.category_id, Product.category_name)
            .all())
    # 「全部」chip 的数字：facets 本来就按当前身份的全量算，与筛选条件无关，
    # 直接复用 rows 的长度，不必再查一次库。
    overall = len(rows)
    custom = custom_categories(db)
    custom_names = {item["name"] for item in custom}
    groups = {row.id: row for row in db.query(Group).all()}
    category_counts: dict[str, dict[str, Any]] = {}
    group_counts: dict[int, int] = {}
    uncategorized = 0
    for group_id, group_name, cid, category_id, category_name in rows:
        label = (group_name or (groups.get(group_id).name if group_id in groups else "")).strip()
        if group_id or label:
            key = int(group_id) if group_id else _label_key(label)
            group_counts[key] = group_counts.get(key, 0) + 1
            continue
        if not cid and not category_name and not category_id:
            uncategorized += 1
            continue
        plain = str(category_name or "").strip()
        if plain and plain in custom_names:
            # 独立桶：同名平台类目（带 cid）与自定义标签（无 cid）不能混成一条，
            # 否则面板上那一行的 cid 是真是假说不清，点下去筛出来的东西也不对。
            bucket = category_counts.setdefault(f"custom:{plain}", {
                "name": plain,
                "cid": "",
                "categoryId": None,
                "count": 0,
            })
            bucket["count"] += 1
            continue
        bucket_key = str(cid or category_id or category_name)
        bucket = category_counts.setdefault(bucket_key, {
            "name": category_name or (f"类目 {cid}" if cid else "未分类"),
            "cid": cid or "",
            "categoryId": str(category_id) if category_id else None,
            "count": 0,
        })
        bucket["count"] += 1

    # 一个商品都没有的自定义标签也要出现在面板上：标签是运营先建好、
    # 之后再往上面挂商品的，建完就消失会让人以为没保存成功。
    for item in custom:
        category_counts.setdefault(f"custom:{item['name']}", {
            "name": item["name"],
            "cid": "",
            "categoryId": None,
            "count": 0,
        })

    category_list = _merge_same_name(list(category_counts.values()))
    category_list.sort(key=lambda item: (-item["count"], item["name"]))
    if uncategorized:
        category_list.append({"name": "未分类", "cid": "", "categoryId": None,
                              "count": uncategorized})

    group_list: list[dict[str, Any]] = []
    # 学员看不到受限分组这些行（负责人 2026-11-19：这三个分组学员根本看不到）。
    # 商品行已经按 visible_group_ids 过滤掉了，但分组 chip 是按 Group 表渲染的，
    # 不过滤就会留下「精品 0」这种空壳文件夹 —— 等于告诉学员这三个组存在。
    from services import group_access, operator_service

    viewer = (operator_service.get(db, operator_id)
              if operator_id is not None else None)
    hidden_groups = group_access.visible_group_ids(db, viewer) or set()
    for row in sorted(groups.values(), key=lambda item: (item.sort, item.name)):
        if int(row.id) in hidden_groups:
            continue
        group_list.append({
            "id": str(row.id),
            "name": row.name,
            "color": row.color or "slate",
            "count": group_counts.get(row.id, 0),
        })
    # 有分组名但分组行已被删除的商品，仍要在面板里能筛到
    known = {row.name for row in groups.values()}
    for (_group_id, group_name, _cid, _cat_id, _cat_name) in rows:
        name = str(group_name or "").strip()
        if name and name not in known:
            known.add(name)
            group_list.append({"id": None, "name": name, "color": "slate",
                               "count": group_counts.get(_label_key(name), 0)})

    account_counts: dict[int | None, int] = {}
    for (acc_id,) in visible.with_entities(Product.account_id).all():
        account_counts[acc_id] = account_counts.get(acc_id, 0) + 1
    names = account_names(db)
    account_list = [] if _is_member(db, operator_id) else [
        {"accountId": str(acc_id) if acc_id else None,
         "name": names.get(acc_id or 0, "未标注"),
         "count": count}
        for acc_id, count in sorted(account_counts.items(), key=lambda item: -item[1])
    ]
    return {"categories": category_list, "groups": group_list, "accounts": account_list,
            "total": overall}


def stats(db: Session, *, account_id: int | None = None,
          operator_id: int | None = None, account_claim_expr: Any = None,
          claim_account_id: Any = None) -> dict[str, Any]:
    """仓库统计。传 account_id 时只数当前账号的商品——
    多账号共用一台机器时，「已认领 355 件」是全账号加总，用户分不清哪些是自己的。

    ## 2026-12-01：必须和 `list_products` 用同一套可见性口径

    负责人反馈：「学员账号虽然看不到隐藏的三个但是能在全选里面选择对应的
    鞋子啊，为什么能看到」，截图是「全部 499」。

    实测（`tools/probe_member_group_leak.py`）：

        学员 op=73 lee   stats 口径 = 499 件
                         list  口径 =  19 件
        差 480 件，全是受限分组（group 4/6/11/5/10）

    原因：`_scope_member_products` 只过滤「来源任务归属」，**没有分组过滤**；
    而 `list_products` 另有 `group_access.visible_group_ids`。
    于是计数（499）和列表（19）两个口径不一致，界面上「全部 499」这个
    chip 把学员根本看不到的 480 件算了进去 —— 全选用的是同一份数据源，
    于是隐藏商品能被选上。

    修法：这里补上与 `list_products` 相同的 `visible_group_ids` 过滤。
    漏掉任何一个统计口径都会重新出现这个洞。
    """
    base = active_query(db).filter(Product.automation_result.is_(False))
    member_view = _is_member(db, operator_id)
    if member_view:
        if account_id is not None:
            _assert_member_account_access(db, account_id, operator_id)
        base = _scope_member_products(db, base, operator_id)
        if account_claim_expr is None:
            account_claim_expr = _claim_expression(
                _claim_account_keys(db, operator_id, claim_account_id))
    # 受限分组过滤：与 list_products 保持一致（2026-12-01）。
    #
    # 不只对学员生效 —— `visible_group_ids` 自己会判断角色，
    # 老板/管理员拿到 None（不过滤），所以这里直接套用即可。
    base = _apply_visible_groups(db, base, operator_id=operator_id)
    # 对学员来说 account_id 只是当前发布账号的权限校验；共享成品的
    # 数量、容量和可认领目录不应因来源账号不同而被切掉。
    if account_id is not None and not member_view:
        base = base.filter(Product.account_id == account_id)
    total = base.count()
    return {
        "totalProducts": total,
        "totalClaimed": (
            base.filter(account_claim_expr).count() if account_claim_expr is not None else
            base.filter(Product.claimed.is_(True)).count() if operator_id is None else
            base.filter(_legacy_member_claim_expression(db, operator_id)
                        if member_view else db.query(ProductClaim.id).filter(
                            ProductClaim.product_id == Product.id,
                            ProductClaim.owner_operator_id == operator_id,
                        ).exists()).count()
        ),
        "totalPublished": (
            base.filter(_formal_publish_query(db).filter(
                PublishLog.product_id == Product.id,
                PublishLog.operator_id == operator_id,
                PublishLog.account_id.in_([int(claim_account_id)]
                    if claim_account_id not in (None, "") else
                    _owned_account_ids(db, operator_id)),
                PublishLog.status == "success",
            ).exists()).count() if member_view else
            base.filter(Product.status == "published").count()
        ),
        # 容量信息一起给出，界面才能在快满时提示。
        # 这是 `trim_overflow` 的替代方案，理由见那个函数的 docstring。
        "maxProducts": WAREHOUSE_MAX_ITEMS,
        "remaining": max(0, WAREHOUSE_MAX_ITEMS - total),
        "nearLimit": total >= WAREHOUSE_MAX_ITEMS * NEAR_LIMIT_RATIO,
    }


def _verified_automation_product_ids(db: Session):
    """「处理真的完成」的商品 id —— 入库时的校验依据。

    ## 2026-11-28 放宽：不再要求「有成功的自动化批次记录」

    负责人：「入库原本就需要手动看不需要这么严」。
    他点「加入成品仓库」这个动作本身就是人工复核 —— 人已经看过这批商品
    并决定入库了，再拿「有没有走自动化批次」当门槛就是多余的。

    原来的实现要求 `automation_run_items.process_status == 'succeeded'`，
    于是这些商品全部无法入库：

      · 走 `/process` 直接处理、没建批次的（10 件）；
      · 批次里因服务重启被标成 needs_review 但图片其实跑完了（11 件）；
      · 早期测试脚本第④步失败、商品落库了记录没写成的。

    实测 45 件「自动化结果」里只有 10 件能入库，负责人一点就报
    「部分商品没有对应的成功自动化处理记录，不能加入成品仓库」。

    ## 现在只校验「商品自己处理完了」

      1. `draft_verified_revision == revision` —— 草稿写回妙手并读回核验通过，
         这是「真的处理完了」的唯一凭证；
      2. 没有未完成的图片任务 —— 图片还在排队/提交中的不能入库，
         否则会把只翻了部分图的草稿搬进永久区。

    这两条都是商品自身的事实，与他用什么路径触发处理无关。
    """
    return (db.query(Product.id)
            .filter(
                Product.deleted_at.is_(None),
                Product.automation_result.is_(True),
                Product.draft_verified_revision == Product.revision,
                # ## 只拦「还在飞」的图片任务，不拦已经死掉的（2026-12-07）
                #
                # 原来这里判 `status != "ready"`，于是 `unknown` / `failed`
                # 这两个**终态**也被当成「没跑完」，商品永远进不了成品仓库。
                #
                # 现场：69 件自动化结果全部卡死在这条上。实测 pid=723 有
                # 3 个 `unknown`（消息「图片请求结果未知（RemoteProtocolError），
                # 未自动重试」），`image_service.refresh()` 刷了还是 unknown
                # —— 上游已经查不到那次请求的结果，这 3 张就是死了。
                # 而 `admit_automation_results` 因此拒绝整件商品，
                # 129 张里成了 126 张也进不去，等于**3 张死图冻死整件商品**。
                #
                # 这与项目既有的口径直接冲突：2026-11-26 已经定过
                # 「单张失败不作废整件」（见 collect_box 的注释）。
                # 图片那一侧不废整件，入库这一侧却废 —— 同一个原则两套做法。
                #
                # 现在只拦 `queued` / `submitted`（真正还在等结果）。
                # 已死的 unknown/failed 放行：商品带着「N 张未完成」入库，
                # 用户想让那几张重翻就单独重试，不该被冻住。
                ~db.query(ImageJob.id).filter(
                    ImageJob.product_id == Product.id,
                    ImageJob.status.in_(("queued", "submitted")),
                ).exists(),
                # 2026-12-16：**图片任务还没建**的空窗也要挡（现场 pid=1120
                # detailId=3611899451）：文字处理完成后（draft_verified_revision
                # == revision）到图片任务创建之间有约 60 秒，这 60 秒里
                # 上面两条都成立 —— 商品会带着**未翻译的原图**出现在自动化结果里。
                # 判据：同账号/详情的文字标记已 done、图片标记还没 done。
                ~db.query(DraftMark.id).filter(
                    DraftMark.account_id == Product.account_id,
                    DraftMark.detail_id == Product.detail_id,
                    DraftMark.shop_id == Product.shop_id,
                    DraftMark.text_done.is_(True),
                    DraftMark.image_done.is_(False),
                ).exists(),
            ))


def list_automation_results(db: Session, *, page: int = 1, page_size: int = 24
                            ) -> dict[str, Any]:
    if page < 1 or not 1 <= page_size <= 100:
        raise errors.validation("分页参数无效", field="page")
    query = (active_query(db).filter(Product.automation_result.is_(True))
             .filter(Product.id.in_(_verified_automation_product_ids(db))))
    total = query.count()
    rows = (query.order_by(Product.saved_at.desc(), Product.id.desc())
            .offset((page - 1) * page_size).limit(page_size).all())
    names = account_names(db)
    operators = operator_names(db)
    return {
        "items": [serialize(row, account_name=names.get(row.account_id or 0, ""),
                            operator_name=operators.get(row.operator_id or 0, ""))
                  for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
        "hasMore": page * page_size < total,
    }


def admit_automation_results(db: Session, ids: Iterable[Any], *,
                             group_id: Any = None) -> dict[str, Any]:
    """把自动化结果加入成品仓库，可同时指定入库分组（分类）。

    group_id 是成品仓库左侧的分组（负责人 2026-11-11 要求「入库可以选择
    当前仓库的分类入哪个分类」）。传 None 表示不分组。
    """
    wanted = list(dict.fromkeys(str(value).strip() for value in ids if str(value).strip()))
    if not wanted or len(wanted) > 100:
        raise errors.validation("请选择 1 到 100 件自动化处理结果", field="ids")
    products = [resolve_product(db, ident) for ident in wanted]
    product_ids = [product.id for product in products]
    verified_items = {
        row[0] for row in _verified_automation_product_ids(db)
        .filter(Product.id.in_(product_ids))
        .all()
    }
    # 已经在成品仓库里的商品：**不是**「未处理完成」（2026-12-01 终极修复）。
    #
    # ## 现场
    #
    # 负责人：「没有处理完成的为什么会出现在自动化结果这里，而且我看都处理
    # 完成了啊为什么还是报错」，截图报「选中的商品都还没处理完成（草稿未
    # 通过核验或图片还没跑完）」。
    #
    # 查库实证：那 19 件 `automation_result=False`、`group_name='雨鞋'`、
    # `draft_verified_revision == revision`、`images.completed=True` ——
    # **上一批已经成功加入成品仓库了**。
    #
    # 根因：`admit_automation_results` 用 `product.automation_result` 判断
    # 「这件是否处理完成」，但入库成功时这个字段会被置成 False（表示「不再
    # 属于待入库的自动化结果」）。于是：
    #
    #   入库成功 → automation_result=False → 再点入库 → 判定「未处理完成」
    #   → 全批 400 失败
    #
    # 同一个字段背了两个相反的含义，这就是「一大堆问题」的结构性原因。
    #
    # 现在：已经入库的商品单独归到 `alreadyIn`，既不算失败也不重复入库，
    # 前端提示「X 件已在成品仓库中」。既不误报，也不会把用户选的商品丢掉。
    already_in = [product.id for product in products
                  if not product.automation_result]
    pending = [product for product in products if product.automation_result]
    invalid = [product.id for product in pending
               if product.id not in verified_items]
    # 未处理完的商品**跳过**，不再整批拒绝（2026-12-01）。
    #
    # 负责人：「为什么加入一直失败」，选 13 件确认加入反复失败。
    # 原来是全有或全无：只要 1 件图片没跑完或草稿未核验，整批 400，
    # 用户不知道该去掉哪一件，只能一件件试。
    skipped = [str(pid) for pid in invalid]
    if skipped:
        logger.info("加入成品仓库跳过未处理完成的 %d 件：%s",
                    len(skipped), skipped[:10])
    products = [p for p in products
                if p.id not in set(invalid) and p.id not in set(already_in)]
    product_ids = [p.id for p in products]
    if not products:
        # 一件都不剩，但其中有已入库的 → 那不是错误，直接如实回报。
        if already_in:
            logger.info("加入成品仓库：%d 件已在仓库中，无需重复入库",
                        len(already_in))
            return {"added": 0, "ids": [], "groupId": None, "promoted": 0,
                    "skipped": skipped,
                    "alreadyIn": [str(pid) for pid in already_in]}
        raise errors.validation(
            "选中的商品都还没处理完成（草稿未通过核验或图片还没跑完），"
            "等处理完再加入成品仓库",
            field="ids", value=skipped)
    available = stats(db)["remaining"]
    if len(products) > available:
        raise errors.AppError("WAREHOUSE_FULL", "成品仓库容量不足",
                              status=409, details={"remaining": available})
    group = None
    if group_id not in (None, ""):
        try:
            gid = int(str(group_id).strip())
        except (TypeError, ValueError):
            raise errors.validation("分组 id 必须是数字", field="groupId") from None
        group = db.get(Group, gid)
        if group is None:
            raise errors.validation("分组不存在", field="groupId")
    for product in products:
        product.automation_result = False
        if group is not None:
            product.group_id = group.id
            product.group_name = getattr(group, "name", "") or ""
    db.flush()
    # 加入成品仓库 = 真正进仓，此刻才把图从临时区搬到永久区。
    #
    # 负责人 2026-11-21：
    #   「为什么这些自动化处理好的在自动化结果里面，我还没有从自动化结果里面
    #     把这些东西加入仓库，你就把图片从临时仓库加入永久仓库了，
    #     要是其中有哪些我不需要没加入成品仓库呢」
    #
    # 原来搬运发生在 `save_from_collect_box`（处理那一刻），所以没点
    # 「加入成品仓库」的商品，图已经躺在 products 永久区了。若用户最后决定
    # 不要这几件，永久区就留下了一批没人认领的图。
    #
    # 现在：处理阶段图留在 auto-temp（临时区，14 天自动清），
    # 只有这张调用（用户确认加入仓库）才 promote。删除自动化结果时
    # 图还留在临时区，会被正常清理，不会污染永久区。
    promote_moved = 0
    # 入库**不写回妙手草稿**（负责人口径 2026-12-01：「入库的不需要写回妙手草稿」）。
    #
    # 曾经（2026-11-28）在这里逐件调 `_push_payload_to_miaoshou`，理由是
    # promote 把图从 auto-temp 搬到 products 后，妙手草稿仍指着已被 unlink
    # 的临时地址，编辑页会裂图。代价是每件「读草稿 → save_shop → 读回核验」
    # 三次上游调用（限流 0.9s/次），实测每件 70~75 秒：
    #
    #     17:16:00 搬运图片 id=888 → 17:17:15 id=886 → 17:18:27 id=885
    #
    # 13 件 16 分钟，整批卡在一个 HTTP 请求里，前端超时 → 负责人看到
    # 「为什么加入一直失败」。
    #
    # 结论：成品仓库里的商品在**本地**已有正确的图片地址（promote 后就地
    # 更新了 payload / images / cover），后续认领、发布都读本地这一份，
    # 妙手那份草稿不再参与。所以这一步纯属白做 —— 直接不要。
    #
    # 入库现在只做本地动作：写库 + 搬文件，毫秒级完成。
    for product in products:
        try:
            # 必须 deepcopy：`dict(...)` 是浅拷贝，嵌套的 skuPropertyList /
            # attrValueList 里的 dict 还是**同一个对象**。promote 就地改那些
            # 嵌套 dict 时实际改的是 product.payload 本身，赋值回去时
            # SQLAlchemy 比较 == 发现内容相同 → 判定无变化 → 不生成 UPDATE，
            # 图片地址的改动全部丢失（2026-11-21 实测：fixed=250 但库里没变）。
            payload = (deepcopy(product.payload)
                       if isinstance(product.payload, dict) else {})
            if not payload:
                continue
            from services import image_upload

            report = image_upload.promote_payload_images(payload)
            moved = int(report.get("moved") or 0)
            # ## 无论有没有搬动，都要把包装字段同步回 payload（2026-12-07）
            #
            # 原来这里写的是 `if moved:` —— 只有搬动过才同步 cover/images。
            # 后果：`promote_to_product_zone` 一旦在本轮之前就把文件搬走了
            # （重跑、或上一轮搬成功但没同步列），本轮 `moved == 0`，
            # cover 永远停在旧地址。
            #
            # 现场：625 件成品里有 **75 件的 cover 列还指着 auto-temp**
            # （文件早已在 products）。serialize 恰好优先用 images[0]，
            # 所以界面没裂，但这列一旦被别处读取（导出、对账、后续修复脚本
            # 的引用保护）就会指向不存在的文件 —— 属于必须清掉的数据不一致。
            #
            # 现在只要 payload 里有 imgUrls 就同步，与 moved 无关。
            product.payload = payload
            main = payload.get("imgUrls")
            if isinstance(main, list) and main:
                images_now = [str(u) for u in main if u]
                if images_now:
                    if product.images != images_now:
                        product.images = images_now
                    if str(product.cover or "") != images_now[0]:
                        product.cover = images_now[0]
            if moved:
                promote_moved += 1
                logger.info("加入成品仓库搬运图片 id=%s moved=%s", product.id, moved)
        except Exception as exc:  # noqa: BLE001 - 搬运失败不阻断入库
            logger.warning("加入成品仓库搬运图片失败 id=%s：%s",
                           getattr(product, "id", "?"), exc)
    return {"added": len(products), "ids": [str(product.id) for product in products],
            "groupId": group.id if group is not None else None,
            "promoted": promote_moved,
            "skipped": skipped,
            "alreadyIn": [str(pid) for pid in already_in]}



# --- 详情 -----------------------------------------------------------------


def _push_payload_to_miaoshou(db: Session, product: Product,
                             payload: Mapping[str, Any]) -> bool:
    """把 payload 里的图片新地址写回妙手草稿。

    用于「入库搬运图片」之后：文件从 auto-temp 搬到了 products，
    妙手草稿里还是旧地址 → 平台取不到图 → 编辑页裂图。

    失败不影响入库（图已经搬好、地址已经在本地库里改对），只记日志，
    由 `sync_draft_images` 那类工具事后补推。
    """
    try:
        from services import account_service, product_service

        account = db.get(Account, product.account_id)
        if account is None:
            return False
        client = account_service.account_client(account)
        try:
            fresh = product_service.detail_block(
                client.shop_detail(product.detail_id, product.shop_id))
            # 只更新图片地址：pricing_enabled=False 表示不动价格
            # （入库时再算价会跟已有的入口冲突，负责人没要求重复算）。
            # _mark_account_id / _mark_language 传 0/"" 让它不重打文字标记。
            _save_processed_draft(
                client, detail_id=product.detail_id, shop_id=product.shop_id,
                oss_md5=fresh["ossMd5"], payload=dict(payload),
                original=fresh["info"],
                coverage=(payload.get("translation") or {}).get("coverage") or {},
                pricing_enabled=False)
        finally:
            client.close()
        logger.info("入库后已把图片新地址写回妙手 detailId=%s",
                    product.detail_id)
        return True
    except Exception as exc:  # noqa: BLE001 - 推不回去不影响入库
        logger.warning("入库后写回妙手失败 detailId=%s：%s",
                       getattr(product, "detail_id", "?"), exc)
        return False


def delete_automation_results(db: Session, ids: Iterable[Any]) -> dict[str, Any]:
    """从「自动化结果」列表删除记录。

    负责人口径 2026-11-12：「这里怎么没有删除」。
    语义是「这件不要了，从队列清掉」：
      · 删 AutomationRunItem + 关联 ImageJob（这些只是执行痕迹）；
      · 对应 Product（automation_result=True 的仓库行）一并软删除 ——
        它还没入成品仓库，留着也没意义；
      · **不动妙手草稿**（草稿还在采集箱，不影响再次处理）。
    """
    wanted = list(dict.fromkeys(str(v).strip() for v in ids if str(v).strip()))
    if not wanted or len(wanted) > 100:
        raise errors.validation("请选择 1 到 100 件自动化结果", field="ids")
    products = [resolve_product(db, ident) for ident in wanted]
    invalid = [str(p.id) for p in products if not p.automation_result]
    if invalid:
        raise errors.validation(
            "部分商品已加入成品仓库，请到商品列表里删除",
            field="ids", value=invalid)
    from models.image_job import ImageJob
    product_ids = [p.id for p in products]
    removed_jobs = (db.query(ImageJob)
                    .filter(ImageJob.product_id.in_(product_ids))
                    .delete(synchronize_session=False))
    removed_items = (db.query(AutomationRunItem)
                     .filter(AutomationRunItem.product_id.in_(product_ids))
                     .delete(synchronize_session=False))
    now = now_ts()
    for p in products:
        p.deleted_at = now
    db.flush()
    return {"deleted": len(products), "items": int(removed_items or 0),
            "jobs": int(removed_jobs or 0)}

def detail(db: Session, ident: Any, *, include_payload: bool = False,
           operator_id: int | None = None, claim_account_id: Any = None) -> dict[str, Any]:
    product = resolve_product(db, ident)
    _assert_member_product_access(db, product, operator_id)
    names = account_names(db)
    operators = operator_names(db)
    member_view = _is_member(db, operator_id)
    account_claim_keys = _claim_account_keys(db, operator_id, claim_account_id)
    owned_accounts = (([int(claim_account_id)] if claim_account_id not in (None, "") else
                       _owned_account_ids(db, int(operator_id))) if member_view else [])
    claim = None
    if operator_id is not None and (not member_view or account_claim_keys is None):
        claim_query = db.query(ProductClaim).filter(
            ProductClaim.product_id == product.id,
            ProductClaim.owner_operator_id == operator_id,
        )
        if member_view and account_claim_keys is None and product.account_id is not None:
            claim_query = None
        claim = claim_query.one_or_none() if claim_query is not None else None
    own_publish_log = (_latest_operator_publish_logs(
        db, operator_id, [product.id], owned_accounts).get(product.id) if member_view else None)
    successful_publish_shops = (_successful_operator_publish_shops(
        db, operator_id, [product.id], owned_accounts) if member_view else {})
    body = serialize(product, account_name=names.get(product.account_id or 0, ""),
                     include_payload=include_payload,
                     operator_name=operators.get(product.operator_id or 0, ""),
                     claim=claim, operator_id=operator_id,
                     member_view=member_view, publish_log=own_publish_log,
                      account_claim=_claim_record(product, account_claim_keys),
                      collected=_visible_collected(product, account_claim_keys),
                     published_shop_ids=successful_publish_shops.get(product.id, []),
                     has_successful_publish=product.id in successful_publish_shops)
    history_query = _formal_publish_query(db).filter(PublishLog.product_id == product.id)
    if member_view:
        history_query = history_query.filter(
            PublishLog.operator_id == operator_id,
            PublishLog.account_id.in_(owned_accounts),
        )
    history = history_query.order_by(
        PublishLog.requested_at.desc()).limit(20).all()
    jobs_query = db.query(ImageJob).filter(ImageJob.product_id == product.id)
    if member_view:
        jobs_query = jobs_query.filter(ImageJob.operator_id == operator_id)
    jobs = jobs_query.order_by(ImageJob.created_at.desc()).limit(20).all()
    return {
        "product": body,
        "publishHistory": [{
            "logId": str(row.id),
            "shopId": row.shop_id,
            "shopName": row.shop_name,
            "status": row.status,
            "reason": row.reason,
            "mode": row.mode,
            "requestedAt": row.requested_at,
            "finishedAt": row.finished_at,
            "platformItemId": row.platform_item_id,
        } for row in history],
        "imageJobs": [{
            "id": row.id,
            "source": row.source,
            "status": row.status,
            "reservedMilliyuan": int(row.reserved_milliyuan or 0),
            "filename": row.filename or None,
            "createdAt": row.created_at,
        } for row in jobs],
    }


def claim_product(db: Session, ident: Any, owner_operator_id: int) -> ProductClaim:
    product = resolve_product(db, ident)
    _assert_member_product_access(db, product, owner_operator_id)
    if product.automation_result:
        raise errors.validation("自动化结果加入成品仓库后才能认领", field="id")
    existing = db.query(ProductClaim).filter(
        ProductClaim.product_id == product.id,
        ProductClaim.owner_operator_id == owner_operator_id,
    ).one_or_none()
    if existing is not None:
        existing.status = "claimed"
        existing.claimed_at = now_ts()
        return existing

    row = ProductClaim(product_id=product.id, owner_operator_id=owner_operator_id)
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
        return row
    except IntegrityError:
        existing = db.query(ProductClaim).filter(
            ProductClaim.product_id == product.id,
            ProductClaim.owner_operator_id == owner_operator_id,
        ).one_or_none()
        if existing is None:
            raise
        return existing


# --- 写 -------------------------------------------------------------------
def apply_category(db: Session, product: Product, *, category_id: Any = None,
                   cid: Any = None, name: str | None = None,
                   set_category: bool = False, site: str = "") -> None:
    """改平台类目：cid 优先并回填 category_id；category_id=None 表示清空。"""
    if cid not in (None, ""):
        cid_text = str(cid).strip()
        row = category_service.find_by_cid(db, cid_text, site=site,
                                          account_id=product.account_id)
        if row is not None and not row.is_leaf:
            raise errors.AppError(errors.CATEGORY_NOT_LEAF,
                                  f"类目「{row.name_cn or row.name}」不是叶子类目，不能保存商品",
                                  status=422, details={"cid": row.cid, "path": row.path})
        product.cid = cid_text
        product.category_id = row.id if row is not None else None
        product.category_name = (str(name).strip() if name else
                                 (category_service.label_of(db, cid_text, site=site,
                                                            account_id=product.account_id)
                                  or f"类目 {cid_text}"))
        payload = product.payload if isinstance(product.payload, dict) else {}
        payload = dict(payload)
        payload["cid"] = cid_text
        product.payload = payload
        return
    if category_id not in (None, ""):
        text = str(category_id)
        if not text.isdigit():
            raise errors.validation("categoryId 必须是数字", field="categoryId", value=category_id)
        row = db.query(Category).filter(Category.id == int(text)).one_or_none()
        if row is None:
            raise errors.not_found(f"类目 {category_id} 不存在", categoryId=text)
        if not row.is_leaf:
            raise errors.AppError(errors.CATEGORY_NOT_LEAF,
                                  f"类目「{row.name_cn or row.name}」不是叶子类目，不能保存商品",
                                  status=422, details={"cid": row.cid, "path": row.path})
        product.category_id = row.id
        product.cid = row.cid
        product.category_name = str(name).strip() if name else (row.name_cn or row.name)
        payload = dict(product.payload or {})
        payload["cid"] = row.cid
        product.payload = payload
        return
    if set_category:
        product.category_id = None
        product.cid = ""
        product.category_name = ""


def apply_group(db: Session, product: Product, *, group_id: Any = None,
                set_group: bool = False) -> None:
    if set_group and group_id in (None, ""):
        product.group_id = None
        product.group_name = ""
        return
    if group_id in (None, ""):
        return
    text = str(group_id)
    if not text.isdigit():
        raise errors.validation("groupId 必须是数字", field="groupId", value=group_id)
    row = db.query(Group).filter(Group.id == int(text)).one_or_none()
    if row is None:
        raise errors.not_found(f"分组 {group_id} 不存在", groupId=text)
    product.group_id = row.id
    product.group_name = row.name


def bump_revision(product: Product) -> int:
    """写库前把版本号 +1（没有调用方版本号可比的路径用它）。

    所有会改商品行的路径都必须推进版本号：漏一处，那一处就成了「改了也不换
    版本」，别人手上的旧版本号还能继续通过校验 —— 防护直接破一个洞。

    只有拿不到 `expected_revision` 的写入方才用它（批量改、删除、采集箱落库、
    upsert、标题保存、改图）。能拿到版本号的路径用 `revision_guard`，
    它做的是**原子**条件更新，比这里的「内存 +1」强一个量级。
    """
    product.revision = int(product.revision or 0) + 1
    return product.revision


def _conflict(db: Session, product: Product, expected: int, actual: int,
              action: str) -> errors.AppError:
    """构造 409：把「谁改的、该怎么办」写进 hint。

    冲突信息里带上「上一次是谁改的」，是因为这条消息唯一的用处就是让运营知道
    该找谁对一下；只说「版本不对」等于让两个人互相猜。
    """
    last_editor = operator_names(db).get(product.operator_id or 0) or "另一个人"
    hint = f"这件商品在你{action}期间被 {last_editor} 改过，请刷新后重试"
    logger.info("版本冲突 product=%s expected=%s actual=%s by=%s",
                product.id, expected, actual, last_editor)
    return errors.revision_conflict(
        f"商品已被他人修改（当前版本 {actual}，你手上是 {expected}）",
        expected=expected, actual=actual, hint=hint)


def revision_guard(db: Session, product: Product, expected_revision: int | None,
                   *, action: str = "修改") -> None:
    """比对版本号，并在通过时**原子地**把它推到下一版。

    **`expected_revision=None` 表示「调用方没带版本号，这次不校验」**。
    这是刻意的向后兼容：老的调用方（脚本、探针、还没升级的前端）不带这个参数，
    不能因为它们不带就全部 400。代价必须说清楚 —— 不传 = 主动放弃这层保护，
    两个人同时改仍然会静默覆盖。前端每一次 PATCH 都应该带上它。
    这条路径仍然推进版本号（`bump_revision`），否则不传参数的写入方就能把
    别人手上的版本号「冻结」住，下一次他带版本号来反而是他赢。

    ── 为什么不能只在 Python 里 `if expected != product.revision: raise` ──
    那样有个致命的空档：

        A 读 revision=1 ──┐
        B 读 revision=1 ──┤  两个人都通过校验
        A 写 revision=2   │
        B 写 revision=2 ──┘  B 覆盖了 A，没人看到 409

    FastAPI 的同步路由跑在线程池里，两个人同时点保存就是这个时序，而且它
    只在「真的同时」时才出错 —— 用手点永远测不出来，上线以后偶尔丢一次改动。
    所以真正的判定交给了下面这条条件 UPDATE：SQLite 在 WAL 下写是串行的，
    `WHERE id=? AND revision=?` 只有一个人能改到行（rowcount=1），
    另一个必然拿到 rowcount=0。上面那次比较只是**快路径**（省掉一次
    UPDATE，也能在还没碰任何字段时就报错），判定权在数据库手里。
    """
    if expected_revision is None:
        bump_revision(product)
        return
    expected = int(expected_revision)
    actual = int(product.revision or 0)
    # 快路径：手上这一版和库里都不一样了，不必再发 UPDATE
    if expected != actual:
        raise _conflict(db, product, expected, actual, action)
    # 判定路径：条件更新。rowcount 为 0 说明在我们读完之后、写之前有人抢先改了。
    # 用 sql_update 而不是 update：本模块自己导出了一个 `def update(...)` 的业务
    # 函数，直接叫 update 的话这里的 SQLAlchemy 构造器会被它遮蔽成递归调用。
    result = db.execute(
        sql_update(Product)
        .where(Product.id == product.id, Product.revision == expected)
        .values(revision=expected + 1))
    if result.rowcount != 1:
        # 读回真实版本号再报，前端才知道该刷新到第几版
        latest = db.execute(
            select(Product.revision).where(Product.id == product.id)).scalar()
        raise _conflict(db, product, expected, int(latest or 0), action)
    # 让内存对象与库里一致：后续 flush 不会再把 revision 写回旧值，
    # 也不会因为「脏了」而多发一条没意义的 UPDATE。
    product.revision = expected + 1


def review_product_quality(db: Session, ident: Any, *, weight_kg: float,
                           package_length: float, package_width: float,
                           package_height: float, source: str, evidence: str,
                           operator_id: int, operator_name: str,
                           expected_revision: int) -> dict[str, Any]:
    """Persist verified measurements in publish fields and provenance separately."""
    from core.utils import now_ts

    product = resolve_product(db, ident)
    revision_guard(db, product, expected_revision, action="核验商品重量和尺寸")
    payload = dict(product.payload) if isinstance(product.payload, dict) else {}
    dimensions = {
        "packageLength": float(package_length),
        "packageWidth": float(package_width),
        "packageHeight": float(package_height),
    }
    payload["weight"] = float(weight_kg)
    payload.update(dimensions)
    product.payload = payload
    site = str(product.site or payload.get("site") or "")
    product.quality_review = {
        "verifiedRevision": int(product.revision or 0),
        "weightKg": float(weight_kg),
        "packageDimensions": dimensions,
        "source": source.strip(),
        "evidence": evidence.strip(),
        "site": site,
        "verifiedAt": now_ts(),
        "verifiedByOperatorId": operator_id,
        "verifiedByOperatorName": operator_name,
    }
    product.operator_id = operator_id
    # 重量/尺寸核验只改本地字段，不动妙手草稿，所以 draft_verified_revision 随版本号
    # 一起推进，避免商品从自动化结果列表消失（该列表要求两者一致）。
    if product.automation_result and product.draft_verified_revision is not None:
        product.draft_verified_revision = int(product.revision or 0)
    db.flush()
    return {"id": str(product.id), "revision": int(product.revision),
            "qualityReview": product.quality_review}


def update(db: Session, ident: Any, *, category_id: Any = None, cid: Any = None,
           name: str | None = None, group_id: Any = None, title: str | None = None,
           set_category: bool = False, set_group: bool = False,
           operator_id: int | None = None,
           expected_revision: int | None = None) -> dict[str, Any]:
    """PATCH /warehouse/{id}：改类目 / 分组 / 标题。

    `operator_id` 只用于「最后改的人」这一列（列表页显示「14:32 由张三修改」），
    不参与任何判定——这不是权限系统。

    `expected_revision` 是乐观锁：调用方带上自己读到的那一版版本号，服务端在
    任何写入之前比对。**不传（None）就不校验**，见 revision_guard 的说明。
    """
    if not any([set_category, set_group, title is not None]):
        raise errors.validation("至少提供一个要修改的字段（categoryId / cid / groupId / title）")
    product = resolve_product(db, ident)
    # 校验必须在任何字段赋值之前：放在后面就成了「已经改了才报错」，
    # 虽然事务会回滚，但中间状态会被 flush 出去，语义也不对。
    revision_guard(db, product, expected_revision)
    if cid not in (None, "") or set_category:
        apply_category(db, product, category_id=category_id, cid=cid, name=name,
                       set_category=set_category, site=product.site)
    if set_group:
        apply_group(db, product, group_id=group_id, set_group=True)
    if title is not None:
        text = str(title).strip()
        if not 1 <= len(text) <= 255:
            raise errors.validation("标题长度必须在 1 到 255 之间", field="title",
                                    value=len(text))
        # 老版 TitleEditor.save 会先 preview，标题里还剩待清理词就直接拒绝
        # （「标题仍含待清理词，请先自动清理并核对结果」）。这里保持同一道闸门：
        # 否则绕过界面清理就能把违规词落库，之后入仓一路带上去。
        from services import word_service as _words

        words = _words.matcher(db)
        _cleaned, removed = _words.clean_title(text, words)
        if removed:
            raise errors.validation(
                "标题仍含违规词，请先清理：" + "、".join(removed),
                field="title", value=removed)
        # review 类只提示不拦：老版要求「确认已核查」，界面点清理时已经过目。
        # 这里本来算了一个 review 列表却没人用（ruff F841），保留语义但不必求值。
        product.title = text
        payload = dict(product.payload or {})
        payload["title"] = text
        product.payload = payload
    product.operator_id = operator_id
    product.updated_at = now_ts()
    # 版本号不在这里推：revision_guard 已经把它原子地推到下一版了
    # （带 expected_revision 走条件 UPDATE，不带走内存 +1）。
    # 这里再来一次就会变成一次保存 +2，前端的版本号立刻过期。
    # 类目/分组/标题只改本地字段，不动妙手草稿，所以 draft_verified_revision
    # 随版本号一起推进，避免商品从自动化结果列表消失。
    if product.automation_result and product.draft_verified_revision is not None:
        product.draft_verified_revision = int(product.revision or 0)
    db.flush()
    names = account_names(db)
    operators = operator_names(db)
    return {
        "product": serialize(product, account_name=names.get(product.account_id or 0, ""),
                             operator_name=operators.get(product.operator_id or 0, "")),
        "facets": facets(db),
    }


def batch_category(db: Session, *, ids: Iterable[Any], category_id: Any = None,
                   cid: Any = None, name: str | None = None, group_id: Any = None,
                   set_category: bool = False, set_group: bool = False,
                   operator_id: int | None = None) -> dict[str, Any]:
    """批量改类目/分组，单事务，全成功或全失败。"""
    wanted = [str(item).strip() for item in ids if str(item or "").strip()]
    deduped = list(dict.fromkeys(wanted))
    if not deduped:
        raise errors.validation("请选择要修改的商品", field="ids")
    if len(deduped) > 200:
        raise errors.validation("一次最多修改 200 件商品", field="ids", value=len(deduped))
    if not (set_category or set_group):
        raise errors.validation("至少提供一个目标字段（categoryId / cid / groupId）")

    products: list[Product] = []
    missing: list[str] = []
    for ident in deduped:
        try:
            products.append(resolve_product(db, ident))
        except errors.AppError as exc:
            if exc.code == errors.NOT_FOUND:
                missing.append(ident)
                continue
            raise
    if missing:
        raise errors.not_found(f"有 {len(missing)} 件商品不存在，本次未做任何修改",
                               missing=missing)

    updated: list[dict[str, Any]] = []
    try:
        for product in products:
            if set_category:
                apply_category(db, product, category_id=category_id, cid=cid, name=name,
                               set_category=set_category, site=product.site)
            if set_group:
                apply_group(db, product, group_id=group_id, set_group=True)
            product.operator_id = operator_id
            product.updated_at = now_ts()
            # 批量改也要换版本：否则别人手上的旧版本号在批量操作后仍然有效，
            # 下一次单件保存会把这一批改动一起盖掉。
            bump_revision(product)
        db.flush()
    except Exception:
        db.rollback()
        raise
    for product in products:
        updated.append({
            "id": str(product.id),
            "cid": product.cid or "",
            "categoryId": str(product.category_id) if product.category_id else None,
            "categoryName": _category_display_name(product.category_name),
            "groupId": str(product.group_id) if product.group_id else None,
            "group": product.group_name or "",
        })
    return {
        "updated": len(updated),
        "requested": len(deduped),
        "failed": [],
        "products": updated,
        "facets": facets(db),
    }


def delete(db: Session, ident: Any) -> dict[str, Any]:
    """软删除；图片结果文件一并清理，发布记录保留并把 product_id 置 NULL。"""
    product = resolve_product(db, ident)
    running = (db.query(ImageJob)
               .filter(ImageJob.product_id == product.id,
                       ImageJob.status.in_(("queued", "submitted"))).count())
    if running:
        raise errors.busy(f"该商品还有 {running} 个图片任务在跑，请等待结束后再删除",
                          runningJobs=running)
    in_flight = (db.query(PublishLog)
                 .filter(PublishLog.product_id == product.id,
                         PublishLog.status == "processing").count())
    if in_flight:
        raise errors.busy(f"该商品还有 {in_flight} 条发布记录在处理中，请稍后再删除",
                          runningJobs=in_flight)

    files_removed = _remove_result_files(db, product)
    now = now_ts()
    product.deleted_at = now
    product.updated_at = now
    product.status = "archived"
    bump_revision(product)
    db.query(PublishLog).filter(PublishLog.product_id == product.id).update(
        {PublishLog.product_id: None}, synchronize_session=False)
    db.flush()
    return {
        "deleted": True,
        "id": str(product.id),
        "key": product.warehouse_key,
        "filesRemoved": files_removed,
        "stats": stats(db),
    }


# 进程内缓存：同一张图在一批商品里会被反复取指纹
_IMAGE_FP_CACHE: dict[str, str] = {}
_IMAGE_FP_LOCK = threading.Lock()
_IMAGE_FP_CACHE_LIMIT = 512


def _image_content_fingerprint(url: str) -> str:
    """取图片内容的指纹，用于「是不是同一张图」判断；取不到返回空串。

    ## 为什么不能拿 OCR 文字当判据（2026-11-26 实测）

    负责人：「正常sku这么多个颜色的图片肯定都是不一样的啊，可能是外面中文
    一样里面的鞋子颜色不一样，不可能只翻译一个啊」

    det 3563411743 的两张 SKU 图，OCR 文字逐字相同（同一个促销模板：
    「全新升级 / 做工更精致 / 穿着更舒适」），但画面：

        平均像素差 46.3/255
        差异 >30 的像素占 36.7%
        一个是黑鞋，一个是白鞋

    用文字判重 → 第二张永远不翻 → 全库 220 件有颜色维度的商品里
    210 件（95%）没有 SKU 翻译任务。

    ## 为什么用「缩小后 + 内容哈希」而不是原始字节哈希

    同一张图在不同位置可能是不同尺寸/格式（800x800 jpg vs 1254x1254 png，
    翻译服务还会放大），原始字节哈希永远对不上。这里缩到 32x32 灰度再
    量化成 6 级，容得下重编码/缩放，又足以区分「黑鞋 vs 白鞋」。

    ## 失败策略

    网络不通、Pillow 没装、图坏了 → 返回空串，调用方退回按 URL 去重。
    **绝不因为取不到指纹就漏翻一张图**。
    """
    text = str(url or "").strip()
    if not text.startswith(("http://", "https://")):
        return ""
    with _IMAGE_FP_LOCK:
        cached = _IMAGE_FP_CACHE.get(text)
    if cached is not None:
        return cached
    fingerprint = ""
    try:
        import io
        import urllib.request

        from PIL import Image

        request = urllib.request.Request(
            text, headers={"User-Agent": "AOHUANG-Fingerprint/1.0"})
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
            raw = response.read(8 * 1024 * 1024)
        with Image.open(io.BytesIO(raw)) as image:
            small = image.convert("L").resize((32, 32))
            # 量化到 6 级：抹掉 jpeg 压缩噪声与轻微缩放差异，保留画面结构
            pixels = bytes((value * 6) // 256 for value in small.getdata())
        fingerprint = hashlib.sha256(pixels).hexdigest()[:32]
    except Exception:  # noqa: BLE001 - 取不到就当没有，调用方退回 URL 判重
        fingerprint = ""
    with _IMAGE_FP_LOCK:
        if len(_IMAGE_FP_CACHE) >= _IMAGE_FP_CACHE_LIMIT:
            _IMAGE_FP_CACHE.clear()
        _IMAGE_FP_CACHE[text] = fingerprint
    return fingerprint


def select_translatable_images(
    payload: dict[str, Any], *, main_limit: int = MAIN_IMAGE_LIMIT,
    detail_limit: int = DETAIL_IMAGE_HARD_LIMIT, sku_limit: int = MAIN_IMAGE_LIMIT,
) -> dict[str, list[str]]:
    """对主图 / 详情图 / SKU 图做「本地 OCR 筛选 + 内容去重」，返回各类要翻译的源图。

    老版口径（用户在 2026-10-30 明确复述）：
      · 三类图各自最多 9 张；
      · 只把「含中文」的图拿出去翻译（keep = 无中文不翻，review = 没识别到文字也不翻）；
      · 内容相同（OCR 文字一致）的重复图只翻一张，其余重复位用同一张译文覆盖；
      · remove（厂家宣传）整张不翻。

    返回 {main:[...], detail:[...], sku:[...]}，值都是「代表图」URL，
    保持原顺序、同类内按 OCR 文字去重。任何一类 OCR 不可用时退化为
    该类全部图（宁可多翻，也不因 OCR 抖动漏翻含中文的图）。
    """
    from services import image_review_service, pre_save_check

    def _pick(urls: list[str], limit: int) -> list[str]:
        """先剔废图再截上限 —— 顺序不能反。

        负责人口径（2026-11-11）：12 张详情图不是直接取前 9 张。
        前期图里常夹厂家宣传图/尺码对照图，先截 9 张会把第 10、11 张的
        好图挡在门外，留下的 9 张里还混着废图。正确顺序：
          1. 全量 OCR 分类（不预截）
          2. 先剔 remove（厂家宣传/尺码图）
          3. 剩下去重 + 截上限（补进来的是后面的好图）
          4. 从候选里挑含中文的提交翻译
        """
        urls = list(dict.fromkeys(
            str(u) for u in urls if isinstance(u, str) and u.startswith("http")))
        if not urls:
            return []
        try:
            rows = image_review_service.analyze(urls, limit=len(urls))
        except Exception as exc:  # noqa: BLE001 - OCR 不可用退化为全部
            logger.warning("图片 OCR 筛选不可用，按全部提交翻译：%s", exc)
            return urls[:limit]
        by_url = {str(row.get("url") or ""): row for row in rows}
        failed_rows = [row for row in rows if row.get("error")]
        if rows and len(failed_rows) == len(rows):
            logger.warning(
                "图片 OCR 全部不可用（%s），本次按全部图提交翻译：%s",
                str(failed_rows[0].get("error"))[:80],
                failed_rows[0].get("reason") or "")
            return urls[:limit]
        # 先剔废图，再截上限
        survivors = [u for u in urls
                     if str((by_url.get(u) or {}).get("action") or "") != "remove"]
        candidates = survivors[:limit]
        picked: list[str] = []
        # 去重判据：**整张图的内容哈希**，不是 OCR 文字（2026-11-26 修）。
        #
        # 负责人当时的原话：
        #   「正常sku这么多个颜色的图片肯定都是不一样的啊，可能是外面中文一样
        #     里面的鞋子颜色不一样，不可能只翻译一个啊」
        #
        # 他说得对。原来的去重用的是 OCR 文字：
        #     if text in seen_text: continue
        # 而同一套促销模板套在不同颜色商品上，文字逐字相同（「全新升级 /
        # 做工更精致 / 穿着更舒适」），鞋子却一黑一白。实测 det 3563411743：
        #     两张 SKU 图 OCR 文字完全相同
        #     但画面平均像素差 46.3/255，差异>30 的像素占 36.7%
        # 于是第二张被 `continue` 掉，永远不提交翻译 ——
        # 全库 220 件有颜色维度的商品里，210 件（95%）从来没有 SKU 翻译任务。
        #
        # 真正的判据是「这两张图是不是同一张图」。按图片字节哈希判断：
        # 同一张图重复出现只翻一次（省钱），不同图哪怕文字一样也各翻各的。
        # 取不到字节（网络失败）时退回按 URL 判断，绝不因为拿不到图就漏翻。
        seen_images: set[str] = set()
        for url in candidates:
            row = by_url.get(url) or {}
            if row.get("error"):
                picked.append(url)
                continue
            action = str(row.get("action") or "")
            # review = OCR 一行字都没识别到。实测（2026-11-11，12 张详情图）
            # 这类图全是纯产品照，图上确实没有文字，不需要翻译。
            # 之前这里「照翻」是怕 OCR 漏识别深色底白字/艺术字，但代价是
            # 每件多翻 2-3 张纯产品图（每张 0.024 元），而实测 OCR 对中文
            # 的召回很稳（同一批 7 行中文全部识别到，置信度 0.98-1.0）。
            # 负责人口径：只翻有中文的图。
            if action == "review":
                continue
            if action != "translate":
                continue
            fingerprint = _image_content_fingerprint(url)
            if fingerprint:
                if fingerprint in seen_images:
                    continue  # 真的是同一张图，只翻一次
                seen_images.add(fingerprint)
            else:
                # 拿不到图内容：退回按 URL 去重（同一 URL 只翻一次）
                if url in seen_images:
                    continue
                seen_images.add(url)
            picked.append(url)
        return picked

    main_urls = list(payload.get("imgUrls") or [])
    detail_urls = pre_save_check.extract_detail_image_urls(payload.get("notes"))
    sku_urls = [item["url"] for item in sku_image_sources(payload)]

    return {
        "main": _pick(main_urls, main_limit),
        "detail": _pick(detail_urls, detail_limit),
        "sku": _pick(sku_urls, sku_limit),
    }


def _thumb_url_of(url: Any) -> str:
    """成品区图片地址 → 缩略图地址；不是成品区的返回空串（前端回退原图）。"""
    try:
        from services import image_upload

        return image_upload.thumb_url_of(str(url or ""))
    except Exception:  # noqa: BLE001 - 缩略图只是优化，取不到不影响列表
        return ""


def attach_image_translation(db: Session, product: Mapping[str, Any], *,
                             limit: int, source_images: list[str] | None = None,
                             source: str = "main", operator_id: int | None = None
                             ) -> dict[str, Any]:
    """把商品主图、SKU 图或详情图的翻译任务提交给图片服务。

    只做提交，不等结果：图片翻译是异步的（`GET /images/jobs/{id}` 查进度），
    入仓流程不能被它阻塞。真正失败也不回滚商品——文字已经处理好了，
    图片没翻上是「部分完成」，不是「这件商品废了」。

    返回结构里如实带 submitted/failed，界面显示的是这个数字，
    而不是商品自带几张图（那是「有几张图」，不等于「翻译了几张」）。

    `operator_id` 一路传到 image_service.translate：这里提交的图同样按张扣费，
    入仓带图翻译和单独去图片页翻译是同一笔账。
    """
    from services import image_service

    if source not in ("main", "detail", "sku"):
        raise errors.validation("source 只能是 main / detail / sku", field="source", value=source)
    images = list(dict.fromkeys(
        str(url) for url in (source_images or [])
        if isinstance(url, str) and url.startswith("http")))
    # 传入的 source_images 已经由 select_translatable_images 做过
    # 「OCR 只留含中文 + 内容去重」，这里直接按上限截取提交，不再重复 OCR。
    count = max(0, min(int(limit or 0), MAIN_IMAGE_LIMIT))
    selected = images[:count]
    source_name = {"main": "主图", "detail": "详情图", "sku": "SKU 图"}[source]
    if not selected:
        return {"requested": 0, "submitted": 0, "failed": 0, "jobs": [],
                "reason": f"没有可翻译的{source_name}"}

    items = [{"productId": str(product.get("id") or ""),
              "detailId": str(product.get("detailId") or ""),
              "source": source, "url": url} for url in selected]
    try:
        result = image_service.translate(db, {"items": items, "size": "1:1"},
                                        operator_id=operator_id,
                                        owner_operator_id=operator_id)
    except errors.AppError as exc:
        # 没配密钥（IMAGE_KEY_MISSING）或超预算：如实回报，不阻断入库
        logger.warning("图片翻译未提交：%s", exc.message if hasattr(exc, "message") else exc)
        return {"requested": len(selected), "submitted": 0, "failed": len(selected),
                "jobs": [], "reason": getattr(exc, "message", str(exc))}

    jobs = result.get("jobs") or result.get("items") or []
    submitted = sum(1 for job in jobs if str(job.get("status") or "") != "failed")
    return {
        "requested": len(selected),
        "submitted": submitted,
        "failed": len(selected) - submitted,
        "jobs": jobs,
        "batchId": result.get("batchId"),
    }


# --- 图片翻译结果写回 payload（P0） ---------------------------------------
# 老版 product_workflow 在图片翻译拿到结果后，把 `imgUrls` / `notes` /
# `skuPropertyList` 三处换成译文地址，再整份 payload 保存（第 1546-1554 行构造，
# 第 1928-1938 行落库）。新版此前只把结果留在 ImageJob.result_url（本地路径），
# 从不写回 payload，于是「花钱翻译过的图」永远跟着原始图发到上游——翻译等于白做。
#
# 上游只认 http(s) 公网地址：本地 `/api/v1/images/jobs/{id}/file` 它拿不到，
# 所以写回前必须先把本地结果文件传到图床（services/image_upload.upload_image，
# 与老版 _upload_once 是同一条路）。ImageJob 上没有公网 URL 字段，只能现传。

_IMAGE_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
# 同一张译文图会被反复写回（每次入仓都跑一遍），传过就不再传：
# 进程内缓存省掉重复的 SFTP/HTTP 往返；跨进程靠图床侧「同名同大小不重放」兜底。
_PUBLIC_URL_CACHE: dict[str, str] = {}
_PUBLIC_URL_LOCK = threading.Lock()
# 缓存上限：服务是长驻进程，条目只增不减会慢慢吃掉内存。
# 到顶就整体清空——重传一次的代价远小于无界增长。
_PUBLIC_URL_CACHE_LIMIT = 512
# 单张图上传的超时（秒）。入仓是同步流程，不能被一张图卡住好几分钟。
UPLOAD_TIMEOUT = 20


def _is_image_url(value: Any) -> bool:
    return isinstance(value, str) and bool(_IMAGE_URL_RE.match(value.strip()))


def sku_image_sources(item: Any) -> list[dict[str, Any]]:
    """枚举 SKU 里所有图片位置（老版 `_sku_image_sources`）。

    给出 `propertyIndex` / `valueIndex` / `imageIndex` 是「原位替换」的坐标：
    只有按位置写回，才能保证 SKU 顺序、平台 SKU 编码和译文文本一字不动。
    `supplementarySkuImageUrls` 在供应商数据里既可能是单个字符串也可能是列表，
    两种形态都要枚举到，否则「补充图」那一半永远翻不到。
    """
    # 也接受直接传 skuPropertyList 列表：调用方手上常常只有属性列表
    properties = (item.get("skuPropertyList") or []) if isinstance(item, Mapping) else (item or [])
    sources: list[dict[str, Any]] = []
    if not isinstance(properties, list):
        return sources
    for property_index, prop in enumerate(properties):
        if not isinstance(prop, Mapping):
            continue
        values = prop.get("attrValueList") or []
        if not isinstance(values, list):
            continue
        for value_index, value in enumerate(values):
            if not isinstance(value, Mapping):
                continue
            base_path = f"skuPropertyList[{property_index}].attrValueList[{value_index}]"
            # 三个图片字段都要枚举（2026-11-19 修）：
            #   imgUrl        —— 妙手老字段，主 SKU 图
            #   imageUrl      —— 妙手新字段，同一个图换了个名字
            #   imgUrls[]     —— 新字段的列表形态，一色多图
            # 只枚举 imgUrl 的后果实测：180 件成品仓商品里 95 件的图片
            # URL 永远停在 auto-temp 临时区（367 处 imgUrl 搬走了，
            # 但 339 处 imageUrl + 339 处 imgUrls[] 没搬），
            # 而 auto-temp 是 14 天自动清理的目录。
            for field in ("imgUrl", "imageUrl"):
                image_url = value.get(field)
                if _is_image_url(image_url):
                    sources.append({
                        "path": f"{base_path}.{field}",
                        "kind": field,
                        "url": str(image_url).strip(),
                        "propertyIndex": property_index,
                        "valueIndex": value_index,
                    })
            multi = value.get("imgUrls")
            if isinstance(multi, str):
                multi = [multi]
            if isinstance(multi, list):
                for image_index, url in enumerate(multi):
                    if _is_image_url(url):
                        sources.append({
                            "path": f"{base_path}.imgUrls[{image_index}]",
                            "kind": "imgUrls",
                            "url": str(url).strip(),
                            "propertyIndex": property_index,
                            "valueIndex": value_index,
                            "imageIndex": image_index,
                        })
            supplementary = value.get("supplementarySkuImageUrls")
            if isinstance(supplementary, str):
                supplementary = [supplementary]
            if not isinstance(supplementary, list):
                continue
            for image_index, url in enumerate(supplementary):
                if _is_image_url(url):
                    sources.append({
                        "path": f"{base_path}.supplementarySkuImageUrls[{image_index}]",
                        "kind": "supplementarySkuImageUrls",
                        "url": str(url).strip(),
                        "propertyIndex": property_index,
                        "valueIndex": value_index,
                        "imageIndex": image_index,
                    })
    return sources


def rewrite_sku_image_urls(properties: Any, replacements: Mapping[str, str]) -> Any:
    """按 URL 映射替换 SKU 图片地址（老版 `_rewrite_sku_image_urls`）。

    只动图片字段，`attrValueId` / `attrValue`
    这些翻译结果与平台主键必须原样保留——SKU ID 变了，平台侧就是另一件商品。
    deepcopy 后再改：入参是商品 payload 的一份引用，就地改会污染调用方
    手里「翻译前」的快照（预保存比对、回读校验都靠它）。

    **2026-11-19 修**：原来只处理 `imgUrl` + `supplementarySkuImageUrls`。
    但妙手新数据用的是 `imageUrl` 和 `imgUrls[]`（一色多图），
    这两个字段不替换的话，SKU 图地址永远停在 auto-temp 临时区，
    14 天后被清理就全变挂图。现在四个字段一起处理。
    """
    result = deepcopy(properties)
    if not isinstance(result, list):
        return result
    for prop in result:
        if not isinstance(prop, dict):
            continue
        values = prop.get("attrValueList") or []
        if not isinstance(values, list):
            continue
        for value in values:
            if not isinstance(value, dict):
                continue
            image_url = value.get("imgUrl")
            if isinstance(image_url, str):
                value["imgUrl"] = replacements.get(image_url, image_url)
            # imageUrl：妙手新字段名，与 imgUrl 是同一个图
            image_url2 = value.get("imageUrl")
            if isinstance(image_url2, str):
                value["imageUrl"] = replacements.get(image_url2, image_url2)
            # imgUrls：一色多图的列表形态
            multi = value.get("imgUrls")
            if isinstance(multi, list):
                value["imgUrls"] = [
                    replacements.get(url, url) if isinstance(url, str) else url
                    for url in multi
                ]
            elif isinstance(multi, str):
                value["imgUrls"] = replacements.get(multi, multi)
            supplementary = value.get("supplementarySkuImageUrls")
            if isinstance(supplementary, str):
                value["supplementarySkuImageUrls"] = replacements.get(supplementary, supplementary)
            elif isinstance(supplementary, list):
                value["supplementarySkuImageUrls"] = [
                    replacements.get(url, url) if isinstance(url, str) else url
                    for url in supplementary
                ]
    return result


def _replace_url_list(urls: Any, replacements: Mapping[str, str]) -> tuple[list[Any], int]:
    """保持顺序的一对一替换；返回 (新列表, 命中数)。"""
    if not isinstance(urls, list):
        return [], 0
    replaced: list[Any] = []
    hits = 0
    for url in urls:
        key = url.strip() if isinstance(url, str) else url
        if isinstance(key, str) and key in replacements:
            replaced.append(replacements[key])
            hits += 1
        else:
            replaced.append(url)
    return replaced, hits


def _public_result_url(job: ImageJob, uploader: Any = None) -> str:
    """把一个 ImageJob 的本地结果文件换成上游能访问的 HTTPS 地址。

    返回空串表示「这张图现在换不了」：文件不在本地、上传失败、图床没配。
    调用方据此把它记进 missing，让界面提示「还有 N 张没翻完」，
    而不是把本地路径塞给上游（那样上游取不到图，整件商品图片失效）。
    """
    # result_url 若已经是公网地址就直接用：历史数据/别的写入路径可能存了完整
    # URL，这时没必要再传一次（也传不了——本地没有对应文件）。
    remote = str(job.result_url or "").strip()
    if remote.startswith("https://"):
        return remote
    if not job.filename:
        return ""
    key = f"{job.id}:{job.filename}"
    with _PUBLIC_URL_LOCK:
        cached = _PUBLIC_URL_CACHE.get(key)
    if cached:
        return cached

    from core.config import get_settings

    target = get_settings().image_results_dir / job.filename
    try:
        if not target.is_file():
            return ""
    except OSError:
        return ""

    try:
        if uploader is not None:
            url = uploader(target)
        else:
            from services import image_upload

            # 处理阶段传 `zone="auto"`（临时区）。**不要改成 product**：
            # 负责人 2026-11-21 明确「要是其中有哪些我不需要没加入成品仓库呢」，
            # 图必须等人工点「加入成品仓库」时才搬运（见 admit_automation_results
            # 里的 promote_payload_images）。
            url = image_upload.upload_image(target, timeout=UPLOAD_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - 上传失败只降级，不能掀翻入仓
        # 只记类型不记内容：image_upload 的异常短语可能带服务器地址
        logger.warning("译文图上传失败 job=%s type=%s", job.id, type(exc).__name__)
        return ""
    if not isinstance(url, str) or not url.startswith("https://"):
        return ""

    # **上传完立刻验一次能不能访问**（2026-11-28 修）。
    #
    # `upload_image` 返回的是「它认为的地址」，不代表文件真的落盘了：
    # 拼接文件名与实际写入不一致、目录权限、磁盘满，都会让它返回一个
    # 404 的 URL。而妙手只认这个 URL —— 拿不到图就是整片裂图，
    # 且**处理流程显示成功**，人根本发现不了。
    #
    # 实测：100 件商品全部处理「成功」，妙手编辑页 1600+ 张图全裂。
    #
    # 这一步只发一个 HEAD，几十毫秒；拿不到 200 就记 missing，
    # 让界面显示「还有 N 张没传上去」，而不是静默发一个坏地址。
    if not _url_reachable(url):
        logger.warning("译文图上传后不可访问 job=%s url=...%s", job.id, url[-32:])
        return ""
    with _PUBLIC_URL_LOCK:
        if len(_PUBLIC_URL_CACHE) >= _PUBLIC_URL_CACHE_LIMIT:
            _PUBLIC_URL_CACHE.clear()
        _PUBLIC_URL_CACHE[key] = url
    return url


def _url_reachable(url: str, timeout: float = 5.0) -> bool:
    """HEAD 一下，确认这个公网地址真的能取到图。

    任何异常都当「不可访问」处理 —— 这里唯一的用处就是拦住坏地址，
    宁可多几次误判也不要往妙手写 404。
    """
    try:
        import httpx

        with httpx.Client(timeout=timeout, follow_redirects=True,
                          verify=False) as client:
            response = client.head(url)
            if response.status_code != 200:
                return False
            length = response.headers.get("content-length")
            if length is not None and int(length) < 1024:
                # 真实商品图不可能只有几百字节；这种是错误页/占位图
                return False
            return True
    except Exception:  # noqa: BLE001 - 连不上就当不可访问
        return False


def _payload_image_urls(payload: Mapping[str, Any]) -> list[str]:
    """列出 payload 里所有图片地址（主图 / 详情图 / SKU 图 / 尺码图 / 颜色图）。

    ## 2026-12-07：补上 colorMap
    #
    # 这个函数供 `apply_image_results` 做「分区等价映射」用 ——
    # 入库把图从 auto-temp 搬到 products，URL 变了，只能靠它的结果
    # 把「payload 里的新地址」补进 replacements，否则译文写回全部失配。
    #
    # 漏了 colorMap 的直接后果：颜色图永远是原图（实测 pid=853 七个颜色全漏）。
    # 同一个字段在 `referenced_temp_names`（2026-12-01）和
    # `promote_payload_images`（同一天）也各漏过一次 —— 这是第三次，
    # 三处现在都覆盖到了。
    """
    urls: list[str] = []
    main = payload.get("imgUrls")
    if isinstance(main, list):
        urls.extend(str(u) for u in main if isinstance(u, str))
    urls.extend(pre_save_check.extract_detail_image_urls(payload.get("notes")))
    for item in sku_image_sources(payload):
        url = str(item.get("url") or "")
        if url:
            urls.append(url)
    chart = payload.get("sizeChart")
    if isinstance(chart, str) and chart:
        urls.append(chart)
    color_map = payload.get("colorMap")
    if isinstance(color_map, dict):
        for entry in color_map.values():
            if isinstance(entry, str) and entry:
                urls.append(entry)
            elif isinstance(entry, dict):
                for field in ("imgUrl", "imageUrl"):
                    v = entry.get(field)
                    if isinstance(v, str) and v:
                        urls.append(v)
                multi = entry.get("imgUrls")
                if isinstance(multi, list):
                    urls.extend(str(u) for u in multi if isinstance(u, str))
                elif isinstance(multi, str) and multi:
                    urls.append(multi)
    return list(dict.fromkeys(urls))


def apply_image_results(db: Session, product: Product, payload: Any, *,
                        uploader: Any = None,
                        job_ids: list[str] | None = None) -> dict[str, Any]:
    """把已完成的图片翻译结果写回商品 payload（老版第 1928-1938 行的移植）。

    返回 `{replaced, main, detail, sku, missing}`：
      · `replaced` 是三处命中数之和；`main` / `detail` / `sku` 分别计数；
      · `missing` 是「有翻译任务但这次拿不到译文地址」的原始 URL，
        界面据此提示「还有 N 张没翻完」，而不是静默发原图。

    任何一步失败都只降级成本次不回写（replaced=0 + error 说明）：
    图片没翻完是常态，不能因为图片把整件商品的入仓废掉。
    """
    report: dict[str, Any] = {"replaced": 0, "main": 0, "detail": 0, "sku": 0,
                              "missing": [], "error": ""}
    if not isinstance(payload, dict):
        report["error"] = "payload 不是对象，跳过图片结果回写"
        return report
    product_id = getattr(product, "id", None)
    if product_id in (None, ""):
        # 还没落库的行没有 id，ImageJob.product_id 无从对应
        report["reason"] = "商品还没有 id，跳过图片结果回写"
        return report

    try:
        query = db.query(ImageJob).filter(ImageJob.product_id == product_id)
        if job_ids is not None:
            query = query.filter(ImageJob.id.in_(job_ids))
        jobs = query.order_by(ImageJob.created_at.asc()).all()
    except Exception as exc:  # noqa: BLE001 - 查库失败也不能掀翻入仓
        logger.warning("读取图片任务失败 product=%s type=%s", product_id, type(exc).__name__)
        report["error"] = "读取图片任务失败，本次未写回译文图"
        return report

    replacements: dict[str, str] = {}
    missing: list[str] = []
    try:
        for job in jobs:
            source = str(job.source_url or "").strip()
            if not _is_image_url(source):
                continue
            # 只认「真的有结果」的任务：filename 且文件在，或至少有 result_url。
            # 提交失败 / 还在排队的任务不该被当成译文。
            if not job.filename and not job.result_url:
                if source not in missing:
                    missing.append(source)
                continue
            target = _public_result_url(job, uploader)
            if target:
                replacements[source] = target
            elif source not in missing:
                missing.append(source)
    except Exception as exc:  # noqa: BLE001 - 查任务/上传失败都只降级
        logger.warning("图片结果收集失败 product=%s type=%s", product_id, type(exc).__name__)
        report.update({"missing": missing,
                       "error": f"图片结果收集失败（{type(exc).__name__}），本次按原图保存"})
        return report
    report["missing"] = missing
    if not replacements:
        return report

    # 入库会把图从 auto-temp 搬到 products，URL 变了但文件没变。
    # ImageJob.source_url 记的是提交翻译时的旧地址，直接精确匹配会全部失配
    # （2026-11-09 实测：搬运后 imageApplied.replaced=0，译文图白翻了）。
    # 这里按「同文件名视为同一张图」补齐映射。
    try:
        from services import image_upload

        for url in _payload_image_urls(payload):
            if url in replacements:
                continue
            for source, target in list(replacements.items()):
                if image_upload.zone_equivalent(url, source):
                    replacements[url] = target
                    break
    except Exception as exc:  # noqa: BLE001 - 补齐失败按原逻辑走
        logger.warning("图片地址分区等价映射失败 product=%s：%s", product_id, exc)

    try:
        main_before = payload.get("imgUrls")
        main_after, main_hits = _replace_url_list(main_before, replacements)

        # 详情图在 payload 里是 HTML 片段，URL 必须先抽出来再拼回去，
        # 与 pre_save_check 的「抽取 / 还原」保持同一对函数，保证可逆：
        # 自己写正则拼 HTML 很容易把 &amp; 之类的实体改坏。
        detail_before = payload.get("notes")
        detail_urls = pre_save_check.extract_detail_image_urls(detail_before)
        detail_after, detail_hits = _replace_url_list(detail_urls, replacements)

        props_before = payload.get("skuPropertyList")
        sku_sources = sku_image_sources(props_before)
        # 老版只把「SKU 里出现过的 URL」交给 SKU 改写，这里保持一致：
        # 主图/详情图的映射混进来只会让 SKU 里同名 URL 被无关结果覆盖。
        sku_urls = {source["url"] for source in sku_sources}
        sku_replacements = {url: replacements[url] for url in sku_urls if url in replacements}
        sku_hits = sum(1 for source in sku_sources if source["url"] in replacements)
        props_after = (rewrite_sku_image_urls(props_before, sku_replacements)
                       if sku_hits else props_before)

        # ## colorMap 也要换（2026-12-07）
        #
        # 负责人：「存的图片为什么是原图，不是应该存翻译图吗」。
        #
        # 上面三处（主图 / 详情图 / SKU 属性）换了，但 `colorMap` 没换 ——
        # 而 `colorMap.<颜色>.imgUrl` 与 `.imgUrls` 才是**颜色圆点图/图集**
        # 的真实来源，妙手编辑页选颜色时看到的就是它们。
        #
        # 实测 pid=853：imgUrls/notes/skuPropertyList 全是译文哈希名，
        # 只有 colorMap 里 7 个颜色还挂着 `store-xxxx` 原图 ——
        # 于是「整体看着是译文，颜色图还是原图」。
        #
        # 同一个字段 2026-12-01 已经在 `referenced_temp_names` 漏过一次
        # （清理删掉 413 张在用图），`promote_payload_images` 也漏过一次。
        # 这是第三次，所以这次把它并入 apply_image_results 的正规路径。
        color_before = payload.get("colorMap")
        color_after, color_hits = _replace_color_map(color_before, replacements)
    except Exception as exc:  # noqa: BLE001 - 回写失败不得影响入仓
        logger.warning("图片结果写回失败 product=%s type=%s", product_id, type(exc).__name__)
        report.update({"replaced": 0, "main": 0, "detail": 0, "sku": 0, "color": 0,
                       "error": f"图片结果写回失败（{type(exc).__name__}），本次按原图保存"})
        return report

    # 三处都算完再一次性落到 payload：中途抛错时 payload 保持原样，
    # 不会出现「主图换了、详情图没换」这种半截状态。
    # 空映射 / 全部未命中时一个字都不改：payload 哈希不变，
    # 下游的「非图片字段未被改动」比对才有意义。
    if main_hits:
        payload["imgUrls"] = main_after
    if detail_hits:
        payload["notes"] = pre_save_check.detail_images_only(detail_after)
    if sku_hits:
        payload["skuPropertyList"] = props_after
    if color_hits:
        payload["colorMap"] = color_after

    report.update({"replaced": main_hits + detail_hits + sku_hits + color_hits,
                   "main": main_hits, "detail": detail_hits, "sku": sku_hits,
                   "color": color_hits})
    return report


def _replace_color_map(value: Any, replacements: dict[str, str]
                       ) -> tuple[Any, int]:
    """把 colorMap 里的图片地址换成译文地址（2026-12-07）。

    colorMap 有两种形态：
        {"红色": "https://…"}                       ← 直接是 URL 字符串
        {"红色": {"imgUrl": "…", "imgUrls": ["…"]}}  ← 对象
    两种都要处理，且返回命中次数给调用方累加。
    """
    if not isinstance(value, dict) or not replacements:
        return value, 0
    hits = 0
    out: dict[str, Any] = {}
    for name, entry in value.items():
        if isinstance(entry, str):
            new = replacements.get(entry)
            if new:
                hits += 1
                out[name] = new
            else:
                out[name] = entry
        elif isinstance(entry, dict):
            copy = dict(entry)
            for field in ("imgUrl", "imageUrl"):
                cur = copy.get(field)
                if isinstance(cur, str) and cur in replacements:
                    copy[field] = replacements[cur]
                    hits += 1
            multi = copy.get("imgUrls")
            if isinstance(multi, list):
                new_list = []
                for url in multi:
                    if isinstance(url, str) and url in replacements:
                        new_list.append(replacements[url])
                        hits += 1
                    else:
                        new_list.append(url)
                copy["imgUrls"] = new_list
            elif isinstance(multi, str) and multi in replacements:
                copy["imgUrls"] = replacements[multi]
                hits += 1
            out[name] = copy
        else:
            out[name] = entry
    return out, hits


def _remove_result_files(db: Session, product: Product) -> int:
    from core.config import get_settings

    removed = 0
    results_dir = get_settings().image_results_dir
    jobs = db.query(ImageJob).filter(ImageJob.product_id == product.id).all()
    for job in jobs:
        name = job.filename or ""
        if not name:
            continue
        target = (results_dir / name).resolve()
        try:
            if target.is_file() and results_dir.resolve() in target.parents:
                target.unlink()
                removed += 1
        except OSError:
            continue
        job.filename = ""
        job.result_url = ""
    return removed


def batch_delete(db: Session, ids: Iterable[Any]) -> dict[str, Any]:
    deduped = list(dict.fromkeys([str(item).strip() for item in ids if str(item or "").strip()]))
    if not deduped:
        raise errors.validation("请选择要删除的商品", field="ids")
    if len(deduped) > 200:
        raise errors.validation("一次最多删除 200 件商品", field="ids", value=len(deduped))
    deleted: list[str] = []
    failures: list[dict[str, Any]] = []
    files = 0
    for ident in deduped:
        try:
            result = delete(db, ident)
        except errors.AppError as exc:
            failures.append({"id": ident, "code": exc.code, "reason": exc.message})
            continue
        deleted.append(result["id"])
        files += int(result["filesRemoved"])
    return {
        "deleted": deleted,
        "requested": len(deduped),
        "deletedCount": len(deleted),
        "filesRemoved": files,
        "failures": failures,
        "stats": stats(db),
    }


# --- 从采集箱入仓 ---------------------------------------------------------
# 老版 product_workflow 的三步收尾（_prepare_weight / _normalize_package_dimensions /
# _normalize_size_chart_url）。之前新版这三步全缺：
#   - 重量不加上增量 → 跨境运费按上游原值算，偏低；
#   - 包裹尺寸完全不写 → pre_save_check 规则 3 被 package_dimensions=None 跳过；
#   - 尺码图完全不写 → 规则 4 被 size_chart_url="" 跳过。
# 结果是「校验都过、上架全缺」，平台侧运费与尺码表都错。

def _workflow_setting(db: Session, key: str, fallback: Any,
                      operator_id: int | None = None) -> Any:
    """读工作流设置里的一个键；读不到就用 fallback，不因设置缺失而报错。"""
    from services import setting_service

    try:
        scope_id = operator_id
        if operator_id is not None:
            from services import operator_service

            actor = operator_service.get(db, operator_id)
            if (actor is not None
                    and operator_service.role_of(actor) != operator_service.ROLE_MEMBER):
                scope_id = None
        value = setting_service.workflow_defaults(db, operator_id=scope_id).get(key)
    except Exception:  # noqa: BLE001 - 设置读坏了不该挡住入仓
        return fallback
    return fallback if value is None else value


WEIGHT_RANGE = (0.05, 5.0)
# 鞋类业务口径（2026-10-30 负责人明确）：
#   · 低于 WEIGHT_AUTO_MIN（正常鞋子不可能这么轻，多是妙手采集没带重量）：自动修正到该值，
#     不再直接报错拦下——运营不用回妙手逐件补重量。
#   · 高于 WEIGHT_HARD_MAX（鞋子不可能这么重，多半是数据错）：跳过不处理，备注「重量异常」。
#   · 两者之间正常处理。两个阈值都可按业务调整。
WEIGHT_AUTO_MIN = 0.4

# 各品类允许的最轻原重。负责人口径（2026-11-11）：拖鞋/洞洞鞋这类 EVA
# 发泡材质天生就轻，上游采集 0.33kg 是真实值，不能被「太轻自动补基准」
# 拉成 0.9。拖鞋最轻可以到 0.25，之后再加 0.1 增量。
# 全局 0.4 对运动鞋是对的，对拖鞋过高。
CATEGORY_MIN_WEIGHT = {
    "拖鞋": 0.25,
    "洞洞鞋": 0.25,
    "凉鞋": 0.25,
    "凉拖": 0.25,
    "sandal": 0.25,
    "selipar": 0.25,
    "服饰": 0.2,
}


# 原重上限（不含重量增量）。负责人 2026-11-09 定：
#   · 这个阈值只用来判断**上游原重**是否属于采集错误，与「重量增加」那 0.1 无关；
#   · 可在处理设置里改（workflow.weightLimit），默认 1.5kg；
#   · 所有品类统一 1.5，厚底老爹鞋这类 1.27kg 属于正常装箱重量，
#     按老的 1.2 会把正常货拦下来。
WEIGHT_HARD_MAX = 1.5
# 原重上限默认值（2026-11-28 由 1.5 改为 2.0）。
#
# 负责人口径：「失败的鞋子是不是因为反复加重量导致的，正常哪有这么重」
# →「调到 2.0 kg」。
#
# 1.5 会把正常的厚底老爹鞋（1.7kg）、马丁靴这类拦下来，报
# 「重量异常：采集原重 1.7 kg 超过设置的原重上限 1.5 kg，已跳过不处理」。
# 鞋类 1.7-2.0kg 是正常范围，不该当成采集错误。
# 真正要防的是「单位填错」（克当成千克，出现 1700 或 0.001），
# 2.0 的界限对那个场景仍然有效。
WEIGHT_LIMIT_DEFAULT = 2.0
WEIGHT_LIMIT_RANGE = (0.1, 10.0)
DIMENSION_MAX = 300
DEFAULT_PACKAGE_DIMENSIONS = {
    "packageLength": 30, "packageWidth": 20, "packageHeight": 10}


def _raw_weight_of(info: Mapping[str, Any], *, pre_increment: Any = None) -> str:
    """取「加增量之前」的重量，用来判断上游原始重量有没有变。"""
    if isinstance(pre_increment, Mapping) and pre_increment.get("before") is not None:
        return str(pre_increment.get("before"))
    return str(info.get("weight") or "")


def _copy_saved_weights(payload: dict[str, Any], previous: Mapping[str, Any]) -> None:
    """把上次存下的重量原样搬回来，避免重复加增量。"""
    if previous.get("weight") not in (None, ""):
        payload["weight"] = previous["weight"]
    saved_skus = previous.get("skuMap") if isinstance(previous.get("skuMap"), dict) else {}
    for key, sku in (payload.get("skuMap") or {}).items():
        if not isinstance(sku, dict):
            continue
        old = saved_skus.get(key) if isinstance(saved_skus.get(key), dict) else None
        if old is not None and old.get("weight") not in (None, ""):
            sku["weight"] = old["weight"]


def prepare_weight(info: dict[str, Any], increment: Any = 0.1,
                   *, category_name: Any = "", weight_limit: Any = None,
                   saved_source_weights: Mapping[str, Any] | None = None,
                   ) -> dict[str, Any]:
    """商品与每个未删除 SKU 的重量统一加增量（老版 _prepare_weight）。

    ## 幂等性（2026-11-28 重写）

    这个函数**本身不幂等**——跑两次就加两次。原来靠调用方比
    `_sourceWeight` 来避免重复，但那个字段**只记了主重量，没记 SKU 原重**，
    于是 SKU 每次重跑都从妙手读到「已被上一次加过」的值，再 +0.1：

        第 1 次  上游 1.2  → 1.3  写回妙手
        第 2 次  妙手 1.3  → 1.4  写回妙手
        第 3 次  妙手 1.4  → 1.5
        第 4 次  妙手 1.5  → 1.6
        第 5 次  妙手 1.6  → 1.7   ← 超上限，整件被拦

    实测商品 3562895405：主重量 `payload.weight = 1.2`（正确），
    但 20 个 SKU 全部是 **1.8**，就是被反复加了 6 次。
    负责人口径：「为什么一直加重量告诉我」「这鞋有这么重吗」。

    现在改成：调用方通过 `saved_source_weights` 传进「上一次加增量之前的
    原重」（主重量 + 每个 SKU）。凡是有原重的，**用原重重新加一次**，
    不再拿妙手写回后的值当新原重。这样重跑 N 次结果都一样。

    `saved_source_weights` 为空（首次处理）时按现有值加，行为不变。
    """
    try:
        amount = float(increment)
    except (TypeError, ValueError):
        amount = 0.1
    if amount < 0 or amount > 1:
        amount = 0.1

    before = info.get("weight")
    targets: list[tuple[str, dict[str, Any] | None]] = [("weight", None)]
    for key, sku in (info.get("skuMap") or {}).items():
        if isinstance(sku, dict) and str(sku.get("isDelete", "0")) != "1":
            targets.append((f"sku:{key}:weight", sku))

    parsed: dict[str, float] = {}
    skipped_increment: list[str] = []
    auto_fixed_from: Any = None
    # 上限只比原重，不加增量（负责人 2026-11-09 口径）
    hard_max = _weight_hard_max_for(category_name, weight_limit)
    # 太轻/为空时补到的基准：鞋类用 0.4，暴走/轮滑用 0.5；取品类默认重量与 0.4 的较大者
    # 太轻时补到的基准 = 该品类允许的「最轻原重」。
    #
    # 不能再用 max(全局0.4, 品类默认0.6) —— 那会把 EVA 拖鞋真实的 0.33kg
    # 强行拉到 0.6（负责人 2026-11-11 指出：拖鞋就是这么轻）。
    # 现在只按品类下限：拖鞋/洞洞鞋 0.25，运动鞋 0.4。
    # 只有「重量为空」或低于该下限时才补到下限值。
    base_min = category_min_weight(category_name)
    # 上一次加增量之前的原重（主重量 key 为 "weight"，SKU 为 `sku:{key}:weight`）。
    # 有原重就用原重重新加，而不是拿妙手写回后的值当原重 ——
    # 否则每重跑一次就 +0.1（见 docstring 的 1.2→1.8 实测）。
    saved: Mapping[str, Any] = saved_source_weights or {}
    for name, sku in targets:
        raw = info.get("weight") if sku is None else sku.get("weight")
        if saved.get(name) not in (None, ""):
            raw = saved.get(name)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            # 取不到重量：按「为空」处理，稍后按品类补默认值
            value = 0.0
        if value != value or value in (float("inf"), float("-inf")):
            value = 0.0
        # 超过该品类上限（普通鞋 1.2 / 暴走鞋 1.5）时分两种情况：
        #
        #   a) 原重 <= 上限 + 增量（如 1.6 <= 1.5+0.1）：说明这个重量
        #      很可能是**之前某次保存加过增量**写回草稿的（草稿重量会被
        #      我们的保存覆盖）。此时沿用草稿值、不再加增量，不算异常。
        #      硬拦会让这件商品永远处理不了（2026-11-10 实测：3522040694
        #      卡死在「采集原重 1.6 超过 1.5」）。
        #   b) 原重 > 上限 + 增量：真超重（多半是单位填错），拦下不处理。
        if value > hard_max:
            if value <= hard_max + amount:
                parsed[name] = value
                skipped_increment.append(name)
                continue
            raise errors.unprocessable(
                f"重量异常：采集原重 {raw} kg 超过设置的原重上限 {hard_max} kg"
                f"（不含 {amount} kg 增量），已跳过不处理。"
                f"请核对妙手采集的重量是否为克/千克单位填错",
                details={"weightError": {"field": name, "value": raw,
                                         "reason": "too_heavy"}},
            )
        # 太轻或为空（多为采集没带重量）：自动补到该品类的合理基准，不拦。
        if value < base_min:
            if sku is None:
                auto_fixed_from = raw
            value = base_min
        parsed[name] = value

    info["weight"] = round(parsed["weight"] + amount, 6)
    for name, sku in targets[1:]:
        if sku is not None:
            sku["weight"] = round(parsed[name] + amount, 6)
    report = {"before": before, "after": info["weight"], "increment": amount}
    # 记下这次用的「加增量之前的原重」（主重量 + 每个 SKU），写进 payload 供下次重跑使用。
    # 不记 SKU 原重的话，重跑时会把妙手写回的「已加过增量」的值当原重，每次再 +0.1
    # （2026-11-28 实测：3562895405 的 20 个 SKU 被推到 1.8，主重量仍是 1.2）。
    report["sourceWeights"] = {name: round(value, 6) for name, value in parsed.items()}
    if auto_fixed_from is not None:
        report["autoFixedFrom"] = auto_fixed_from
        report["autoFixedTo"] = base_min
    return report


def normalize_package_dimensions(value: Any = None) -> dict[str, float]:
    """包裹长宽高：必须是 0–300 的有限数，键必须是妙手那三个字段名。"""
    dimensions = dict(DEFAULT_PACKAGE_DIMENSIONS) if value is None else value
    fields = set(DEFAULT_PACKAGE_DIMENSIONS)
    if not isinstance(dimensions, Mapping) or set(dimensions) != fields:
        raise errors.unprocessable("请填写包裹长、宽、高", details={"field": "packageDimensions"})
    normalized: dict[str, float] = {}
    for field in fields:
        number = dimensions[field]
        try:
            number = float(number)
        except (TypeError, ValueError):
            raise errors.unprocessable("包裹尺寸须为 0 到 300 cm 之间的有效数字",
                                       details={"field": field}) from None
        if number != number or number in (float("inf"), float("-inf")) \
                or not 0 < number <= DIMENSION_MAX:
            raise errors.unprocessable("包裹尺寸须为 0 到 300 cm 之间的有效数字",
                                       details={"field": field, "value": dimensions[field]})
        normalized[field] = int(number) if number.is_integer() else number
    return normalized


def normalize_size_chart_url(value: Any) -> str:
    """尺码图必须是公开 HTTPS 地址；空串表示不设置。"""
    url = str(value or "").strip()
    if not url:
        return ""
    if len(url) > 2048:
        raise errors.unprocessable("请选择有效的尺码图地址")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise errors.unprocessable("尺码图须使用公开 HTTPS 图片地址")
    return url


def _price_warehouse_at_purchase(payload: Mapping[str, Any]) -> dict[str, Any]:
    """把 payload 的售价改写成「拿货价按站点汇率换算」的结果。

    负责人口径（2026-11-25）：

      「成品仓库里面的价格是不能套模板的，就是拿货价，然后只有发布才套模板」

    成品仓库只记拿货价，定价发生在发布时（publish_service._repricing）。
    这里做的换算和认领时的 `collect_box_service._reset_claim_prices_to_purchase`
    完全同口径 —— 目标币种按站点取，拿货价取 originPrice（CNY），
    priceIncludeVat 同步成同一个数 —— 保证仓库卡片、认领进采集箱的数字一致。

    拿货价缺失（没有 originPrice）时原样返回，不去猜价格。
    """
    from decimal import ROUND_HALF_UP, Decimal

    from services import exchange_rate

    sku_map = payload.get("skuMap")
    if not isinstance(sku_map, dict) or not sku_map:
        return dict(payload)

    site = str(payload.get("site") or "").strip().upper()
    currency = exchange_rate.currency_for_site(site) if site else "MYR"
    rate, source = exchange_rate.cached_rate(currency=currency)
    if rate is None:
        rate, source = exchange_rate.live_rate(currency=currency)
    if rate is None:
        rate = exchange_rate.fallback_rate(currency)
        source = "内置兜底"
    try:
        rate_d = Decimal(str(rate))
    except Exception:  # noqa: BLE001 - 汇率不可用时不改价，别把商品弄坏
        return dict(payload)
    if rate_d <= 0:
        return dict(payload)

    result = dict(payload)
    new_map = dict(sku_map)
    for key, sku in sku_map.items():
        if not isinstance(sku, dict) or str(sku.get("isDelete", "0")) == "1":
            continue
        purchase = sku.get("originPrice")
        if purchase in (None, ""):
            continue
        try:
            purchase_d = Decimal(str(purchase))
        except Exception:  # noqa: BLE001
            continue
        if purchase_d <= 0:
            continue
        local = (purchase_d / rate_d).quantize(Decimal("0.01"),
                                               rounding=ROUND_HALF_UP)
        entry = dict(sku)
        entry["price"] = format(local, ".2f")
        entry["priceIncludeVat"] = format(local, ".2f")
        new_map[key] = entry
    result["skuMap"] = new_map
    result["_warehousePriceRate"] = {"site": site or "MY",
                                     "currency": currency,
                                     "rate": str(rate_d),
                                     "rateSource": source}
    return result


def save_from_collect_box(db: Session, account: Account, client: MiaoshouClient, *,
                          detail_id: str, shop_id: str, language: str = "",
                          group_id: Any = None, price_template: str | None = None,
                          exchange_rate: Any = None,
                          enforce_pre_save: bool = True,
                          allow_title_review: bool = False,
                          allow_image_review: bool = False,
                          skip_image_review: bool = False,
                          operator_id: int | None = None,
                          automation_result: bool = False,
                           image_limits: Mapping[str, Any] | None = None,
                           common_detail_id: Any = None
                           ) -> dict[str, Any]:
    """拉详情 → 按模板定价（可选）→ 入库（主图截断 9 张）。

    `allow_title_review` / `allow_image_review` 是人工复核的确认开关：老版默认
    抛错停下等人看，确认过才放行。`skip_image_review` 给批量路径用 —— 主图 OCR
    一件最多 9 张、冷跑要几十秒，批量入仓时按需开。

    自动化结果归本次操作员所有；学员不能覆盖共享成品或其他人的处理结果。
    """
    from services import product_service

    # 处理设置里的数量 = 保留几张（SKU 图数量 = 颜色数）
    _limits: Mapping[str, Any] = (image_limits
                                 if isinstance(image_limits, Mapping) else {})

    key = product_key(detail_id, shop_id)
    if automation_result:
        # One upstream draft is shared by everyone bound to this Miaoshou key.
        # Serialize processing before any upstream read/write, then refuse to
        # turn a shared product or somebody else's private result into our own.
        from core.locks import hold_for_session

        # ## 排队而不是立刻报错（2026-12-05）
        #
        # 原来 `blocking=False`：抢不到就抛「该采集箱商品正在处理中」。
        # 现场 100 件批次里 25 条失败全是这个 —— 而它们根本不是并发冲突：
        #
        #   · 一件商品处理要 2~6 分钟（OCR 占 74%）
        #   · 前端 300 秒超时后重试同一件
        #   · 锁还没释放 → 立刻失败 → 用户看到「正在处理中」
        #
        # 真正的冲突（两个人同时点同一件）等一会儿就能成，不该直接判失败。
        # 做法与认领任务一致（claim_job_service 的 BUSY 等待）：
        # 只等 `blocking=False` 抢不到时，退化成短轮询重试，不用 blocking=True。
        #
        # 为什么不用 blocking=True：那会把一个 HTTP 工作线程连同数据库连接
        # 一起挂住好几分钟，正是连接池被占干的原因。这里用「放手 + 睡一会儿
        # + 重新抢」的方式，睡眠期间不占数据库连接（调用方在每次重试前 rollback）。
        _lock_key = f"automation-process:{account.id}:{key}"
        _waited = 0.0
        while True:
            try:
                hold_for_session(db, [_lock_key], blocking=False)
                break
            except Exception as exc:  # noqa: BLE001 - 只处理 BUSY，其余照抛
                from core import errors as _errors

                if str(getattr(exc, "code", "") or "") != _errors.CONFLICT_BUSY:
                    raise
                if _waited >= AUTOMATION_LOCK_WAIT_SECONDS:
                    raise
                # 结束当前事务，把数据库连接还回池子再睡
                db.rollback()
                time.sleep(AUTOMATION_LOCK_WAIT_STEP)
                _waited += AUTOMATION_LOCK_WAIT_STEP

    # === 文字处理过没有（2026-11-27）===
    #
    # 负责人口径：「一个商品是分图片和文字处理，哪个处理过了就里面打标记，
    #              下次处理就会跳过」。
    #
    # 必须在**任何清洗之前**读：后面的颜色清洗、尺码清洗、违规词清洗、
    # 翻译全部按中文规则写，而这批商品处理完写回妙手后草稿里已经是马来语。
    # 再拿中文规则撞一遍，`Meter`（马来语「米色」）认不出，被当厂家广告词删掉，
    # 两个颜色并成一个，读回核验立刻报 `skuImages` 不一致 —— 每次都失败，
    # 且每次都已经把草稿改坏。实测 3563357906 / 3563357863 / 3563353396
    # 等 6 件全卡在这个死循环里。
    #
    # 标记独立事务提交（见 draft_mark_service）：文字处理在**写回草稿**那一步
    # 就完成了，比入仓早；入仓若失败 `products` 里连行都没有，
    # 标记挂在商品上必然跟着丢。
    from services import draft_mark_service

    text_done = draft_mark_service.text_already_done(
        db, account_id=int(account.id), detail_id=str(detail_id),
        shop_id=str(shop_id), language=str(language or ""))
    if text_done:
        logger.info("文字已处理过，跳过中文清洗与翻译 detailId=%s lang=%s",
                    detail_id, language)

    existing = (db.query(Product)
                .filter(Product.account_id == account.id,
                        Product.warehouse_key == key)
                .one_or_none())
    if (automation_result and _is_member(db, operator_id)
            and existing is not None
            and (not existing.automation_result or existing.operator_id != operator_id)):
        raise errors.AppError(
            errors.FORBIDDEN,
            "该采集箱商品已关联共享成品或其他用户的处理结果，请选择另一件商品",
            status=403)
    if (automation_result and existing is not None
            and (existing.automation_images or {}).get("queued") is True):
        # 若能走到这里说明已经拿到了 warehouse 锁 —— 锁是由图片线程持有的，
        # 能拿到就说明那个线程已经结束（进程被杀、异常中断等），只是没来得及
        # 把 queued 写回 False 就死了。把它清掉，本次处理从零开始，不再 busy。
        existing.automation_images = {
            **(existing.automation_images or {}),
            "queued": False, "completed": False,
        }
        db.flush()

    # 分段计时（2026-11-28）。负责人：「每个部分具体花费多少时间」。
    # 一件商品的处理串了七八个慢环节（拉详情 / 图片固化 / OCR / 写回妙手 /
    # 读回核验 / 建库），出问题时只能看到总耗时。这里记各段毫秒数，
    # 末尾打一行日志，定位不用靠猜。
    import time as _time
    _t0 = _time.monotonic()
    _marks: dict[str, float] = {"start": 0.0}

    def _mark(name: str) -> None:
        _marks[name] = (_time.monotonic() - _t0) * 1000

    try:
        response = client.shop_detail(detail_id, shop_id)
    except MiaoshouError as exc:
        from services.account_service import map_upstream_error

        raise map_upstream_error(exc) from None
    block = product_service.detail_block(response)
    info = block["info"]
    # 拉详情是整条链的第一段（妙手详情接口 1-3 秒），单独记
    _marks["start"] = (_time.monotonic() - _t0) * 1000
    if not info:
        raise errors.not_found(f"上游查无明细 {detail_id}", detailId=str(detail_id))
    if not block["ossMd5"]:
        raise errors.unprocessable("商品详情缺少 ossMd5，请先在妙手保存一次草稿")

    # === 抓货源链接（must be here，之后就拿不到了）===
    # 负责人 2026-11-20：载体的采购链接跟商品真实货源对不上，出单后买错货。
    # 实测妙手 `get_shop_collect_item_info` 的返回里**没有** sourceUrl /
    # sourceList（只有 originPrice 价格数字），所以这里把整个 response 和
    # info 都过一遍 `capture_from_box_row` —— 上游结构不统一，多试几个位置
    # 总比彻底丢掉好。抓不到就是 {}，不写空字段进 payload。
    from services import source_link as _source_link

    source_captured: dict[str, Any] = {}
    for candidate in (response.get("data") if isinstance(response, dict) else None,
                      response if isinstance(response, dict) else None,
                      info,
                      info.get("shopCollectItemInfo") if isinstance(info, dict) else None):
        if not isinstance(candidate, dict):
            continue
        found = _source_link.capture_from_box_row(candidate)
        if found:
            source_captured = found
            break

    # 上面全都没抓到 → 查**公共采集箱**（2026-11-21 实测唯一可靠来源）。
    #
    # 店铺侧确实一点货源信息都没有：账号 8 的 49 条 `sourceItemId` 全是 None，
    # `shop_detail` 的 26 个字段递归扫描 0 命中。但公共采集箱里 100% 有：
    #
    #   common_box_detail(commonCollectBoxDetailId)
    #     → editCommonCollectBoxDetail.sourceList[0].sourceItemUrl
    #     → http://detail.1688.com/offer/717267894593.html
    #
    # 实测覆盖率 12/12、49 条约 54 秒（每条一次上游请求）。
    # 这是在入仓时逐件跑的，可以接受；列表接口里绝不能这么拉。
    if not source_captured:
        # `commonCollectBoxDetailId` **只存在于采集箱列表行里**，
        # `shop_detail` 返回的 26 个字段里没有它（实测）。
        # 所以调用方必须把它传进来（`common_detail_id`）；
        # 下面的 fallback 只是兜底，实际拿不到。
        common_id = common_detail_id
        if not common_id:
            for candidate in (
                info,
                info.get("shopCollectItemInfo") if isinstance(info, dict) else None,
                response.get("data") if isinstance(response, dict) else None,
            ):
                if isinstance(candidate, dict) and candidate.get("commonCollectBoxDetailId"):
                    common_id = candidate["commonCollectBoxDetailId"]
                    break
        if common_id:
            source_captured = _source_link.capture_from_common_box(client, common_id)
            if source_captured:
                logger.info("入仓从公共采集箱补到货源 detailId=%s commonId=%s url=%s",
                            detail_id, common_id, source_captured.get("sourceUrl"))
            else:
                logger.info("入仓公共采集箱没有货源 detailId=%s commonId=%s",
                            detail_id, common_id)
        else:
            logger.info("入仓未拿到 commonCollectBoxDetailId detailId=%s"
                        "（调用方没传，详情里也没有）", detail_id)

    if source_captured:
        logger.info("入仓抓到货源 detailId=%s url=%s",
                    detail_id, source_captured.get("sourceUrl"))
    else:
        # 抓不到不算错误：妙手多数商品本来就不带。但要留日志，
        # 否则以后又会出现「532 件全没有货源」却无从追查。
        logger.info("入仓未抓到货源 detailId=%s（店铺侧和公共采集箱都没有 1688 字段）",
                    detail_id)

    # 翻译放在**最后**一步（负责人 2026-11-09 定），这里只做占位：
    # 颜色、标题清洗、图片筛选的规则全是按中文写的（中文颜色词表、违规词表、
    # 工厂图判定）。先翻译再清洗等于拿马来语撞中文规则 —— 实测
    # HD866 kuning air（马来语「浅黄」）被中文清洗逻辑当型号码剥成 Kuning，
    # 与妙手规格表对不上，保存报「SKU【Kuning-41】不存在」，整件处理失败。
    # 正确顺序：把中文阶段该处理的都处理完，最后统一翻译一次。
    translation_report: dict[str, Any] = {}
    coverage: dict[str, Any] = {}

    # === 定价模板（负责人 2026-11-25）===
    #
    #   「成品仓库里面的价格是不能套模板的，就是拿货价，
    #     然后只有发布才套模板」
    #   「自动化处理是可以套模板的，都是入库是需要我手动处理选择入库，
    #     入库的时候价格是没有套模板的价格」
    #
    # 同一个函数服务两种入仓，按 automation_result 区分：
    #
    #   automation_result=True  ← 桌面端跑批的「自动化处理」
    #     套模板定价。这批商品还要给负责人挑选，卡片上要能看到按模板算的售价。
    #
    #   automation_result=False ← 负责人在「自动化结果」页手动点入库
    #     只记拿货价，不套模板。成品仓库是「货」的账本，里面只记拿货价；
    #     定价模板是**发布时**在妙手那边套的（见 publish_service._repricing）。
    #
    # 2026-11-26 事故：上一版把 template 无条件设成 None，结果自动化处理
    # 套了模板改价、校验却拿到 pricing_enabled=False，每一件都报
    # 「保存前校验未通过：one or more price fields changed」——
    # 采集箱「处理」按钮全废。模板启用状态必须与实际是否定价一致。
    template = None
    if price_template:
        raw = setting_service.price_templates(
            db, operator_id=operator_id).get(str(price_template))
        if not raw:
            raise errors.AppError(errors.TEMPLATE_INVALID,
                                  f"定价模板「{price_template}」不存在",
                                  status=422, details={"field": "template"})
        if automation_result:
            # 自动化处理：套模板定价
            template = raw
        # 手动入库：只验证模板存在，不用它定价
    # 注意：定价必须在「重量加完增量之后」再算 —— 运费按最终包裹重量计费，
    # 先用原始重量算价、再把重量加 0.1 保存，会导致「价格按 1.85kg 算、实际存 1.95kg」，
    # 报价与实际重量不符（老版 product_workflow 是 prepare_weight 之后才 apply 定价）。
    payload = dict(info)

    # === 类目解析（必须在重量 / 尺寸 / 定价之前）===
    # 负责人 2026-11-12 明确要求：先有类目才能处理后面的东西。
    # 重量上限、包裹尺寸推荐值、尺码图 URL、颜色清洗的 attrId 全部按
    # 类目取值；类目为空时这些步骤要么走默认值、要么直接跳过，
    # 结果就是「类目为空」失败，或者用错误的默认值算出一份错价格。
    #
    # 原来这段在图片清洗之后（第 2582 行左右），前面已经用过
    # product_service.category_label(payload) 算重量基准了 —— 那时
    # payload 还没有 cid，等于拿「未分类」的默认值算完整件商品。
    # 类目解析：先本地关键词（毫秒级），命不中才调 AI（20-30 秒）。
    #
    # 负责人口径（2026-11-12）：「AI 类目匹配有点慢啊，万一没识别出来怎么办」。
    # 原来一上来就调 AI，每件商品白等 20-30 秒；而雨鞋/拖鞋/跑鞋这类
    # 标题特征极明显，本地词表就能定。现在：
    #   1. 草稿已有 cid → 直接用；
    #   2. 关键词兜底唯一命中 → 直接用（毫秒级）；
    #   3. 都没命中 → 才调 AI 匹配（带超时，失败也不阻断）；
    #   4. 全失败 → 报「请手动选类目」，不让整批默默挂掉。
    #
    # 注意：类目虽然排在流程最前面，但它是**文字处理**的一环 ——
    # 图片处理（OCR 挑图 / 翻译）完全不看 cid（select_translatable_images
    # 里零处引用 cid），所以 AI 匹配慢只会拖文字，不影响图片。
    cid = str(payload.get("cid") or "").strip()
    category_source = "existing" if cid else ""
    category_message = ""
    if not cid:
        # 第 1 档：本地关键词，毫秒级
        kw_cid = ""
        try:
            kw_cid = category_service.fallback_by_keyword(
                db, str(payload.get("title") or ""),
                account_id=account.id, site=str(info.get("site") or ""))
        except Exception:  # noqa: BLE001 - 关键词不命中就走 AI
            kw_cid = ""
        if kw_cid:
            cid = str(kw_cid)
            category_source = "keyword"
            logger.info("类目关键词命中 detailId=%s cid=%s（跳过 AI 匹配）",
                        detail_id, cid)
    if not cid:
        # 第 2 档：AI 匹配。慢，所以放最后。
        try:
            resolved = category_service.resolve_category(
                db, client=client, detail_id=detail_id, shop_id=shop_id,
                info=payload, account_id=account.id,
                site=str(info.get("site") or ""))
        except errors.AppError as exc:
            # AI 匹配不唯一是「需要人做决定」，不是「系统坏了」：转成提示继续走，
            # 让 pre_save 的规则 2 报出来，别把整件商品的处理链打断。
            resolved = {"cid": "", "source": "", "message": exc.message}
        except Exception as exc:  # noqa: BLE001 - AI 超时不该拖垮整件商品
            logger.warning("AI 类目匹配失败 detailId=%s：%s", detail_id, exc)
            resolved = {"cid": "", "source": "", "message": str(exc)[:200]}
        cid = str(resolved.get("cid") or "").strip()
        category_source = str(resolved.get("source") or "")
        category_message = str(resolved.get("message") or "")
    if cid:
        payload["cid"] = cid
    category_row = (category_service.find_by_cid(db, cid, site=str(info.get("site") or ""),
                                                 account_id=account.id)
                    if cid else None)

    # 加增量之前先看这件商品是不是已经处理过。
    # prepare_weight 不幂等：同一件重复入仓会一次次 +0.1，重量越漂越远。
    # 老版靠 run_records 比对上次保存结果来拦（「已处理商品与上次保存结果
    # 不一致，请在妙手核对，避免重复增加重量」），这里用现成的仓库行做同等检查。
    already_processed = bool(existing is not None and existing.saved_at)

    increment = _workflow_setting(db, "weightIncrement", 0.1, operator_id)
    # 原重上限：处理设置里的独立项，不含增量（负责人 2026-11-09 定）
    weight_limit = _workflow_setting(db, "weightLimit", WEIGHT_LIMIT_DEFAULT, operator_id)
    if already_processed and existing is not None:
        # 已入过仓：沿用上次存下的重量，不再加增量。
        # 上游原始重量确实变了（换了规格）才重新算一次。
        previous = existing.payload if isinstance(existing.payload, dict) else {}
        saved_source = str(previous.get("_sourceWeight") or "")
        if not saved_source:
            # _sourceWeight 丢失（实验重置 / 老数据 / 手工改库）：
            # **绝对不能**用「上次重量 - 增量」倒推。倒推把已经加过 N 次增量
            # 的重量当成「原始重量」，每重跑一次就再 +0.1，重量滚雪球上涨，
            # 最终超过原重上限被拦（2026-11-09 实测：SKU 重量被推到 1.6kg 还在涨）。
            # 正确做法：不倒推、不加增量，沿用上次存下的重量，并当场补记
            # _sourceWeight（用上次的最终重量），下次就能正常比对。
            _copy_saved_weights(payload, previous)
            # 沿用时仍要过一次下限检查：上游原重可能是 0.001（采集错误），
            # 直接搬过来等于把坏数据写进草稿（2026-11-13 实测）。
            _cat_name_for_min = product_service.category_label(payload)
            _base_min = category_min_weight(_cat_name_for_min)
            try:
                _w = float(payload.get("weight") or 0)
            except (TypeError, ValueError):
                _w = 0.0
            if _w < _base_min:
                payload["weight"] = round(_base_min, 6)
            payload["_sourceWeight"] = str(previous.get("weight") or "")
            # 沿用上次的 SKU 原重记录，否则下次重跑又会从妙手读「已加过」的值
            if previous.get("_sourceWeights"):
                payload["_sourceWeights"] = previous.get("_sourceWeights")
            weight_report = {"before": previous.get("weight"),
                             "after": payload.get("weight"),
                             "increment": 0, "reused": True, "sourceMissing": True}
            return weight_report  # noqa: RET504
        else:  # noqa: RET505
            weight_report = prepare_weight(
                payload, increment,
                category_name=product_service.category_label(payload),
                weight_limit=weight_limit,
                # 上次记下的「加增量之前的原重」：主重量 + 每个 SKU。
                # 有它就一定从原重重算，重跑多少次都同一个结果（2026-11-28）。
                saved_source_weights=previous.get("_sourceWeights"))
            payload["_sourceWeight"] = _raw_weight_of(payload, pre_increment=weight_report)
            payload["_sourceWeights"] = weight_report.get("sourceWeights")
    else:
        weight_report = prepare_weight(
            payload, increment,
            category_name=product_service.category_label(payload),
            weight_limit=weight_limit)
        payload["_sourceWeight"] = _raw_weight_of(payload, pre_increment=weight_report)
        payload["_sourceWeights"] = weight_report.get("sourceWeights")

    # 现在 payload 的包裹重量已是最终值（含增量），据此定价
    _source_weight = payload.get("_sourceWeight")
    payload, _report = product_service.process_price(payload, template=template,
                                                     exchange_rate=exchange_rate)
    # 成品仓库的价格 = 拿货价（负责人 2026-11-25：
    # 「成品仓库里面的价格是不能套模板的，就是拿货价，然后只有发布才套模板」）。
    #
    # 不套模板时 process_price 原样返回，skuMap 里还留着妙手采集时的 price ——
    # 那个数是妙手按它自己的口径算的，不是拿货价。这里统一改写成
    # 「originPrice（CNY）按站点汇率换算」，与认领时
    # collect_box_service._reset_claim_prices_to_purchase 用的口径完全一致，
    # 这样仓库里看到的价格、认领进采集箱的价格是同一个数，不会两套。
    if template is None:
        payload = _price_warehouse_at_purchase(payload)
    # process_price 返回的是 payload 的副本；把记账字段补回去，供下次重复入仓比对
    if _source_weight is not None:
        payload["_sourceWeight"] = _source_weight
    # 重量自动修正记录，写进 payload 供前端/详情页提示「原重量过轻，已自动修正」
    if isinstance(weight_report, dict) and weight_report.get("autoFixedFrom") is not None:
        payload["weightAutoFixed"] = {
            "from": weight_report.get("autoFixedFrom"),
            "to": weight_report.get("autoFixedTo"),
        }

    # 包裹尺寸：优先用运营在设置里显式配的；没配（或就是旧默认 30×20×10）时
    # 按品类给合理值 —— 鞋盒与软包装的跨境运费差很多，用统一默认会算错价。
    _raw_dims = _workflow_setting(db, "packageDimensions", None, operator_id)
    _configured_dims = normalize_package_dimensions(_raw_dims)
    # 用户**显式配过**就用他的值，哪怕等于 30×20×10。
    #
    # 旧逻辑把「30/20/10」当成「没配过、用旧默认」，自动换成品类推荐值
    # （鞋类 33×22×12），于是运营在界面上明明填了 30/20/10、商品里却是
    # 33/22/12（2026-11-10 实测）。只有**根本没配**（None / 空）才走品类兜底。
    _explicit = (isinstance(_raw_dims, Mapping) and bool(_raw_dims)
                 and all(_raw_dims.get(k) not in (None, "") for k in
                         ("packageLength", "packageWidth", "packageHeight")))
    _is_legacy_default = not _explicit
    if _is_legacy_default:
        # 此时 category_row 还没解析出来，先用 payload 上的类目标签；
        # payload["cid"]/类目名在上游详情里就有，足够判断鞋盒还是软包装。
        _cat_name = product_service.category_label(payload)
        _spec = category_package_spec(_cat_name) or {}
        if _spec:
            dimensions = {
                "packageLength": float(_spec["length"]),
                "packageWidth": float(_spec["width"]),
                "packageHeight": float(_spec["height"]),
            }
        else:
            dimensions = _configured_dims
    else:
        dimensions = _configured_dims
    payload.update(dimensions)
    # 尺码图只给「有尺码」的类目（2026-11-28）。
    #
    # 负责人：「帽子是不需要尺码图的」。
    #
    # 原来只要设置里配了 `sizeChartUrl` 就无条件写进 payload —— 帽子、
    # 杯子、配饰这些没有尺码概念的商品也被塞一张鞋码表，发到平台上是错的图。
    # 这里按类目名判断：只有鞋类（含暴走/轮滑/旱冰）和服装饰品需要尺码图。
    chart_url = normalize_size_chart_url(
        _workflow_setting(db, "sizeChartUrl", "", operator_id))
    # 尺码图**无条件写**（2026-11-28 实测推翻「帽子不需要」的判断）。
    #
    # 先按类目跳过帽子，结果妙手保存时直接拒：「请上传尺码图」。
    # 妙手对运动鞋类目**强制要求**尺码图，不管实物是不是帽子/拖鞋 ——
    # 这是平台侧规则，不是我们能在本地跳过的。
    #
    # 想给帽子单独配一张帽围表，只能另外准备图片地址传进来；
    # 在那之前统一用鞋码表，保证能存进去。
    wants_chart = bool(chart_url)
    if wants_chart:
        payload["sizeChart"] = chart_url
        payload["sizeChartType"] = "image"

    # 图片固化：把上游（1688/妙手）的图片地址全部换成我们自己的图床地址。
    #
    # 只在**手动入库**（automation_result=False）时做，这是负责人的口径
    # （2026-11-07 明确）：自动化处理只把商品做出来、放进成品仓库，图片仍指向上游；
    # 人工挑中并入库时才落到自有图床。理由是自动化是一次性过 200 件的大批量，
    # 每件几十张图全下载转存会把带宽和图床配额吃光，而真正决定要卖的可能只有几件。
    #
    # 认领/发布路径（publish_service._claim_payloads）另有兜底：真的要把图发给
    # 平台之前会再转一次，所以这里跳过不会导致发布出去的图是外链。
    # 图片固化：把上游（1688/妙手）的图片地址换成我们自己的图床地址。
    #
    # 自动化处理阶段也要做（2026-11-09 更正）：
    #   · 负责人原话说的是「自动化只做出来、手动入库再转存」，
    #     但实测图片翻译必须基于**能下载到的图**：1688 图地址带鉴权/防爬，
    #     翻译服务取不到，图里的中文就永远清不掉。
    #   · 而且上游图会过期变挂图，仓库里放着外链等于把商品图交给别人保管。
    # 所以这里不再按 automation_result 跳过，两条路径都固化。
    _mark("before_image_store")
    image_store_report: dict[str, Any] = {}
    try:
        from services import image_store

        image_store_report = image_store.persist_payload_images(payload)
    except Exception as exc:  # noqa: BLE001 - 固化失败不该阻断入库
        logger.warning("商品图片固化失败 detailId=%s：%s", detail_id, exc)
        image_store_report = {"error": str(exc)[:200]}

    # ===== 图片处理：主图 / 详情图 / SKU 图 =====
    # 负责人口径（2026-11-09）：工厂宣传图和尺码对照图会混进主图与详情图，
    # 详情区除了图片不要任何文字。这里在写回妙手之前统一清一遍。
    # OCR 拿不到结果时不清（宁可不删，也不误删用户要的图）。
    _mark("after_image_store")
    image_report: dict[str, Any] = {}
    try:
        analyzed = analyze_payload_images(payload, retry=skip_image_review)
        _mark("after_ocr")
        detail_rows = rows_index(analyzed.get("detail") or [])
        image_report["detail"] = clean_detail_images(
            payload, limit=DETAIL_IMAGE_HARD_LIMIT, rows_by_url=detail_rows)
        # 按处理设置「真正截断」主图 / 详情图 / 颜色：
        # 界面上的数字是保留几张（SKU 图数量 = 颜色数），不是翻译几张。
        # 顺序必须在 clean 之后：先删废图（厂家宣传/尺码表），再按上限取前 N 张，
        # 这样设 9 时补进来的是好图而不是废图。
        try:
            image_report["limits"] = apply_image_limits(
                payload,
                main_limit=int(_limits.get("main") or 0),
                detail_limit=int(_limits.get("detail") or 0),
                sku_limit=int(_limits.get("sku") or 0),
                group_id=group_id)
        except Exception as exc:  # noqa: BLE001 - 截断失败不阻断入库
            logger.warning("按设置截断图片失败 detailId=%s：%s", detail_id, exc)
        # 主图的工厂图/尺码图剔除由 pre_save_gate 的 removeIndexes 负责，
        # 闸门在主流程后面才算，所以这里只把 OCR 结果记下来，避免重复识别。
        image_report["ocr"] = {key: len(value) for key, value in analyzed.items()}
    except Exception as exc:  # noqa: BLE001 - 图片清洗失败不阻断入库
        logger.warning("图片清洗失败 detailId=%s：%s", detail_id, exc)
        image_report = {"error": f"{type(exc).__name__}: {exc}"[:160]}


    # 类目发布要求（老版 extract_category_requirements + validate_category_requirements）。
    # 平台按类目校验必填项：有的类目强制包裹长宽高，有的强制某些属性。这些要求
    # 只有上游知道，本地无从推断，所以必须现查。查不到就传 None 退化成不额外拦 ——
    # 网络抖一下不该让整批商品入不了仓。
    requirements = None
    if cid:
        try:
            meta = client.category_metadata(
                str(info.get("site") or account.site or ""), cid, [int(shop_id)])
            requirements = category_service.extract_requirements(meta)
        except Exception:  # noqa: BLE001 - 查不到要求不等于商品不合格
            requirements = None
    # 违规词：remove 类直接从标题删掉，review 类只记录（与老版一致）。
    # 必须在 build_product 之前改 payload，否则改的是已经复制过的字段。
    from services import word_service

    words = word_service.matcher(db)
    cleaned_title, removed_words = word_service.clean_title(
        str(payload.get("title") or ""), words)
    if cleaned_title and cleaned_title != payload.get("title"):
        payload["title"] = cleaned_title
    violation_hits = product_service.scan_violation_words(
        db, " ".join(str(payload.get(k) or "") for k in ("title", "description")))

    # 颜色规范化必须在 build_product 之前：build 会快照 sku_properties，
    # 之后清洗只会让 payload 与展示字段不一致（审查 P0-7）。
    #
    # 清洗前先补类目真实 attrId（颜色 100000 / 尺码 100007）。妙手只有拿到
    # attrId 才会按我们提交的规格**重建**草稿的规格表；attrId 为空时它按草稿里
    # 原有的规格值逐字匹配，颜色被清洗过（HD866米色 → 米色）就必然报
    # 「SKU【米色-41】不存在」，整件商品存不进去（2026-11-09 实测）。
    if text_done:
        # 处理过，不再清洗。
        props = [p for p in (payload.get("skuPropertyList") or [])
                 if isinstance(p, dict)]
        logger.info("文字已处理过，跳过颜色/尺码清洗 detailId=%s", detail_id)
    elif not _colors_need_chinese_cleaning(payload):
        # 颜色值里没有汉字 → 已经是目标语言，清洗只会改坏。原样保留。
        props = [p for p in (payload.get("skuPropertyList") or [])
                 if isinstance(p, dict)]
        logger.info("颜色值无中文，跳过颜色清洗 detailId=%s", detail_id)
        _spec_dropped = _drop_unrecognized_spec_values(payload)
        if _spec_dropped:
            logger.info("规格值删除 %d 档认不出的 detailId=%s",
                        _spec_dropped, detail_id)
        # === 自愈：把这次判断回写成标记（2026-11-27）===
        #
        # 负责人口径：「不是已经让你加了文字/图片是否处理的标记吗」。
        #
        # 标记是**缓存**，语言检测才是**事实**。标记上线之前就已经翻译过的
        # 存量草稿一件标记都没有（昨晚翻译的那批全在这类），所以第一次走到
        # 这里时 text_done 必然是 False —— 只能靠语言检测兜。
        # 兜住之后必须**立刻补上标记**，下次就走快路径，不必再逐件判断，
        # 也不会因为以后改了什么检测逻辑又退回清洗。
        draft_mark_service.mark_text_done(
            account_id=int(account.id), detail_id=str(detail_id),
            shop_id=str(shop_id), language=str(language or ""))
        logger.info("存量草稿补写文字标记 detailId=%s", detail_id)
    elif _fill_spec_attr_ids(
            db, client, payload, shop_id=shop_id,
            site=str(info.get("site") or account.site or "")):
        props = _clean_color_props(payload)
        # 尺码值也要清：供应商在码数后面写销售建议，翻译后超 50 字符被妙手拒收。
        _spec_dropped = _drop_unrecognized_spec_values(payload)
        if _spec_dropped:
            logger.info("规格值删除 %d 档认不出的 detailId=%s",
                        _spec_dropped, detail_id)
    else:
        # 拿不到类目 attrId 就不要清洗颜色。
        #
        # 为什么：妙手只有拿到 attrId 才会按提交的规格重建草稿规格表；
        # attrId 为空时它按草稿原有的规格值逐字匹配，我们不洗值原样提交反而
        # 是对的，洗过的值必然对不上（报「SKU【米色-41】不存在」）。
        # 宁可这次不清洗（下次补上 attrId 再清），也不能产出存不进去的商品。
        props = [p for p in (payload.get("skuPropertyList") or [])
                 if isinstance(p, dict)]
        logger.warning("类目规格 attrId 不可用，本次跳过颜色清洗 detailId=%s", detail_id)

    # 必要字段诊断（老版 product_workflow.diagnose_item）。
    # 顺序与老版一致：先判翻译覆盖，再判字段齐备；两项都过才继续。
    # 拦在写库前，避免把「缺重量 / SKU 价格为 0 / 无包裹尺寸」的商品存进来，
    # 那种货上架时会被平台直接拒掉。
    #
    # 诊断对象必须是「即将入库的 payload」，不是上游原始 info：
    # 包裹长宽高是此时才从 workflow.packageDimensions 写进 payload 的
    # （见上面的 payload.update(dimensions)），上游 info 里根本没有这三个字段，
    # 拿 info 去查会恒定报 missing_packageLength/Width/Height，等于每件都处理失败。
    # 老版 diagnose 用的就是拼装后的商品结构，这里对齐。
    diagnose_issues = product_service.diagnose(payload)
    blocking = [item for item in diagnose_issues
                if item.get("severity") != "warning"]
    if blocking and enforce_pre_save:
        raise errors.unprocessable(
            "商品必要字段诊断未通过：" + "；".join(
                str(item.get("message") or item.get("code")) for item in blocking),
            diagnostics=diagnose_issues,
        )

    # 保存前校验（老版 _pre_save_issues 的 10 条规则）。
    # 必须在 build_product 之前：不合格的商品不该进库，而不是进库后再标记。
    #
    # 两道硬闸门（老版 prepare_shoe 的 review_main_images 与标题复核）在这里先算：
    # 老版这两处都是「抛错即停」，新版一度退化成只往 report 里写标记，结果是带
    # 中文/工厂图的主图和含需复核词的标题能一路进库 —— 上架才被平台拒。
    # 闸门要拿到「即将入库的那份」payload，所以必须在 clean_title 之后算。
    gate = gate_service.pre_save_gate(
        db, payload,
        allow_title_review=allow_title_review,
        allow_image_review=allow_image_review,
        skip_images=skip_image_review,
    )
    # 工厂图剔除（老版 review_main_images 里 action=="remove" 的那步）。
    # 只报告不删等于把问题推给运营逐件手删；闸门已确认「剔完还有图」，
    # 这里按 index 从后往前删，避免前面的下标失效。
    dropped_images = _drop_main_images(payload, gate.get("removeIndexes") or [])
    # 详情图违规图剔除（2026-12-08 新增）。
    #
    # 在此之前详情图的 OCR 结论只用来「决定翻不翻译」，判了 remove 的图
    # 仍然留在 notes 里跟着上架。实测 id=466 有 2 张 ODM 厂家宣传图这样挂着。
    # 这里把闸门给出的 removeUrls 从 notes HTML 里真正删掉。
    dropped_detail = _drop_detail_images(
        payload, (gate.get("detail") or {}).get("removeUrls") or [])
    # 主图去重 + 截到平台上限 9 张。
    # 采集回来的主图经常 15~20 张，以前靠 pre_save_check 报
    # 「main image count exceeds its configured limit」拦下来让人手删；
    # 负责人 2026-11-09 定的口径是「最多保留前九张」，所以这里直接截，
    # 不再让正常商品卡在这一步。
    main_urls = [str(u) for u in (payload.get("imgUrls") or [])
                 if isinstance(u, str) and u.strip()]
    unique_main = list(dict.fromkeys(main_urls))[:MAIN_IMAGE_LIMIT]
    if unique_main != payload.get("imgUrls"):
        payload["imgUrls"] = unique_main

    issues = pre_save_check.pre_save_issues(
        info, payload, coverage,
        main_limit=MAIN_IMAGE_LIMIT,
        detail_limit=DETAIL_IMAGE_HARD_LIMIT,
        # 尺寸与尺码图已经写进 payload 了，这里传真值让规则 3/4 真正生效
        package_dimensions=dimensions,
        size_chart_url=chart_url if wants_chart else "",
        # 图片处理在本流程里是**开着**的：主图截断、详情图清洗（删文字/厂家图/
        # 尺码图/去重）都在写回之前做了。传 False 会触发规则 8
        # 「关掉图片处理却改了图片字段」，把每一次正常清洗都判成异常
        # （2026-11-09 实测：detail_images 一清就报 image fields changed）。
        process_images_enabled=True,
        image_only=False,
        pricing_enabled=template is not None,
        # 手动入库（automation_result=False）会把售价改写成拿货价口径，
        # 属于预期内改写；不告诉校验这一点，每件手动入库都会报
        # 「one or more price fields changed」。只放行 price/priceIncludeVat。
        warehouse_purchase_pricing=(template is None),
        # 闸门结果并进 issue 清单：规则 13/14 与上面 gate 共用同一份判定，
        # 各写一套迟早出现「预览说有、入仓说没有」。
        title_review_words=(gate.get("title") or {}).get("reviewWords") or [],
        image_review_pending=gate.get("images"),
        requirements=requirements,
    )
    # 产品标准自动修复（负责人 2026-11-05 定）：新采集的商品必须自动套用
    # 现在这套入库标准，不能靠事后手工脚本补。
    #   · 只在真要落库时修（save=false 的预览不动物理数据）
    #   · 修完重跑一遍 issues，让「修没修好」体现在同一份清单里
    standard_report: dict[str, Any] = {}
    if enforce_pre_save and isinstance(payload, dict):
        try:
            from services import product_standard

            _cat_name = product_service.category_label(payload)
            _verdict = product_standard.validate(
                payload, category_name=_cat_name,
                language=str(language or payload.get("language") or ""))
            if not _verdict["ok"]:
                _repaired, _notes = product_standard.repair(
                    payload, category_name=_cat_name,
                    language=str(language or payload.get("language") or ""))
                payload.clear()
                payload.update(_repaired)
                standard_report = {
                    "before": _verdict["issues"][:20],
                    "fixes": _notes[:20],
                }
                # 修完再校验一次：真正修不好的（如字段缺失）才继续报错
                _again = product_standard.validate(
                    payload, category_name=_cat_name,
                    language=str(language or payload.get("language") or ""))
                if _again["ok"]:
                    # 已修好，清掉旧的 issue 清单，避免误拦
                    issues = [
                        i for i in issues
                        if i not in set(_verdict["issues"])
                    ]
                standard_report["after"] = _again["issues"][:20]
        except Exception as exc:  # noqa: BLE001 - 修复失败不阻断入库主流程
            logger.warning("产品标准自动修复失败 detailId=%s：%s", detail_id, exc)
            standard_report = {"error": str(exc)[:200]}

    # 闸门阻断排在规则清单前面报：它是「停下等人看」，比字段缺失更该先说。
    blocks = gate.get("blocks") or []
    if blocks and enforce_pre_save:
        raise errors.unprocessable(
            "保存前校验未通过：" + "；".join(str(b.get("message") or "") for b in blocks),
            issues=[str(b.get("message") or "") for b in blocks],
            blocks=blocks,
            gate=gate,
        )
    # 预览（save=false）只回滚不写库，不该被拦：用户得先看到问题才能去改。
    # 只有真正要落库时才阻断。
    if issues and enforce_pre_save:
        raise errors.unprocessable(
            "保存前校验未通过：" + "；".join(issues),
            issues=issues,
            missingFields=coverage.get("missingFields") or [],
            categoryMessage=category_message,
        )

    # 妙手不接受 skuMap 里的 null：itemNum / identifierCode 这类字段传 null 时，
    # 平台解析规格会失败，报「SKU【米色-41】不存在」——看起来像颜色对不上，
    # 实际是空值把规格解析弄崩了（2026-11-09 实测：同样数据把 null 字段去掉就能存）。
    _strip_null_sku_fields(payload)
    _restore_sku_key_order(payload, info)

    # ===== 最后一步：翻译 =====
    # 走到这里，标题、图片、类目、颜色、重量、尺寸、价格都已在中文上处理完。
    # 中文阶段清洗有两层意义：中文颜色词表/违规词表/工厂图判定都是为中文写的，
    # 拿马来语去撞会把颜色洗坏（HD866 kuning air → Kuning，SKU 对不上）。
    #
    # 已翻译过（无汉字）就不重复翻译，否则拿马来语当中文源文再译一遍。
    if not text_done and _needs_translation(payload, language) \
            and _payload_has_chinese(payload):
        # 覆盖率检查的「源」必须是**上游原文**（info），不是已经处理过的 payload：
        # payload 走到这里已经换过图片、算过价格、清洗过颜色，结构上与译文对不上，
        # 拿它做源会把「我们把字段改成别的形态」误判成「漏翻」，
        # 报「translation coverage is incomplete」把整件商品挡在入库外（实测）。
        translated, translation_report = product_service.translated_info(
            client, payload, language)
        coverage = translation_coverage.translation_coverage(
            info, translated, target_language=str(language or "ms"))
        translation_report = {**translation_report, "coverage": coverage}
        # 只把译文字段写回，价格/重量/尺寸/图片/规格 id 一个字都不动：
        # translated_info 会把整块 info 换掉，直接赋值等于把前面几步全部作废。
        payload = merge_translated_fields(payload, translated, language=str(language or "ms"))
        # ## 译文没生效就不许落库（2026-12-15）
        #
        # 负责人：「为什么标题还能是中文的」「？这就是你干的吗」。
        #
        # 现场商品 1092（detail 3606984775）：16:55 处理完，标题还是中文，
        # 但 `text_done` 标记照样被写成 True（16:55:33）；16:57 再处理时
        # 日志「文字已处理过，跳过中文清洗与翻译」→ 以后永远跳过翻译，
        # 中文标题被一路保存进成品仓库。coverage 里明写着
        # missingFields: ["title", ...]、complete: False，却没人看它。
        #
        # 根因：`pre_save_issues`（带 coverage 的那次校验）在翻译**之前**
        # 就跑完了（那时 coverage 是空的），翻译之后算出来的 coverage
        # 没有任何地方校验 —— 等于翻译结果没人验收。
        #
        # 修法：翻译后立刻校验标题。仍是中文 → 抛错，让这一件失败（用户能看到
        # 「翻译未生效」，重试一次即可），绝不把没翻译的商品当成功存进去。
        if _has_chinese(str(payload.get("title") or "")):
            raise errors.unprocessable(
                "翻译未生效：标题仍是中文，已停止保存，请重试这一件",
                coverage=coverage,
            )
        # 译文可能比原中文长很多，标题会重新超 255（2026-11-28）。
        #
        # 上面 `clean_title` 的截断作用在**中文原文**上；马来语/英语译完
        # 常常更长 —— 实测一件原文 240 字的中文标题译后变 262 字，
        # 妙手拒：「产品标题长度不能超过:255,当前长度:262」，整件作废。
        # 所以翻译合并后必须再截一次。
        merged_title = str(payload.get("title") or "")
        if len(merged_title) > word_service.TITLE_MAX_LEN:
            payload["title"] = merged_title[:word_service.TITLE_MAX_LEN].rsplit(" ", 1)[0]                 if " " in merged_title[:word_service.TITLE_MAX_LEN][-30:]                 else merged_title[:word_service.TITLE_MAX_LEN]
        # ## 译文再清一次违规词（2026-12-16）
        #
        # 上面那次 `clean_title` 跑在**中文原文**上。翻译会把中文词换成外语写法
        # （「淘宝」→ "Taobao"），词库里只有中文写法时译文就漏掉了 ——
        # 妙手发布校验按它自己的违禁词表判：「产品含有违禁词(taobao,Taobao)」，
        # 整件发布失败。现场 pid 930 / 1074 的标题结尾就是
        # "produk popular di Taobao."。
        #
        # 译后再按词库清一次（词库中/英/马来三语都收），删掉的词并进
        # removed_words，入库报告的 removedWords 能看到。
        _translated_title, _removed_after = word_service.clean_title(
            str(payload.get("title") or ""), words)
        if _removed_after:
            payload["title"] = _translated_title
            removed_words = list(removed_words or []) + list(_removed_after)
        # 颜色清洗在翻译前跑，清洗后的 props 引用的是中文版；翻译后必须更新
        # props 指向译后版本，否则 2958 行会把译文覆盖掉（2026-11-13 实测）。
        if props:
            props = payload.get("skuPropertyList") or []

    draft_verified = False
    if enforce_pre_save:
        # A local warehouse write is not proof that the processed draft reached Miaoshou.
        # Publish must only follow a verified upstream save of this exact payload.
        #
        # 提交用**副本**剔除只服务本地的字段（colorMap/sizeMap/translation 等）：
        # 这些字段要留在库里给详情页和译文核对用，直接改 payload 会让入库后的
        # 商品丢掉它们（2026-11-09 实测：probe_img_wire 的 translation 字段被删，
        # 11 项断言只剩 4 项通过）。妙手那边仍然拿不到这些多余字段。
        _mark("before_save_draft")
        upstream_payload = _strip_local_only_fields(deepcopy(payload))
        _save_processed_draft(
            client, detail_id=str(detail_id), shop_id=str(shop_id),
            oss_md5=str(block["ossMd5"]), payload=upstream_payload, original=info,
            coverage=coverage, pricing_enabled=template is not None,
            warehouse_purchase_pricing=(template is None),
            _mark_account_id=int(account.id),
            _mark_language=str(language or ""),
        )
        _mark("after_save_draft")
        # 文字处理已完成（无论读回核验结果如何）。
        # 丢弃本 session 里的草稿标记缓存，让下游读到刚写进去的标记。
        text_done = True
        db.expire_all()
        draft_verified = True

    # 入库 = 进「自动化结果」暂存区，**不搬图片**。
    #
    # ## 为什么这里不搬（2026-11-21 修正）
    #
    # 负责人：
    #   「为什么这些自动化处理好的在自动化结果里面，我还没有从自动化结果里面
    #     把这些东西加入仓库，你就把图片从临时仓库加入永久仓库了，
    #     要是其中有哪些我不需要没加入成品仓库呢」
    #
    # 原来这一步就把图从 auto-temp 搬进 products 永久区。问题：
    #   · 处理完只是进「自动化结果」暂存区，用户还没决定要不要；
    #   · 一旦用户点删除（不要了），永久区已经留下一批没人认领的图，
    #     而且原文件被 unlink 了，连回滚都做不到。
    #
    # 现在搬运挪到 `admit_automation_results`（用户确认「加入成品仓库」
    # 那一刻）。图床两区的分工不变：auto-temp 临时区 14 天清理、
    # products 成品区长期保留 —— 只是「什么时候搬」改成跟用户的决定对齐。
    #
    # 直接入仓的路径（不走自动化结果、手动从采集箱导入）仍然在这里搬，
    # 因为那种情况没有「暂存待确认」这一步。
    if not automation_result:
        try:
            from services import image_upload

            promote_report = image_upload.promote_payload_images(payload)
            if promote_report.get("moved"):
                logger.info("入库搬运图片到成品区 detailId=%s moved=%s failed=%s",
                            detail_id, promote_report.get("moved"),
                            promote_report.get("failed"))
        except Exception as exc:  # noqa: BLE001 - 搬运失败不阻断入库
            logger.warning("图片搬运到成品区失败 detailId=%s：%s", detail_id, exc)
            promote_report = {"error": str(exc)[:160]}

    _mark("before_build")
    key = product_key(detail_id, shop_id)
    fields = product_service.build_product(
        info=payload, detail_id=detail_id, shop_id=shop_id, account_id=account.id,
        shop_name=_shop_name(db, account, shop_id), language=language,
        category_id=category_row.id if category_row else None,
        category_name=(category_row.name_cn or category_row.name) if category_row else
        product_service.category_label(payload),
        site=str(info.get("site") or account.site or ""),
    )
    existing = (db.query(Product)
                .filter(Product.account_id == account.id,
                        Product.warehouse_key == key)
                .one_or_none())

    fields.setdefault("payload", {})
    if isinstance(fields["payload"], dict):
        fields["payload"]["translation"] = translation_report
        if props:
            fields["payload"]["skuPropertyList"] = props
        if violation_hits:
            fields["payload"]["violations"] = violation_hits
        if removed_words:
            fields["payload"]["removedWords"] = removed_words
    product = product_service.upsert_product(db, account.id, fields, warehouse_key=key)
    if automation_result:
        product.automation_images = None
    if automation_result and (existing is None or existing.automation_result):
        product.automation_result = True
    if existing is not None:
        # 重复入仓不重置认领状态与分组
        product.claimed = existing.claimed
        product.claimed_at = existing.claimed_at
        product.claimed_shop_id = existing.claimed_shop_id
        product.status = existing.status or "ready"
        if existing.group_id:
            product.group_id = existing.group_id
            product.group_name = existing.group_name
    if group_id not in (None, ""):
        apply_group(db, product, group_id=group_id, set_group=True)
    # 最后改的人：重复入仓时也要刷新（这次是另一个人点的保存）
    if operator_id is not None:
        product.operator_id = operator_id
    # 版本号不在这里推：product_service.upsert_product 已经推过一次
    # （入仓是整份覆盖 payload 的最典型路径），这里再推一次会让一次保存跳两版，
    # 前端的 revision 立刻半新半旧，排查时看不出规律。
    db.flush()

    # 译文图写回（老版第 1928-1938 行）。位置是刻意的，三处依赖都在它之前：
    #   · 重量 / 包裹尺寸 / 尺码图先算完并写进 payload；
    #   · pre_save_check 已经跑过。它按「关掉图片处理就别动图片字段」判定
    #     （process_images_enabled=False），把译文图写回放在它之前会让每一件
    #     翻过图的商品都被 rule 8 挡住、整批入不了仓；
    #   · product 行已落库，ImageJob.product_id 才对得上。
    # 图片没翻完是常态，这一步失败只降级、不抛错，所以放在 return 前的最后一格。
    #
    # 在深拷贝上改、再整份赋值：JSON 列不会感知就地 mutation，直接改
    # product.payload 里的字典不会产生 UPDATE。
    updated_payload = deepcopy(product.payload) if isinstance(product.payload, dict) else {}
    image_applied = (apply_image_results(db, product, updated_payload)
                     if not automation_result else {"replaced": 0})
    if image_applied.get("replaced"):
        product.payload = updated_payload
        # 展示字段跟着走，否则列表页与详情页看到的还是原图
        images = product_service.main_images(updated_payload)
        product.images = images
        product.detail_images = product_service.detail_images(updated_payload)
        product.sku_properties = product_service.sku_properties(updated_payload)
        if images:
            product.cover = images[0]
        db.flush()

    # Bind the upstream readback result to this exact product revision. A local
    # image replacement happens after the upstream save, so it invalidates proof.
    product.draft_verified_revision = (
        int(product.revision) if draft_verified and not image_applied.get("replaced")
        else None
    )
    db.flush()

    names = account_names(db)
    operators = operator_names(db)
    body = serialize(product, account_name=names.get(product.account_id or 0, ""),
                     operator_name=operators.get(product.operator_id or 0, ""))
    body["imageApplied"] = image_applied
    # 类目来源与兜底提示要让运营看见：AI 匹配上的和手动选好的，风险不一样。
    body["categorySource"] = category_source
    if category_message:
        body["categoryMessage"] = category_message
    if dropped_images:
        body["droppedImages"] = dropped_images
    # 详情图剔除数量一并返回，界面能显示「本次剔除 N 张详情图」
    if dropped_detail:
        body["droppedDetailImages"] = dropped_detail
    # 两阶段保存的核对摘要（老版 payloadReview）。预览（save=false）时把它交给
    # 运营核对，确认阶段带上 payloadHash 回来，服务端重算一次比对 —— 中间商品
    # 在上游被改过、或图片翻译晚到改了图，hash 就对不上，保存会被拒。
    # 这是「核对过的和真存进去的是同一份」的唯一保证。
    body["payloadReview"] = payload_review(
        product, payload if isinstance(payload, dict) else {},
        coverage=coverage, issues=issues, gate=gate,
        category_source=category_source, category_message=category_message)
    body["draftSaved"] = draft_verified
    body["draftVerified"] = draft_verified
    if standard_report:
        # 让运营看见「这件商品被自动修了什么」，而不是悄悄改掉
        body["standardRepair"] = standard_report
    if isinstance(image_store_report, dict) and image_store_report.get("stored"):
        body["imageStore"] = image_store_report

    # 链接池自动更新（负责人 2026-10-30 明确「老版就是自动的」）：
    # 每次入仓都顺手把商品的 1688 货源链接收进池子，跨店认领/发布要用它重建载体。
    # 失败只记日志——补池是副产品，不能因为补不上就让入仓失败。
    #
    # **2026-11-20 修（负责人指出载体链接错配）**：
    # 原来只把链接收进**池子**，没有写进**这件商品自己的 payload**。
    # 后果：载体生成时从池子轮换取链接，跟商品真实货源无关；
    # 用成品覆盖载体后，标题/图/价/SKU 全对，但采购链接还是载体自己那条 ——
    # 店铺出单后采购员照着错误链接买货。
    # 实测：532 件商品 0 件存货源字段，妙手接口也不返回链接，
    # 采集箱原件多数已删 —— **入仓这一刻是唯一能拿到链接的时机**。
    try:
        from services import carrier_service as _carrier
        from services import source_link as _source

        payload_dict = payload if isinstance(payload, dict) else {}
        _added = _carrier.harvest_from_payloads(db, [payload_dict])
        if _added:
            logger.info("入仓自动补充货源链接 detailId=%s 新增=%s", detail_id, _added)

        # 把货源**存到这件商品上**（这才是载体该用的链接）。
        # 优先用入仓前抓到的 source_captured，没有再试 payload 里的历史字段。
        captured = dict(source_captured or {})
        if not captured:
            captured = _source.capture_from_payload(payload_dict)
        if captured and product is not None:
            stored = deepcopy(product.payload) if isinstance(product.payload, dict) else {}
            if _source.attach_source(stored, captured):
                product.payload = stored
                db.flush()
                logger.info("入仓已记录货源链接 detailId=%s url=%s",
                            detail_id, captured.get("sourceUrl"))
    except Exception as exc:  # noqa: BLE001 - 补池失败不影响入仓
        logger.warning("入仓自动补充货源链接失败 detailId=%s：%s", detail_id, exc)

    # 分段耗时打一行日志（2026-11-28）。负责人：「每个部分具体花费多少时间」。
    # 格式固定，方便直接 grep / 汇总：
    #   耗时明细 detailId=xxx 总=12345ms 拉详情=800 类目=120 图片固化=8000 ...
    try:
        _mark("done")
        _stages = [
            ("拉详情", _marks.get("start", 0.0)),
            ("图片固化", _marks.get("after_image_store", 0.0) - _marks.get("before_image_store", 0.0)),
            ("OCR", _marks.get("after_ocr", 0.0) - _marks.get("after_image_store", 0.0)),
            ("写回妙手", _marks.get("after_save_draft", 0.0) - _marks.get("before_save_draft", 0.0)),
            ("建库", _marks.get("done", 0.0) - _marks.get("before_build", 0.0)),
        ]
        _total = _marks.get("done", 0.0)
        _parts = " ".join(f"{_n}={_v:.0f}ms" for _n, _v in _stages if _v > 0)
        logger.info("耗时明细 detailId=%s 总=%.0fms %s", detail_id, _total, _parts)
        body["timings"] = {_n: round(_v) for _n, _v in _stages}
        body["timings"]["total"] = round(_total)
    except Exception:  # noqa: BLE001 - 计时失败绝不能影响返回
        pass

    return body


def apply_transformed_payload(db: Session, product: Product,
                              payload: dict[str, Any],
                              report: Mapping[str, Any]) -> None:
    """把批量变换的结果写回仓库行（payload + 展示字段同步刷新）。

    只更新受影响的展示字段：标题、价格区间、主图。认领状态、分组、
    类目这些用户手工整理过的东西一律不动——批量改价不该顺带改归属。
    """
    from services import product_service

    product.payload = payload
    if report.get("title"):
        product.title = str(payload.get("title") or product.title or "")
    # 注意 price_min/price_max 是**采购价**区间（originPrice 优先），
    # 批量改价只动 price / priceIncludeVat，采购价没变，不能跟着刷。
    if report.get("images"):
        images = product_service.main_images(payload)
        product.images = images
        product.detail_images = product_service.detail_images(payload)
        if images:
            product.cover = images[0]
    from core.utils import now_ts

    product.updated_at = now_ts()
    # 批量变换（改价/删图/改标题）也是一次写库，同样要推进版本号。
    bump_revision(product)
    db.flush()


def apply_image_limits(payload, *, main_limit=0, detail_limit=0, sku_limit=0,
                      group_id=None):
    """按处理设置真正截断主图 / 详情图 / SKU 图与颜色。

    负责人口径（2026-11-11）：界面上的「主图数量 / 详情图数量 / SKU 图数量」
    是**保留几张**，不是「翻译几张」；SKU 图数量 = 颜色数，设 4 就只保留
    4 个颜色（连带删其余 SKU）。0 表示不限制。
    **颜色上限不套用于受限分组**（负责人 2026-11-19）：
    自营海外仓 / 海外仓定制款 / 精品这三个组是精品线，颜色多少由厂家定。
    运营不能因为「颜色数量=9」把它们裁掉 —— 那等于改商品本身。
    这三个组超过 9 种颜色是正常的，不裁。
    主图 / 详情图的上限仍然生效：那两个是展示取舍，颜色是商品本体。
    """
    from services import group_access, pre_save_check

    report = {}

    # 受限分组豁免颜色上限。
    if sku_limit and group_access.is_restricted_group_id(group_id):
        report["colors"] = {"skipped": "受限分组不限制颜色数量"}
        sku_limit = 0

    # 主图：先去重再截断。
    #
    # 上游主图里同一张图重复出现很常见（1688 把一张图同时挂在多个位置），
    # 不去重就按「前 N 张」取，重复占位会让真正的第 N 张被挤掉，
    # 且入库时按唯一性去重后张数又变少（2026-11-11 实测：设 9 张、
    # 上游 13 张，截出 9 张里 2 张重复，最终入库只有 7 张）。
    main_raw = [u for u in (payload.get("imgUrls") or []) if isinstance(u, str)]
    main = list(dict.fromkeys(main_raw))
    if len(main) != len(main_raw):
        report["main_dedup"] = {"before": len(main_raw), "after": len(main)}
    if main_limit and main_limit > 0 and len(main) > main_limit:
        report["main"] = {"before": len(main), "after": main_limit}
        main = main[:main_limit]
    payload["imgUrls"] = main

    # 详情图
    if detail_limit and detail_limit > 0:
        detail_raw = pre_save_check.extract_detail_image_urls(payload.get("notes"))
        detail = list(dict.fromkeys(detail_raw))
        if len(detail) != len(detail_raw):
            report["detail_dedup"] = {"before": len(detail_raw), "after": len(detail)}
        if len(detail) > detail_limit:
            report["detail"] = {"before": len(detail), "after": detail_limit}
            detail = detail[:detail_limit]
        payload["notes"] = pre_save_check.detail_images_only(detail)

    # 颜色 / SKU 图（同一维度：一个颜色一张 SKU 图）
    #
    # 2026-11-19 修：原来用 `attrId == "100000"` 认颜色属性，但生产库里
    # 一半商品的 attrId 是 `None` 或空串（不同来源的商品数据不一样）：
    #   product 426  Warna  attrId=100000  ✅ 能匹配
    #   product 29   颜色   attrId=None    ❌ 被跳过 → 颜色数完全没限制
    #   product 467  Warna  attrId=100000 / 尺码 attrId=''
    # 于是「SKU 图数量=4」对那些商品毫无作用，颜色该有几个还是几个。
    #
    # 现在改成三级判定，任一命中就算颜色维度：
    #   ① attrId == "100000"（妙手约定的颜色 attrId）
    #   ② 属性名是颜色（Warna / 颜色 / Color / Colour）
    #   ③ 该属性的值里带 SKU 图（imgUrl）—— 只有颜色值才会挂图，
    #      尺码值的 imgUrl 永远是空的，这是最可靠的判据
    # 三条都不中才当成非颜色维度跳过。
    if sku_limit and sku_limit > 0:
        for prop in (payload.get("skuPropertyList") or []):
            if not isinstance(prop, dict):
                continue
            if not _is_color_property(prop):
                continue
            values = [v for v in (prop.get("attrValueList") or [])
                      if isinstance(v, dict)]
            if len(values) <= sku_limit:
                break
            kept = values[:sku_limit]
            report["colors"] = {"before": len(values), "after": len(kept)}
            prop["attrValueList"] = kept
            sku_map = payload.get("skuMap")
            if isinstance(sku_map, dict):
                # skuMap 的 key 格式是 `;颜色值;尺码值;`（**属性值文本**，不是
                # attrValueId）。2026-11-19 实测 product 48：
                #     attrValueId='2d64a58af5'  attrValue='350 Black and Gray'
                #     skuMap key = ';350 Black and Gray;35;'
                # 原来这里拿 attrValueId 去比对 key，永远匹配不上，
                # 于是颜色值被删了、SKU 全留着 —— 留下的是没有属性定义的
                # 孤儿 SKU，发布时必然报错。这是颜色截断的第二个 bug。
                #
                # 现在同时用两种标识比对，任一命中即删，兼容不同来源的数据：
                #   ① 属性值文本（skuMap 的实际格式）
                #   ② attrValueId（少数来源确实用 ID 做 key）
                dropped_text = {str(v.get("attrValue") or "").strip()
                                for v in values[sku_limit:]}
                dropped_ids = {str(v.get("attrValueId") or "").strip()
                               for v in values[sku_limit:]}
                dropped_text.discard("")
                dropped_ids.discard("")
                dropped = 0
                for key in list(sku_map.keys()):
                    parts = [x.strip() for x in str(key).split(";") if x.strip()]
                    if any(p in dropped_text or p in dropped_ids for p in parts):
                        sku_map.pop(key, None)
                        dropped += 1
                report["sku"] = {"dropped": dropped,
                                 "before": len(sku_map) + dropped,
                                 "after": len(sku_map)}
                # colorMap / sizeMap 也要同步裁掉（2026-11-19 修）。
                #
                # 这两张表是 build_product 写进 payload 的展示快照，
                # 只服务本地详情页，不发给妙手（见 _LOCAL_ONLY_PAYLOAD_FIELDS）。
                # 但它们里面**挂着图片地址**：裁掉颜色后若不同步裁这两张表，
                # 被删颜色的图会一直留在 payload 里 → 入库搬运时被搬进成品区
                # → 成品区堆一堆用不到的图。（负责人 2026-11-19 明确指出：
                # 「多余的颜色是清理的，这些图片不能同步传到成品区里面」。）
                #
                # 实测生产：8 件商品的 colorMap 条目数多于实际颜色数，
                # product 472 是 20 条对 9 色（多出的 11 条里有尺码，
                # 那是 product_standard 的另一处 bug，已一并修）。
                for map_key in ("colorMap", "sizeMap"):
                    table = payload.get(map_key)
                    if not isinstance(table, dict) or not table:
                        continue
                    removed = 0
                    for label in list(table.keys()):
                        probe = str(label).strip()
                        if probe and (probe in dropped_text or probe in dropped_ids):
                            table.pop(label, None)
                            removed += 1
                    if removed:
                        report[map_key] = {"dropped": removed,
                                           "after": len(table)}
            break
    return report


# 颜色属性的通用名（含马来/印尼/越南/泰国等站点常见写法）
_COLOR_ATTR_NAMES = ("warna", "颜色", "颜色分类", "color", "colour", "màu",
                     "màu sắc", "สี", "mau", "cor")
_COLOR_ATTR_ID = "100000"

# 尺码维度的通用名。出现在这个清单里的属性，即使值上挂了图也不算颜色 ——
# 历史数据里 product_standard 给尺码值补过图，会让「值里带图」这条兜底误判。
_SIZE_ATTR_NAMES = ("尺码", "尺寸", "尺寸表", "size", "saiz", "ukuran",
                    "ขนาด", "kích thước", "kích cỡ", "サイズ")


def _is_color_property(prop: Mapping[str, Any]) -> bool:
    """这个 SKU 属性是不是「颜色」维度。

    为什么不能只看 attrId（2026-11-19 实测）：生产库里各来源的
    attrId 不统一，有的是妙手约定的 100000，有的是 None 或空串。
    只看 attrId 会让一半商品的颜色上限失效。
    """
    if str(prop.get("attrId") or "").strip() == _COLOR_ATTR_ID:
        return True

    name = str(prop.get("attrNameCn") or prop.get("attrName")
               or prop.get("propName") or "").strip().lower()
    if name:
        # 名字明确是尺码的，**绝不能**算颜色（2026-11-19 补）。
        #
        # 三级判定里「值上挂图」这条兜底会被历史数据骗到：
        # `product_standard` 早期给尺码值也补过图，于是尺码属性满足了
        # 「值里有图」→ 被判成颜色 → 颜色上限拿尺码值去截断，
        # 真正要限的颜色反而没限。
        # 实测 5 件：472(尺码) / 381(saiz) / 395(saiz) / 248(saiz) / 392(saiz)。
        if name in _SIZE_ATTR_NAMES:
            return False
        # 完全相等或包含关系都算（"Warna" / "颜色分类" / "Color Name"）
        for candidate in _COLOR_ATTR_NAMES:
            if name == candidate or candidate in name:
                return True

    # 最可靠：值上挂了图就是颜色维度。尺码值的 imgUrl 恒为空串。
    for value in (prop.get("attrValueList") or []):
        if not isinstance(value, Mapping):
            continue
        if _is_image_url(value.get("imgUrl")):
            return True
        if _is_image_url(value.get("imageUrl")):
            return True
        if isinstance(value.get("imgUrls"), list) and any(
                _is_image_url(u) for u in value["imgUrls"]):
            return True
        supplementary = value.get("supplementarySkuImageUrls")
        if isinstance(supplementary, str) and _is_image_url(supplementary):
            return True
        if isinstance(supplementary, list) and any(
                _is_image_url(u) for u in supplementary):
            return True
    return False

def clean_detail_images(payload: dict[str, Any], *,
                       limit: int = DETAIL_IMAGE_HARD_LIMIT,
                       rows_by_url: Mapping[str, Mapping[str, Any]] | None = None
                       ) -> dict[str, Any]:
    """详情区只留图片：删文字、删厂家宣传图、删尺码图、去重、截上限。

    负责人口径（2026-11-09）：
      · 详情里除了图片什么都不要——中英文空白、段落文字全部清掉；
      · 厂家宣传图（厂房/招商/联系方式）和尺码对照图，出现在详情图里是废图；
      · 同一张图重复出现只留一张；
      · 最多 limit 张（平台硬上限）。

    OCR 结果由调用方传进来（rows_by_url），拿不到就不做内容判定——
    网络抖动时按原样保留，宁可不删也不误删用户要的图。
    """
    from services import pre_save_check

    urls = pre_save_check.extract_detail_image_urls(payload.get("notes"))
    kept: list[str] = []
    seen: set[str] = set()
    dropped: list[dict[str, str]] = []
    for url in urls:
        cleaned = str(url or "").strip()
        if not cleaned:
            continue
        if cleaned in seen:
            dropped.append({"url": cleaned, "reason": "重复图片"})
            continue
        row = (rows_by_url or {}).get(cleaned) or {}
        action = str(row.get("action") or "")
        if action == "remove":
            dropped.append({"url": cleaned,
                            "reason": str(row.get("reason") or "厂家宣传/尺码图")})
            continue
        seen.add(cleaned)
        if len(kept) >= limit:
            dropped.append({"url": cleaned, "reason": f"超过详情图上限 {limit} 张"})
            continue
        kept.append(cleaned)
    payload["notes"] = pre_save_check.detail_images_only(kept)
    return {"kept": len(kept), "dropped": dropped,
            "before": len(urls), "after": len(kept)}


def analyze_payload_images(payload: dict[str, Any], *, retry: bool = False
                           ) -> dict[str, Any]:
    """对主图 / 详情图 / SKU 图统一做一次 OCR 分类。

    返回 {main: [...], detail: [...], sku: [...]}，每项是 analyze 的原始行。
    三类分开返回是为了让调用方按图位决策：主图删掉后要补位，详情图删掉直接不要，
    SKU 图删掉要重排颜色。
    """
    from services import image_review_service, pre_save_check

    def _rows(urls: list[str]) -> list[dict[str, Any]]:
        urls = [str(u) for u in urls if isinstance(u, str) and u.startswith("http")]
        if not urls:
            return []
        try:
            return image_review_service.analyze(urls, limit=len(urls), retry=retry)
        except Exception as exc:  # noqa: BLE001 - OCR 不可用不阻断入库
            logger.warning("图片 OCR 不可用，跳过内容判定：%s", exc)
            return []

    return {
        "main": _rows(list(payload.get("imgUrls") or [])),
        "detail": _rows(pre_save_check.extract_detail_image_urls(payload.get("notes"))),
        "sku": _rows([item["url"] for item in sku_image_sources(payload)]),
    }


def rows_index(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """OCR 行按 URL 建索引，供清洗函数查。"""
    return {str(row.get("url") or ""): dict(row) for row in rows
            if isinstance(row, Mapping) and row.get("url")}


def _drop_detail_images(payload: dict[str, Any], urls: Iterable[Any]) -> int:
    """从详情 HTML（`notes`）里删掉判为违规的 `<img>`，返回删掉几张。

    ## 为什么必须有这一步（2026-12-08 实测）

    `select_translatable_images` 会对详情图跑 OCR，判 `remove` 的图会从
    「要翻译」的名单里剔掉 —— 但**只是不翻译，原图仍留在商品里**。
    真正会删图的只有 `_drop_main_images`，而它只改 `imgUrls`（主图）。

    现场证据（生产库 id=466 Csupershop，详情图 8 张）：

        🔴remove  疑似厂家宣传：ODM
        🔴remove  疑似厂家宣传：ODM

    两张判了 remove 的厂家宣传图至今挂在商品上，跟着上架被判违规。
    详情图里的中文图、1688 水印图同样如此。

    ## 删除口径

    直接复用 `image_store._drop_dead_detail_image` 的三段正则 —— 它已经处理了
    妙手 notes 的三种 img 写法（完整 / 自闭合 / **最后一张被截断没有闭合**），
    最后那种是历史 bug 高发点（20 张详情图只存回 8 张）。自己重写一遍正则
    很容易又漏掉残缺标签，所以直接借用。
    """
    from services import image_store

    notes = payload.get("notes")
    if not isinstance(notes, str) or not notes:
        return 0
    targets = [str(u) for u in urls if isinstance(u, str) and u]
    if not targets:
        return 0
    dropped = 0
    for url in dict.fromkeys(targets):
        notes, count = image_store._drop_dead_detail_image(notes, url)
        dropped += count
    if dropped:
        payload["notes"] = notes
    return dropped


def _drop_main_images(payload: dict[str, Any], indexes: Iterable[Any]) -> int:
    """按 index 从主图里剔掉工厂图，返回实际删掉的数量。

    从后往前删：闸门给的是「原始下标」，从前删会让后面的下标整体前移，
    第二个要删的就指向了别的图。删完必须保证至少留一张 —— 老版在这里
    抛「清理后主图会全部被删掉」，闸门已拦，这里是最后一道兜底。
    """
    urls = payload.get("imgUrls")
    if not isinstance(urls, list) or not urls:
        return 0
    order = sorted({int(i) for i in indexes if isinstance(i, int) or str(i).isdigit()},
                   reverse=True)
    dropped = 0
    for index in order:
        if 0 <= index < len(urls) and len(urls) > 1:
            del urls[index]
            dropped += 1
    if dropped:
        payload["imgUrls"] = urls
    return dropped


def payload_review(product: Product, payload: Mapping[str, Any], *,
                   coverage: Mapping[str, Any] | None = None,
                   issues: Iterable[Any] | None = None,
                   gate: Mapping[str, Any] | None = None,
                   category_source: str = "",
                   category_message: str = "") -> dict[str, Any]:
    """给运营核对的摘要 + 指纹（老版 `payloadReview`）。

    只放「人能一眼判断对不对」的字段，不塞完整 payload —— 整份 payload 几十 KB，
    塞进列表响应会把首屏拖慢，而且运营也不会逐字段读 JSON。

    `payloadHash` 是确认保存时的唯一凭据：预览时算一次存起来，确认时重算比对。
    中间任何一步改了 payload（图片翻译晚到、上游被改、运营改了模板）都会让
    hash 变，确认就会失败并提示重新核对 —— 这是「核对过的就是存进去的」的保证。
    """
    from services import product_service

    main_urls = product_service.main_images(payload)
    review = {
        "detailId": str(getattr(product, "detail_id", "") or payload.get("itemId") or ""),
        "shopId": str(getattr(product, "shop_id", "") or ""),
        "title": str(payload.get("title") or ""),
        "titleLength": len(str(payload.get("title") or "")),
        "cid": str(payload.get("cid") or ""),
        "weight": payload.get("weight"),
        "packageDimensions": {key: payload.get(key)
                              for key in ("packageLength", "packageWidth", "packageHeight")},
        "mainImageCount": len(main_urls),
        "detailImageCount": len(product_service.detail_images(payload)),
        "skuImageCount": len(sku_image_sources(payload)),
        "colors": [str(item.get("attrValue") or "")
                   for prop in (payload.get("skuPropertyList") or [])
                   if isinstance(prop, dict)
                   for item in (prop.get("attrValueList") or [])
                   if isinstance(item, dict)],
        "sizeChart": str(payload.get("sizeChart") or ""),
        "translationCoverage": dict(coverage or {}),
        "categorySource": category_source,
        "payloadHash": title_save_service.revision_of(payload),
    }
    if category_message:
        review["categoryMessage"] = category_message
    if issues:
        review["issues"] = [str(item) for item in issues]
    if gate:
        review["gate"] = {"blocks": gate.get("blocks") or [],
                          "warnings": gate.get("warnings") or []}
    return review


# 翻译阶段只允许改这些「文案」字段。
# 价格 / 重量 / 尺寸 / 图片 / 规格 id 都是前面几步辛苦算出来的，译文接口
# 回一份整块 info 就把它们覆盖掉，等于白算（实测 translated_info 返回的是
# 上游的完整结构，不只是译文字段）。
_TRANSLATABLE_TEXT_FIELDS = (
    "title", "oriTitle", "description",
    "keyProductFeatures", "productAttributes",
)
# notes（详情区 HTML）**不接译文**：详情区按口径只留图片，清洗已在前一步做完
# （删文字、删厂家图、删尺码图、去重）。接译文等于把上游那份带文字、
# 带厂家图的原始 HTML 又贴回来，前面的清洗全白做。


def merge_translated_fields(payload: dict[str, Any],
                            translated: Mapping[str, Any],
                            language: str = "ms") -> dict[str, Any]:
    """把译文字段并回已处理好的 payload，其余字段一律保留。

    为什么不能直接赋值：payload 走到翻译这一步时已经带上了
    「加完增量的重量、按模板算好的售价、截断后的主图、清洗后的颜色 id」，
    译文的返回体是上游原始结构，直接换掉会把前面几步全部作废。
    """
    merged = dict(payload)
    for field in _TRANSLATABLE_TEXT_FIELDS:
        value = translated.get(field)
        if value not in (None, "", [], {}):
            merged[field] = value
    # Spec values join translation; normalize maps them back to draft originals.
    translated_props = translated.get("skuPropertyList")
    if isinstance(translated_props, list):
        merged["skuPropertyList"] = _merge_spec_translation(
            payload.get("skuPropertyList") or [], translated_props)
    # Fallback: 当上游 API 未返回颜色翻译时，用本地中文→目标语言词表补足。
    # 覆盖率检查中 attrValue "missing" 表示上游没有返回该字段，
    # 此时颜色值仍为中文，需要在这里做备用翻译。
    _apply_color_translation_fallback(merged, language)
    return merged


def _has_cjk(text: str) -> bool:
    return any("一" <= c <= "鿿" for c in str(text or ""))


def _deepseek_translate_colors(texts: list[str], language: str) -> dict[str, str]:
    """用 DeepSeek API 批量翻译颜色词；返回 {原文: 译文}。

    只在本地词表翻不出时调用，一次批量处理所有缺漏项，不逐件请求。
    翻译失败时静默返回空字典，调用方保留原文。
    """
    import json as _json  # noqa: I001
    import urllib.request as _req
    from core.config import get_settings
    key = get_settings().deepseek_api_key
    if not key or not texts:
        return {}
    lang_names = {
        "ms": "Malay (Bahasa Malaysia)",
        "en": "English",
        "th": "Thai",
        "vi": "Vietnamese",
        "tl": "Filipino (Tagalog)",
        "id": "Indonesian",
        "zh": "Simplified Chinese",
    }
    lang_name = lang_names.get(str(language or "ms").lower(), "Malay (Bahasa Malaysia)")
    # 一次最多 50 个词，避免超出 token 限制
    batch = texts[:50]
    items_json = _json.dumps(batch, ensure_ascii=False)
    prompt = (
        f"Translate the following Chinese product color names to {lang_name}. "
        "Return ONLY a JSON array of translated strings in the same order, no explanation.\n"
        f"Input: {items_json}"
    )
    body = _json.dumps({
        "model": "deepseek-chat",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "max_tokens": 512,
    }).encode("utf-8")
    request = _req.Request(
        "https://api.deepseek.com/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    try:
        with _req.urlopen(request, timeout=15) as resp:
            data = _json.loads(resp.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"].strip()
        # 提取 JSON 数组（有时 DeepSeek 在前后加 markdown ```json```）
        start = content.find("[")
        end = content.rfind("]") + 1
        if start < 0 or end <= start:
            return {}
        translated_list: list[str] = _json.loads(content[start:end])
        if len(translated_list) != len(batch):
            return {}
        return {orig: tr for orig, tr in zip(batch, translated_list)  # noqa: B905
                if tr and str(tr).strip()}
    except Exception:  # noqa: BLE001
        return {}


def _apply_color_translation_fallback(payload: dict[str, Any], language: str) -> None:
    """原地：把颜色维度里仍为中文的 attrValue 用本地词表翻译。

    只处理颜色维度（attrId=100000 / attrName in _COLOR_DIM_NAMES），
    不碰其他维度（尺码等），不改 attrValueId。
    本地词表翻不出时，批量交给 DeepSeek 处理。
    """
    from services.color_map import translate_chinese_color
    # 第一遍：本地词表
    still_chinese: list[tuple[dict, str]] = []  # (val_dict, original_text)
    for prop in (payload.get("skuPropertyList") or []):
        if not isinstance(prop, dict):
            continue
        dim_id = str(prop.get("attrId") or prop.get("propId") or "")
        dim_name = str(prop.get("attrName") or prop.get("propName") or "").strip().casefold()
        if dim_id not in _COLOR_DIM_IDS and dim_name not in _COLOR_DIM_NAMES:
            continue
        for val in (prop.get("attrValueList") or []):
            if not isinstance(val, dict):
                continue
            current = str(val.get("attrValue") or "")
            if not _has_cjk(current):
                continue  # 已翻译或非中文
            translated = translate_chinese_color(current, language)
            if translated:
                val["attrValue"] = translated
            else:
                still_chinese.append((val, current))
    # 第二遍：本地词表翻不出的交给 DeepSeek 批量处理
    if still_chinese:
        originals = list(dict.fromkeys(text for _, text in still_chinese))  # 去重保序
        ds_map = _deepseek_translate_colors(originals, language)
        for val, original in still_chinese:
            tr = ds_map.get(original)
            if tr:
                val["attrValue"] = tr


# 维度语义归类：颜色/尺码，兼容中英马三语 + 上游 attrId。
_COLOR_DIM_NAMES = ("颜色", "色彩", "color", "colour", "warna")
# 「规格」在供应商草稿里几乎总是尺码维度（M/L/XL、34-36 这种），
# 但也可能是任意属性。不把它归到尺码，妙手补完 attrId 后两个维度都叫
# Warna，颜色清洗会直接报「商品有 2 个颜色属性，无法确定用哪一个」
# （2026-11-12 实测：3527583908 颜色 5 个 + 规格 4 个 → 整件失败）。
_SIZE_DIM_NAMES = ("尺码", "尺寸", "规格", "size", "saiz", "ukuran", "spesifikasi")
_COLOR_DIM_IDS = {"100000"}

# 草稿保存遇到上游抖动时的重试（2026-12-01）。
#
# `下游服务响应超时`（妙手网关 HTTP 200 + result=fail）是瞬时抖动。
# MiaoshouClient 内部已退避重试约 46 秒，仍失败说明抖动更久；
# 而图片已经翻译并付过费，整件判失败等于让运营重跑一遍、重付一次。
#
# 这里是「写回处理结果」的唯一出口（文字流程 + 图片流程都走），
# 所以补在这里能一次覆盖两条链路。
# 3 次 × 线性退避（15s / 30s / 30s）≈ 最多多等 75 秒。
DRAFT_SAVE_GATEWAY_RETRIES = 3
DRAFT_SAVE_GATEWAY_BACKOFF = 15.0

# 规格值认不出时用的占位词（2026-12-01）。
#
# **不要用序号**：用 `str(index+1)` 会伪装成真实规格值 —— 实测商品
# 3574266259 的尺码列表变成 36/37/38/39/40/41/**7**，负责人当场问
# 「这种为什么有个7在上面」。那个 7 是序号，但看上去就是尺码 7
# （英码确实有 7），分不清是真数据还是系统编的。
#
# 「其他」是诚实的说法：这一档规格的源数据缺失，需要人工确认。
# 它会被翻译成 Lain / Other，长度仍是几个字符，不会撑爆 50 字符上限。
OTHER_SPEC_LABEL = "其他"
_SIZE_DIM_IDS = {"100007"}


def _spec_kind(name: str, attr_id: str) -> str:
    folded = name.strip().casefold().replace(" ", "")
    if attr_id in _COLOR_DIM_IDS or folded in _COLOR_DIM_NAMES:
        return "color"
    if attr_id in _SIZE_DIM_IDS or folded in _SIZE_DIM_NAMES:
        return "size"
    return ""


def _merge_spec_translation(current_props, translated_props):
    """Merge translated spec values; keep attrValueId / attrId intact."""
    if not isinstance(current_props, list) or not isinstance(translated_props, list):
        return current_props
    merged = deepcopy(current_props)
    for cur in merged:
        if not isinstance(cur, dict):
            continue
        # 上游有时用 propId/propName，有时用 attrId/attrName，两组都要认
        cur_dim = str(cur.get("attrId") or cur.get("propId") or "").strip()
        cur_name = str(cur.get("attrName") or cur.get("propName") or "").strip().casefold()
        # 维度语义判定：翻译接口返回的维度名可能已经变成 Warna/Saiz（英文），
        # 而当前是 颜色/尺码（中文），attrId 也被上游剥掉，两个常规条件全对不上。
        # 按语义归类兜底，否则译文规格永远合并不进来（2026-11-10 实测）。
        cur_kind = _spec_kind(cur_name, cur_dim)
        twin = None
        for tp in translated_props:
            if not isinstance(tp, dict):
                continue
            # 上游翻译接口返回体里维度可能用 propId/propName（而非 attrId/attrName）：
            # 两组字段全空时 _spec_kind("","") 返回 ""，语义兜底也对不上，
            # twin 永远 None → 颜色值一条都翻不了（2026-11-13 实测）。
            t_dim = str(tp.get("attrId") or tp.get("propId") or "").strip()
            t_name = str(tp.get("attrName") or tp.get("propName") or "").strip().casefold()
            if cur_dim and t_dim == cur_dim:
                twin = tp
                break
            if not cur_dim and t_name == cur_name:
                twin = tp
                break
            if cur_kind and _spec_kind(t_name, t_dim) == cur_kind:
                twin = tp
                break
        if twin is None:
            continue
        cur_values = [v for v in (cur.get("attrValueList") or []) if isinstance(v, dict)]
        twin_values = [v for v in (twin.get("attrValueList") or []) if isinstance(v, dict)]
        if not cur_values or not twin_values:
            continue
        if len(cur_values) == len(twin_values):
            # 正常情况：两边一一对应，按顺序覆盖
            for cv, tv in zip(cur_values, twin_values):  # noqa: B905
                label = str(tv.get("attrValue") or "").strip()
                if label:
                    cv["attrValue"] = label
        else:
            # 数量不等：翻译接口有时只返回部分值（实测返回 1 个、本地 5 个），
            # 直接跳过会导致「只有第一个 SKU 翻译了、其余仍是中文」
            # （2026-11-12 负责人指出）。
            # 优先按 attrValueId 精确匹配；上游译文接口通常不回 id（全空），
            # 此时退化成按位置顺序覆盖（上游与我们提交顺序一致）——宁可少翻
            # min(len) 条，也不能把颜色配错。
            by_id = {str(tv.get("attrValueId") or ""): tv for tv in twin_values
                     if str(tv.get("attrValueId") or "")}
            if by_id:
                for cv in cur_values:
                    vid = str(cv.get("attrValueId") or "")
                    tv = by_id.get(vid) if vid else None
                    if tv is None:
                        continue
                    label = str(tv.get("attrValue") or "").strip()
                    if label:
                        cv["attrValue"] = label
            else:
                # 上游没有回 id（译文接口常见）：按提交顺序逐位覆盖
                for cv, tv in zip(cur_values, twin_values):  # noqa: B905
                    label = str(tv.get("attrValue") or "").strip()
                    if label:
                        cv["attrValue"] = label
    return merged


def _needs_translation(payload: Mapping[str, Any], language: str) -> bool:
    """要不要翻：目标语言为空/中文时不翻，省一次上游调用。"""
    # 延迟导入：product_service 在模块顶层导入会与本文件形成循环
    # （product_service 也 import warehouse_service）。
    from services import product_service as _product_service

    target = str(language or _product_service.DEFAULT_LANGUAGE).strip().lower()
    if target in ("", "zh", "zh-cn", "cn", "chinese"):  # noqa: SIM103
        return False
    return True


def _fill_spec_attr_ids(db: Session, client: Any, payload: dict[str, Any], *,
                        shop_id: Any, site: str) -> dict[str, str]:
    """给颜色/尺码维度补类目真实 attrId 与属性名。

    妙手保存草稿的两种行为：
      · attrId 齐全 → 按提交的规格重建整张规格表（我们清洗过的值才能生效）
      · attrId 为空 → 按草稿里原有的规格值逐字匹配，清洗过的值一律报
        「SKU【xxx-41】不存在」
    所以清洗颜色之前必须先补 attrId，否则清得再对也存不进去。
    """
    import time as _time

    from services import carrier_service

    cid = str(payload.get("cid") or "").strip()
    if not cid:
        return {}
    attrs: dict[str, str] = {}
    # 限流必须重试：拿不到 attrId，颜色清洗就会在没有 attrId 的状态下改值改 id，
    # 妙手按草稿原有规格逐字匹配，必然报「SKU【米色-41】不存在」。
    # 实测这条接口批量处理时常回「请求太频繁」，退避重试即可。
    for attempt in range(3):
        try:
            attrs = carrier_service.category_sale_attrs(
                client, cid, site or "MY", shop_id, strict=True)
        except Exception as exc:  # noqa: BLE001 - 拿不到就保持原样，不清洗照旧
            logger.warning("读取类目规格 attrId 失败 cid=%s（第 %d/3 次）：%s",
                           cid, attempt + 1, exc)
            attrs = {}
        if attrs:
            break
        if attempt < 2:
            _time.sleep(1.5 * (attempt + 1))
    if not attrs:
        return {}
    notes: list[str] = []
    for prop in (payload.get("skuPropertyList") or []):
        if not isinstance(prop, dict):
            continue
        name = str(prop.get("attrName") or prop.get("propName") or "").casefold()
        values = [str(av.get("attrValue") or "") for av in (prop.get("attrValueList") or [])
                  if isinstance(av, dict)]
        # 按属性名判断维度；名字认不出时按取值形态判断（纯数字/区间是尺码）。
        # 「规格」必须算尺码：供应商常写「颜色 + 规格」两维，规格里是
        # M/L/XL 或 34-36。不认它的话两个维度都会落到下面的 elif 分支，
        # 双双被赋成颜色 attrId 100000，随后颜色清洗报
        # 「商品有 2 个颜色属性（Warna、Warna），无法确定用哪一个」
        # （2026-11-12 实测：3527583908 整件失败）。
        is_size = ("size" in name or "saiz" in name or "尺码" in name
                   or "尺寸" in name or "规格" in name or "spesifikasi" in name)
        is_color = ("color" in name or "colour" in name or "warna" in name
                    or "颜色" in name or "色彩" in name)
        if not is_size and not is_color:
            size_like = sum(1 for v in values if v and v.replace("-", "").isdigit())
            is_size = bool(values) and size_like * 2 >= len(values)
        if is_size and attrs.get("size"):
            if str(prop.get("attrId") or "") != str(attrs["size"]):
                prop["attrId"] = attrs["size"]
                notes.append("尺码 attrId→%s" % attrs["size"])  # noqa: UP031
            if attrs.get("sizeName") and prop.get("attrName") != attrs["sizeName"]:
                prop["attrName"] = attrs["sizeName"]
        elif not is_size and attrs.get("color"):
            if str(prop.get("attrId") or "") != str(attrs["color"]):
                prop["attrId"] = attrs["color"]
                notes.append("颜色 attrId→%s" % attrs["color"])  # noqa: UP031
            if attrs.get("colorName") and prop.get("attrName") != attrs["colorName"]:
                prop["attrName"] = attrs["colorName"]
    # 返回 attrId 字典而不是 notes：调用方要靠「有没有拿到 attrId」决定
    # 能不能清洗颜色（见 save_from_collect_box）。返回空列表会被当成
    # 「没拿到」，颜色清洗被跳过，规格值原样提交反而正确 —— 但那样
    # 就永远清不了颜色。
    return attrs


# 只给本地展示用的字段，绝不能发给妙手。
# colorMap / sizeMap / colorPropName / sizePropName 是 build_product 写进 payload
# 的展示快照（详情页用），妙手收到会拿去解析规格，报
# 「SKU【白黑色（A19）-36】不存在」——看起来像颜色对不上，实际是多余字段
# 干扰了它的规格解析（2026-11-09 实测：同一份数据去掉这四个字段就能存进去）。
_LOCAL_ONLY_PAYLOAD_FIELDS = (
    "colorMap", "sizeMap", "colorPropName", "sizePropName",
    "_sourceWeight", "weightAutoFixed", "weightBeforeCap",
    # 2026-11-28：各 SKU 加增量之前的原重，只给重跑比对用，不能发给妙手。
    "_sourceWeights",
    "translation", "violations", "removedWords", "needsRecollect",
    "needsRecollectReason",
    # 2026-11-26：图片固化时因死链被清空的 SKU 图槽位（「属性名|值名」）。
    # 只给 readback_check 放行用，不能发给妙手。
    "_droppedSkuImages",
)


def _strip_local_only_fields(payload: Mapping[str, Any]) -> dict[str, Any]:
    """返回剔除了「只服务本地展示」字段的副本；原对象不动。

    为什么返回副本而不是就地删：这些字段（translation / colorMap / sizeMap …）
    要留在数据库里给详情页与译文核对用，只是**不能发给妙手**。
    就地删会让入库后的商品永久丢掉它们。
    """
    return {key: value for key, value in payload.items()
            if key not in _LOCAL_ONLY_PAYLOAD_FIELDS}


def _restore_sku_key_order(payload: dict[str, Any],
                           original: Mapping[str, Any]) -> int:
    """把 skuMap 的键顺序恢复成妙手草稿里的顺序。

    妙手保存草稿时按**它自己那份草稿的键**逐字匹配：草稿写「分号尺码id分号
    颜色id分号」，我们提交「分号颜色id分号尺码id分号」就是两个不同的 SKU，
    平台报「SKU 不存在」。同一批采集数据里两种顺序都有，所以不能统一排序，
    只能跟着草稿走（2026-11-09 实测：产物与草稿的规格、id、值完全一致，
    唯一差别是键顺序，把顺序改回草稿顺序就保存成功）。

    段集合相同、只是顺序不同的键做映射；其余键保持原样。
    """
    before = payload.get("skuMap")
    if not isinstance(before, dict) or not before:
        return 0
    draft = original.get("skuMap") if isinstance(original, Mapping) else None
    if not isinstance(draft, dict) or not draft:
        return 0
    by_signature: dict[frozenset[str], str] = {}
    for key in draft:
        parts = frozenset(part for part in str(key).strip(";").split(";") if part)
        if parts:
            by_signature.setdefault(parts, str(key))
    restored: dict[str, Any] = {}
    changed = 0
    for key, value in before.items():
        parts = frozenset(part for part in str(key).strip(";").split(";") if part)
        draft_key = by_signature.get(parts)
        if draft_key and draft_key != key:
            restored[draft_key] = value
            changed += 1
        else:
            restored[key] = value
    if changed:
        payload["skuMap"] = restored
    return changed


def _strip_null_sku_fields(payload: dict[str, Any]) -> int:
    """删掉 skuMap 里值为 None 的字段。

    妙手对 null 的处理是「字段存在但不合法」，不是「未设置」：
    itemNum=null / identifierCode=null 会让规格解析失败，
    整单报「SKU【颜色-尺码】不存在」，排查起来会误以为是颜色值不对。
    值为空串的保留（平台认它是「没填」）。
    """
    removed = 0
    sku_map = payload.get("skuMap")
    if not isinstance(sku_map, dict):
        return 0
    for key, sku in list(sku_map.items()):
        if not isinstance(sku, dict):
            continue
        cleaned = {field: value for field, value in sku.items() if value is not None}
        removed += len(sku) - len(cleaned)
        sku_map[key] = cleaned
    return removed


def _extract_size_label(raw: Any) -> str | None:
    """从一段供应商原文里提取「尺码本体」，提不出返回 None。

    只认真正有意义的码数形态，按优先级：

        字母码 + 区间   M（34-36）→ "M(34-36)"
        字母码          XL / 2XL / FREE → "XL" / "2XL" / "FREE"
        数字区间        36-37 → "36-37"
        数字 + 码/号    36码 → "36"
        开头数字        40 → "40"

    ## 为什么必须「提不出就返回 None」而不是「切一段凑合」

    老实现 `_clean_size_values` 的兜底是：

        cleaned = re.split(r"[\\s\\u4e00-\\u9fff]", raw, maxsplit=1)[0].strip()

    对纯中文散文（「（添加其他语言，选大一码）」）第一个字符就是中文，
    切出来是空串，于是 `if cleaned` 不成立 → **原样放行**。放行之后
    翻译成马来语变成
    「Tambahkan bahasa lain, ambil satu saiz lebih besar」，
    44 个字符，加上前后缀超 50，妙手直接拒：

        规格[Saiz]、选项[Tambahkan bahasa lain, ambil satu saiz lebih
        besar] 长度超过50个字符
    （2026-12-01 实测：3574266259 就是这么挂的）

    宁可返回 None 让上层生成占位值，也不能把散文放过去。
    """
    import re as _re

    text = str(raw or "").strip()
    if not text:
        return None
    # 1. 字母码，可带括号区间：M（34-36） / 2XL(43-45) / XL
    m = _re.match(
        r"^\s*((?:X{0,3}[SML])|(?:[2-5]XL)|FREE|F)\b\s*"
        r"(?:[（(]\s*(\d{1,3}\s*[-–~]?\s*\d{0,3})\s*[）)])?",
        text, _re.IGNORECASE)
    if m:
        code = m.group(1).upper()
        span = _re.sub(r"\s+", "", m.group(2) or "")
        if span and any(ch.isdigit() for ch in span):
            return f"{code}({span})"
        return code
    # 2. 数字区间：36-37 / 34~36
    m = _re.search(r"(\d{1,3})\s*[-–~]\s*(\d{1,3})", text)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    # 3. 数字 + 码/号：36码 / 40号（供应商最常见的写法）
    m = _re.search(r"(\d{1,3})\s*[码號号]", text)
    if m:
        return m.group(1)
    # 4. 开头裸数字：40 / 36
    m = _re.match(r"^\s*(\d{1,3})(?!\d)", text)
    if m:
        return m.group(1)
    return None


def _first_color_word(text: str) -> str:
    """从一段文案里取第一个可识别的颜色词；取不到返回空串。

    马来语按**整词**匹配（`hitam` 不能命中 `kehitaman` 之类），
    中文按子串（中文没有空格分隔）。英文同理按整词。
    """
    import re as _re

    from services.color_service import COLOR_WORDS, MALAY_COLOR_WORDS

    # 英文颜色词也要认：部分草稿在翻译前就是英文（Black / White / Navy…）。
    english = (
        "black", "white", "grey", "gray", "red", "pink", "blue", "green",
        "yellow", "purple", "orange", "brown", "beige", "khaki", "navy",
        "silver", "gold", "rose", "wine", "cream", "apricot", "camel",
    )

    lowered = text.lower()
    best: tuple[int, str] = (-1, "")
    # 马来语/英文颜色：整词匹配。长词优先（"biru tua" 先于 "biru"）
    for word in sorted((*MALAY_COLOR_WORDS, *english), key=len, reverse=True):
        m = _re.search(rf"\b{_re.escape(word.lower())}\b", lowered)
        if m and (best[0] < 0 or m.start() < best[0]):
            best = (m.start(), word)
        if best[0] == 0:
            break
    if best[1]:
        return best[1].strip().title()
    # 中文颜色：子串匹配
    for word in sorted(COLOR_WORDS, key=len, reverse=True):
        pos = text.find(word)
        if pos >= 0 and (best[0] < 0 or pos < best[0]):
            best = (pos, word)
    return best[1]


def _drop_unrecognized_spec_values(payload: dict[str, Any]) -> int:
    """把「认不出是什么」的规格值**整档删掉**，连同引用它的 SKU（2026-12-01）。

    负责人口径（2026-12-01）：
      「怎么能是这个，要不删除也行，出现是什么意思」

    背景：尺码里有一档原值是「建议拍大一码」这类认不出码数的文案。
    先是用序号占位 → 变成尺码 **7**，负责人问「这种为什么有个7在上面」
    （英码确实有 7，分不清真假）。改成「其他」占位 → 负责人问
    「出现是什么意思」——**规格里凭空多一个「其他」同样说不通**。

    结论：这种档位根本不该出现在商品规格里。直接删。

    ## 删一档规格 = 同时删掉引用它的 SKU

    `skuMap` 的 key 是 attrValueId 拼的（";id1;id2;"），所以删掉一个
    attrValueId 之后，所有 key 里含它的 SKU 都必须一起删 —— 否则 key
    指向一个不存在的规格值，妙手会报「SKU 不存在」。

    ## 全部认不出时怎么办

    如果某个维度所有档位都认不出，删空会让 payload 不合法。这时
    保留原值（截到 50 字符内）并打 warning —— 明显是源数据有问题，
    宁可让运营看到「建议拍大一码」这种原文，也不要凭空造一个规格。

    返回删掉的规格值个数。
    """
    props = [p for p in (payload.get("skuPropertyList") or [])
             if isinstance(p, dict)]
    if not props:
        return 0
    dropped_ids: set[str] = set()
    dropped_count = 0

    for prop in props:
        kind = _spec_kind(str(prop.get("attrName") or ""),
                          str(prop.get("attrId") or ""))
        if kind not in {"size", "color"}:
            continue
        values = [av for av in (prop.get("attrValueList") or [])
                  if isinstance(av, dict)]
        keep: list[dict[str, Any]] = []
        drop: list[dict[str, Any]] = []
        for av in values:
            raw = str(av.get("attrValue") or "").strip()
            if kind == "size":
                label = _extract_size_label(raw)
                if label is None:
                    drop.append(av)
                    continue
                av["attrValue"] = label
            else:
                color = _first_color_word(raw)
                if not color:
                    drop.append(av)
                    continue
                # 合规且确实是颜色 → 原样保留；超长 → 只取颜色词
                av["attrValue"] = raw if len(raw) <= 50 else color
            keep.append(av)

        # 全部认不出：不能删空（会让 payload 不合法），保留原文并截到上限
        if not keep and drop:
            logger.warning(
                "规格维度 %s 的 %d 档全部认不出，保留原文（截断到 50 字符）",
                prop.get("attrName"), len(drop))
            for av in drop:
                av["attrValue"] = str(av.get("attrValue") or "")[:50]
            keep = drop
            drop = []

        # 去重：同维度出现两个相同值，妙手报「选项名称重复」。
        #
        # 用「值(2)」这种后缀消歧，不用序号 —— 序号会伪装成真实规格
        # （见 OTHER_SPEC_LABEL 的历史）。后缀只加在重复项上。
        seen: dict[str, int] = {}
        for av in keep:
            label = str(av.get("attrValue") or "").strip()
            if label not in seen:
                seen[label] = 1
                continue
            seen[label] += 1
            av["attrValue"] = f"{label}({seen[label]})"

        if not drop:
            continue
        for av in drop:
            ident = str(av.get("attrValueId") or "").strip()
            if ident:
                dropped_ids.add(ident)
            dropped_count += 1
        prop["attrValueList"] = keep
        logger.info("规格维度 %s 删除 %d 档认不出的值 detailIds=%s",
                    prop.get("attrName"), len(drop),
                    [str(a.get("attrValue"))[:20] for a in drop])

    if dropped_ids:
        sku_map = payload.get("skuMap")
        if isinstance(sku_map, dict):
            for key in list(sku_map.keys()):
                parts = [part for part in str(key).split(";") if part]
                if any(part in dropped_ids for part in parts):
                    del sku_map[key]
                    logger.info("连带删除引用已删规格值的 SKU key=%s", key)
        for prop in (payload.get("categorySaleAttrList") or []):
            if not isinstance(prop, dict):
                continue
            values = [av for av in (prop.get("attrValueList") or [])
                      if isinstance(av, dict)]
            kept = [av for av in values
                    if str(av.get("attrValueId") or "").strip() not in dropped_ids]
            if len(kept) != len(values):
                prop["attrValueList"] = kept
    return dropped_count
def _normalize_size_values(payload: dict[str, Any]) -> int:
    """尺码维度收敛：能认出码数就用码数，认不出的**整档删掉**。

    历史（为什么最后是「删」，不是「占位」）：

      · 0.1.62 用序号占位 → 尺码列表出现 `36 37 38 39 40 41 7`，
        负责人：「这种为什么有个7在上面」——序号伪装成了真实尺码；
      · 0.1.66 改成「其他」占位 → 负责人：「怎么能是这个，要不删除也行，
        出现是什么意思」——规格里凭空多一个「其他」同样说不通。

    结论：认不出的档位根本不该出现在商品规格里，直接删（连同引用它的 SKU）。
    具体实现在 `_drop_unrecognized_spec_values`，这里保留入口名，
    让调用点与测试沿用。

    返回删掉的档位数。
    """
    return _drop_unrecognized_spec_values(payload)


def _has_chinese(text: Any) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in str(text or ""))


def _colors_need_chinese_cleaning(payload: Mapping[str, Any]) -> bool:
    """颜色值里还有没有中文 —— 只在**确实需要**清洗时才洗。

    ## 为什么不看标题、只看颜色值（2026-11-27）

    中文颜色清洗的规则（去型号前缀、收「米白/米黄」这类词、同色归一）
    全是为**中文颜色值**写的。拿它去洗马来语把草稿改坏了，实测：

        Beras hitam.  → 只剩 hitam，前面那截被当型号剥掉 → 拼成 "Redmi"
        Beras hitam.  → Hitam     丢掉「Beras」（黑米）
        Warna putih   → Putih     丢掉「Warna」
        Merah wain    → Merah     丢掉「wain」（酒红）
        Meter         → 认不出，被当厂家广告词**直接删掉**

    洗坏的草稿被写回妙手之后，读回核验拿「提交前草稿」当基准，
    名字/数量都对不上 → 恒报 `skuImages` 不一致，商品永远进不了仓。

    标题里有没有中文不能作为判据：标题是中文、颜色却已经是马来语的情况
    真实存在（分阶段处理）。**颜色清洗只看颜色值自己的语言**。

    判据是「任一颜色值含汉字」：纯马来语/英文/型号+数字的颜色名必然
    一个汉字都没有，不洗；中文颜色名必然有，照常洗。
    """
    if not isinstance(payload, Mapping):
        return False
    for prop in (payload.get("skuPropertyList") or []):
        if not isinstance(prop, Mapping):
            continue
        # **只认颜色维度**。尺码值里也常有中文（「36码建议拍大一码」），
        # 那不归颜色清洗管 —— 用 _normalize_size_values 单独处理。
        # 混进来会让「颜色是马来语、尺码带中文」的商品被误触发颜色清洗，
        # 又把颜色洗坏一次。
        if not _is_color_property(prop):
            continue
        for value in (prop.get("attrValueList") or []):
            if isinstance(value, Mapping) and _has_chinese(value.get("attrValue")):
                return True
    return False


def _payload_has_chinese(payload: Mapping[str, Any]) -> bool:
    """草稿标题 + 规格值里还有没有汉字。没有就不翻译。"""
    if not isinstance(payload, Mapping):
        return False
    if _has_chinese(payload.get("title")):
        return True
    for prop in (payload.get("skuPropertyList") or []):
        if not isinstance(prop, Mapping):
            continue
        if _has_chinese(prop.get("attrName")):
            return True
        for value in (prop.get("attrValueList") or []):
            if isinstance(value, Mapping) and _has_chinese(value.get("attrValue")):
                return True
    return False


def _clean_color_props(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """就地规范化颜色属性值，返回清洗后的 skuPropertyList。

    走 color_service.normalize_colors（照搬老版 shoe_workflow.normalize_colors），
    而不是逐个值调 clean_color：老版这一步除了收敛写法，还做四件清洗器不做的事：
      1. 颜色属性必须恰好 1 个，0 个或多个都报根因（颜色和尺码被压成同一属性时，
         逐个改值看着成功，实际 SKU 键根本对不上）；
      2. attrValueId 必须齐全且不重复 —— 重复 id 会让两个颜色共用一个 SKU 键；
      3. 同名颜色去重（「白色」「白色 」「白」是同一个色）；
      4. 删掉的颜色同步剪掉 skuMap 里对应的 SKU 键，否则上架时颜色选不到货。
    这些在老版都是抛错即停，不是尽力而为。清理后会删空所有在售 SKU 的，
    也在入仓前拦掉 —— 那种商品上架就是零库存。
    """
    props = payload.get("skuPropertyList") or []
    if not isinstance(props, list):
        return []
    from services import color_service

    try:
        # 传整个 payload：normalize_colors 要同时改 skuPropertyList 和 skuMap，
        # 只传属性列表就剪不掉 SKU 键。
        result = color_service.normalize_colors(payload)
    except color_service.ColorError as exc:
        raise errors.unprocessable(f"颜色处理未通过：{exc}") from None
    cleaned = result.get("properties")
    if isinstance(cleaned, list):
        payload["skuPropertyList"] = cleaned
        return cleaned
    payload["skuPropertyList"] = props
    return props


def _shop_name(db: Session, account: Account, shop_id: Any) -> str:
    from services.account_service import cached_shops

    for shop in cached_shops(account):
        if str(shop.get("shopId")) == str(shop_id):
            return str(shop.get("name") or "")
    from models.shop import Shop

    row = (db.query(Shop)
           .filter(Shop.account_id == account.id, Shop.shop_id == str(shop_id))
           .one_or_none())
    return row.name if row else ""


def _refresh_draft_oss_md5(client: Any, detail_id: str, shop_id: str) -> str:
    """重读草稿拿最新 ossMd5；拿不到返回空串（调用方沿用旧的）。

    草稿保存被上游抖动打断后，妙手那边的 ossMd5 可能已经变了
    （上一次请求其实落地了）。用旧 md5 重试必然报「版本变动」，
    所以重试前先刷一次。
    """
    import services.carrier_service as _cs  # noqa: PLC0415

    for reader, args in ((getattr(client, "shop_detail", None), (detail_id, shop_id)),
                         (getattr(client, "site_detail", None), (detail_id, "MY"))):
        if reader is None:
            continue
        try:
            snapshot = reader(*args)
        except Exception:  # noqa: BLE001 - 读不到就走下一个/放弃
            continue
        block = snapshot.get("data") or {}
        md5 = block.get("ossMd5") or (block.get("shopCollectItemInfo") or {}).get("ossMd5")
        if md5:
            return str(md5)
    logger.info("刷新 ossMd5 失败 detailId=%s，沿用旧值重试", detail_id)
    return ""


def _save_processed_draft(client: MiaoshouClient, *, detail_id: str, shop_id: str,
                         oss_md5: str, payload: Mapping[str, Any],
                         original: Mapping[str, Any],
                         coverage: Mapping[str, Any],
                         pricing_enabled: bool,
                         warehouse_purchase_pricing: bool = False,
                         _mark_account_id: int = 0,
                         _mark_language: str = "") -> None:
    """Write the processed product to Miaoshou and fail closed on readback mismatch.

    `_mark_account_id` / `_mark_language` 只用于写「文字处理完成」标记
    （见 draft_mark_service）。带下划线前缀是因为它们不参与上游请求，
    只是把调用方的身份与目标语言带进来，避免再穿一层参数。
    """
    from services import product_service, readback_check  # noqa: I001

    # 规格值必须与妙手草稿原文逐字一致。
    #
    # 我们把颜色清洗成「白绿色」，草稿里存的是「566【白绿色】」；妙手
    # save_shop 按草稿原文匹配规格值，提交清洗值直接报
    # 「SKU【白绿色-41】不存在」（2026-11-10 实测：3522040694 反复失败）。
    # carrier_service.normalize_spec_for_save 早就实现了「对回草稿原文 +
    # 原 attrValueId + 重建 skuMap」，但那条路径只给学员认领发布用，
    # 自动化上品走的是这里，所以一直没生效。这里补上同一套处理。
    from services import carrier_service

    upstream_payload: Mapping[str, Any] = payload
    try:
        upstream_payload, _spec_notes = carrier_service.normalize_spec_for_save(
            dict(payload), dict(original))
    except Exception as exc:  # noqa: BLE001 - 规范化失败退回原样，交给妙手判
        logger.warning("规格规范化失败 detailId=%s：%s", detail_id, exc)
        upstream_payload = payload
    # 2026-12-16：翻译把「秋季」写成 Musim Luluh（应为 Musim Luruh）→ 季节属性
    # valueId 留空 → 妙手报「产品属性【季节】不支持自定义输入」，整件判失败。
    # 认领/发布那条路（adapt_payload）本来就有这个映射，文字处理这条路一直没有 ——
    # 同一个 helper 在这里也跑一遍（就地改 upstream_payload）。
    if isinstance(upstream_payload, dict):
        carrier_service.normalize_season_attributes(upstream_payload)
    # 重量还原：妙手草稿永远保存「采集原重」，不加增量。
    #
    # 增量是我们本地的运费口径（运费按最终包裹重量计费），只体现在成品仓
    # 的记录里。如果把它写回妙手草稿，下次处理时草稿重量已是「原重+增量」，
    # 再加一次就变 1.6 -> 1.7 -> 1.8 无限上涨，最后被原重上限拦死
    # （2026-11-10 实测：3522040694 重量 1.6 -> 1.7 反复失败）。
    try:
        _src = str((payload.get("_sourceWeight") or "") or "").strip()
        if _src:
            try:
                _src_val = float(_src)
                if _src_val > 0:
                    upstream_payload = dict(upstream_payload)
                    upstream_payload["weight"] = _src_val
                    for _k, _sku in (upstream_payload.get("skuMap") or {}).items():
                        if isinstance(_sku, dict) and str(_sku.get("isDelete", "0")) != "1":
                            _sku["weight"] = _src_val
            except ValueError:
                pass
        # 成本下限自动抬价（2026-11-21）。
        #
        # 妙手会拒绝低于成本的定价：
        #   「产品设置的本地展示价 6.29MYR，无法覆盖产品基础成本
        #     (跨境物流运费+关税+增值税)：6.79MYR，继续上传会导致亏损」
        #
        # 载体流程（carrier_service.py:2008）早就有这套处理：从错误消息里
        # 解析出成本下限，把 SKU 价抬到「下限 + 0.01」再重试。但**处理流程
        # 一直没有接**，所以同一批商品里便宜的几件每次都被打回来，
        # 用户只看到一句看不懂的上游报错（2026-11-21 实测：8 件未处理商品中
        # 至少 1 件就是这个原因）。
        #
        # 这里复用同一个函数，最多重试 MAX_COST_FLOOR_RETRIES 轮。
        # 抬价失败（消息解析不出数字）就按原样抛错，不掩盖真问题。
        from services import carrier_service

        cost_floor_retries = 0
        price_adjustments: list[dict[str, Any]] = []
        # 网关抖动重试（2026-12-01）。
        #
        # 负责人：「这么多错误为什么，我已经修这个错误修了一个月了一直出现」。
        # 截图里 20 件有 3 件失败，其中两件的原文是
        #   图片翻译失败：妙手接口失败：下游服务响应超时
        # 翻译本身是成功的，挂在最后这一步草稿保存上。
        #
        # `下游服务响应超时` 是妙手网关的瞬时抖动（HTTP 200 + result=fail）。
        # MiaoshouClient 内部已经退避重试过约 46 秒，撑不住的说明抖动更久；
        # 而图片已经翻译并付过费了，整件判失败等于让运营重跑一遍、重付一次。
        #
        # 这里是**所有「写回处理结果」的唯一出口**（文字流程和图片流程都走它），
        # 所以在这里补一次耐心重试，两条链路一起受益。
        #
        # 安全性：`save_shop` 是带 ossMd5 的乐观锁替换。
        #   · 上一次其实写成功了 → ossMd5 变了 → 重试报版本冲突
        #     → 重读新 md5 再提交同一份 payload，结果等价（幂等）；
        #   · 上一次没落地 → 直接重试成功。
        # 两种都安全，不会写出两份草稿。
        gateway_retries = 0
        while True:
            try:
                client.save_shop(detail_id, shop_id, oss_md5, upstream_payload)
                break
            except MiaoshouError as exc:
                adjustment = None
                if cost_floor_retries < carrier_service.MAX_COST_FLOOR_RETRIES:
                    adjustment = carrier_service._raise_price_to_reported_floor(
                        upstream_payload, exc)
                if adjustment is not None:
                    cost_floor_retries += 1
                    price_adjustments.append(adjustment)
                    logger.info("成本下限抬价 detailId=%s %s -> %s（第%d轮）",
                                detail_id, adjustment.get("oldPrice"),
                                adjustment.get("newPrice"), cost_floor_retries)
                    continue
                # 上游抖动（网关/超时/连接断）：换一个新鲜 ossMd5 再试。
                text = str(exc)
                version_conflict = ("变动" in text or "重新打开" in text
                                    or "ossmd5" in text.lower())
                retryable = (carrier_service._is_retryable_copy_error(exc)
                             or version_conflict)
                if retryable and gateway_retries < DRAFT_SAVE_GATEWAY_RETRIES:
                    gateway_retries += 1
                    pause = min(DRAFT_SAVE_GATEWAY_BACKOFF * gateway_retries, 30.0)
                    logger.info(
                        "草稿保存遇到上游抖动，%0.1f 秒后重试 detailId=%s（第%d/%d 轮）：%s",
                        pause, detail_id, gateway_retries,
                        DRAFT_SAVE_GATEWAY_RETRIES, text[:120])
                    time.sleep(pause)
                    fresh_md5 = _refresh_draft_oss_md5(client, detail_id, shop_id)
                    if fresh_md5:
                        oss_md5 = fresh_md5
                    continue
                raise

        # === 文字处理完成，立刻打标记（2026-11-27）===
        #
        # 妙手已经确认收下这份 payload，草稿此刻就是处理过的样子。
        # 标记必须在这里落，**不能等读回核验通过**：读回判不一致时草稿
        # 其实已经被改了，若此时不留标记，下次处理会拿中文规则再洗一遍
        # 已经是马来语的草稿（`Meter` 认不出被删 → 颜色少一个 →
        # 读回又报 skuImages 不一致），永远出不来。
        #
        # 独立事务提交，不随本函数的任何异常一起回滚。
        from services import draft_mark_service

        draft_mark_service.mark_text_done(
            account_id=int(_mark_account_id), detail_id=str(detail_id),
            shop_id=str(shop_id), language=str(_mark_language or ""))

        saved = client.shop_detail(detail_id, shop_id)
        if price_adjustments:
            payload["_costFloorAdjustments"] = price_adjustments
            if isinstance(upstream_payload, dict):
                upstream_payload["_costFloorAdjustments"] = price_adjustments
    except MiaoshouError as exc:
        from services.account_service import map_upstream_error

        raise map_upstream_error(exc) from None
    actual = product_service.detail_block(saved)["info"]
    if not actual:
        raise errors.AppError(
            errors.UPSTREAM_UNKNOWN_RESULT,
            "妙手已接收保存请求，但无法读回商品详情；已阻止后续发布，请刷新核对",
            status=502,
        )

    # 读回是「保存后立刻拉」，妙手那边偶尔还没落定 —— 拿到的是**保存前**的快照，
    # 于是价格 / 重量被判成「不一致」，整件被拦下不让发布。
    #
    # 2026-11-21 实测：同一批 19 件里 2 件报 `mismatches: ['prices']`，
    # 原样重试一次就都过了 —— 提交的 payload 本身完全正确
    # （price=10.46 priceIncludeVat=12.41 originPrice=17，没有任何改写）。
    #
    # 校验基准必须是**实际提交给妙手的那份**（upstream_payload），
    # 不是规范化之前的 payload：规格值对回草稿原文后，payload 里的
    # 清洗值（白绿色）与读回值（566【白绿色】）必然"不一致"，
    # 拿它当基准等于每件带型号前缀的商品都过不了核验
    # （2026-11-10 实测：3522040694 提交 upstream 后仍报 weight/prices 不一致）。
    mismatches = readback_check.readback_issues(
        upstream_payload, actual, original, coverage, pricing_enabled=pricing_enabled,
        warehouse_purchase_pricing=warehouse_purchase_pricing,
    )

    # 退避重试读回。只在不一致时进入，正常路径零开销。
    # 取「重试后不一致项更少」的那次结果，避免一次抖动掩盖真问题。
    for attempt in range(2):
        if not mismatches:
            break
        time.sleep(1.5 + attempt * 1.0)
        try:
            retried = client.shop_detail(detail_id, shop_id)
        except MiaoshouError:
            break
        retried_info = product_service.detail_block(retried)["info"]
        if not retried_info:
            break
        retried_mismatches = readback_check.readback_issues(
            upstream_payload, retried_info, original, coverage,
            pricing_enabled=pricing_enabled,
            warehouse_purchase_pricing=warehouse_purchase_pricing,
        )
        if len(retried_mismatches) < len(mismatches):
            logger.info("读回重试生效 detailId=%s 第%d次 %s -> %s",
                        detail_id, attempt + 1, mismatches, retried_mismatches)
            actual = retried_info
            mismatches = retried_mismatches

    if mismatches:
        # 明细必须带出去：只报一句「不一致」没法定位（2026-11-11 实测：
        # 同一句话连报多天，没人知道是 weight 还是 prices 还是规格）。
        try:
            rows = readback_check.details(upstream_payload, actual, original,
                                          coverage, pricing_enabled=pricing_enabled,
                                          warehouse_purchase_pricing=warehouse_purchase_pricing)
        except Exception:
            rows = []
        logger.error("读回不一致 detailId=%s：%s", detail_id, mismatches)
        raise errors.AppError(
            errors.UPSTREAM_UNKNOWN_RESULT,
            "妙手草稿读回与处理结果不一致，已阻止后续发布",
            status=502,
            details={"mismatches": mismatches, "rows": rows},
        )


def count(db: Session) -> int:
    return active_query(db).count()


def over_limit(db: Session) -> int:
    """超过上限多少件；没超返回 0。给界面提示用，**不改数据**。"""
    return max(0, count(db) - WAREHOUSE_MAX_ITEMS)


def trim_overflow(db: Session, *, confirm: bool = False) -> int:
    """仓库上限保护：超出 WAREHOUSE_MAX_ITEMS 时归档最旧的商品。

    ⚠️ **不要在任何自动路径（保存 / 入仓 / 批次 / 定时任务）里调用它。**

    曾经它写了却没接线，看起来是漏了一个调用；实际接线前必须想清楚它在做什么：
    `status="archived"` + `deleted_at` 就是**软删除**，`active_query` 之后再也查不到。
    一旦挂到入仓路径上，第 2001 件商品入仓时，用户最旧的那件会**静默消失**——
    界面上没有任何提示，只有「这件去哪了」的困惑，而过几天他也不会记得
    2000 这个数字。这比「仓库没有上限」严重得多：没有上限只是慢，
    静默删用户的东西是数据事故。

    所以上限的落地方式是「让人知道，让人决定」：
      · `stats()` 返回 maxProducts / remaining / nearLimit，快满时界面提示；
      · 用户自己决定清理哪些（批量删除是现成功能，且删除是他按的）。
    这个函数只留 `confirm=True` 的显式入口，给「我确实要清到 2000 以内」用。
    """
    if not confirm:
        # 默认拒绝执行。写成显式的 False 而不是省略参数，是为了让调用方
        # 在 code review 里一眼看到「这里没确认」而不是「这里没传参」。
        raise errors.validation(
            "trim_overflow 会归档（软删除）最旧的商品，必须在确认后显式传 confirm=True",
            field="confirm")
    total = count(db)
    if total <= WAREHOUSE_MAX_ITEMS:
        return 0
    overflow = total - WAREHOUSE_MAX_ITEMS
    rows = (active_query(db).order_by(Product.saved_at.asc()).limit(overflow).all())
    stamp = now_ts()
    for row in rows:
        row.deleted_at = stamp
        row.status = "archived"
    db.flush()
    return len(rows)


def group_counts(db: Session, *, operator_id: int | None = None) -> dict[int, int]:
    visible = _scope_member_products(db, active_query(db), operator_id)
    rows = (visible.filter(Product.group_id.is_not(None))
            .with_entities(Product.group_id, func.count(Product.id))
            .group_by(Product.group_id).all())
    return {int(group_id): int(total) for group_id, total in rows if group_id is not None}


# --- 货源 offer id 汇总（老版 warehouse.all_source_item_ids）----------------
# 成品 payload 只留 oriTitle 之类的展示字段，原始 1688 链接早就没了；重建载体
# 时要拿 offer id 去 1688 重新抓货，否则就得整批重新采集一遍。id 就藏在 payload
# 里几个历史遗留字段上，这里全部抠出来。
SOURCE_ITEM_ID_FIELDS = ("sourceItemId", "oriItemId")


def all_source_item_ids(db: Session, account_id: Any = None) -> list[str]:
    """所有已存商品的 payload 里出现过的 1688 offer id，去重保序。

    只认纯数字（老版 `.isdigit()` 同一口径）：上游偶尔把商品链接或标题写进
    这些字段，非数字拿去做请求参数只会白白打一趟 1688。

    `account_id` 传了就只看那个账号的商品——载体重建是按账号来的。
    """
    query = active_query(db)
    if account_id not in (None, ""):
        text = str(account_id)
        if text.isdigit():
            query = query.filter(Product.account_id == int(text))
        else:
            # 账号标识写错时宁可空手而归，也不要返回全部账号的 id 混在一起
            return []
    # 按入仓顺序扫：去重保序的结果才稳定，重建时的抓取顺序也就稳定
    rows = (query.order_by(Product.saved_at.asc(), Product.id.asc())
            .with_entities(Product.payload).all())
    ids: list[str] = []
    for (payload,) in rows:
        if not isinstance(payload, Mapping):
            continue
        sources = payload.get("sourceList")
        if isinstance(sources, list):
            for source in sources:
                if not isinstance(source, Mapping):
                    continue
                value = str(source.get("sourceItemId") or "").strip()
                if value.isdigit():
                    ids.append(value)
        for key in SOURCE_ITEM_ID_FIELDS:
            value = str(payload.get(key) or "").strip()
            if value.isdigit():
                ids.append(value)
    return list(dict.fromkeys(ids))

