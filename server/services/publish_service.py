"""发布：三重保险 + 载体模式 + 发布记录。

不可回归的规则（architecture.md 5.3 / docs/api.md 8）：
  1. settings['publish.enabled'] = true；
  2. 请求体 confirm 必须是字面量 true；
  3. items 非空，每项能解析到具体 detailId 或 warehouseId；
  4. 站点语言不匹配且未 allowMismatch → 422；
  5. 全部明细就在目标店铺 → mode=direct，此时模板不生效并必须返回 warning；
  6. 跨店铺 → mode=carrier（公共采集箱重建载体，改写 shopId 与库存映射）；
  7. 每次请求写 publish_logs（processing），回执后更新 success/fail。
"""
from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from core import errors
from core.constants import (
    DETAIL_IMAGE_HARD_LIMIT,
    MAIN_IMAGE_LIMIT,
    PUBLISH_MAX_ITEMS,
    SITE_LANGUAGES,
    SITE_NAMES,
    SUPPORTED_LANGUAGES,
)
from core.locks import hold_for_session
from core.utils import (
    clean_text,
    money,
    new_batch_id,
    now_ts,
    product_key,
    redact,
)
from models.account import Account
from models.automation_run import AutomationRun, AutomationRunItem
from models.product import Product
from models.publish_log import PublishLog
from services import (
    carrier_service,
    product_service,
    setting_service,
    warehouse_service,
)
from services import (
    price_template as price_template_module,
)
from services.account_service import (
    account_client,
    cached_shops,
    map_upstream_error,
    require_shop,
)
from services.miaoshou import MiaoshouClient, MiaoshouError

logger = logging.getLogger("aohuang.publish")

PUBLISH_STATUSES = ("processing", "success", "fail", "cancel")

_DETAIL_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
# 末尾那个被截断的 <img（没有收尾的 '>'）连同它后面粘着的 HTML 碎片。
# 妙手会把这段当成图片 URL 提交，平台回「获取图片【…jpg</p></p】失败」。
_TRUNCATED_IMG_TAIL = re.compile(r"<img\b[^>]*$", re.IGNORECASE)

# 仅用于提示等待时长；结果未确认的发布不会因超过此时长而自动解锁。
PUBLISH_PROCESSING_SECONDS = 600.0


def _is_claim_only_log(db: Session, row: PublishLog) -> bool:
    detail = row.detail if isinstance(row.detail, dict) else {}
    if "claimOnly" in detail:
        return detail["claimOnly"] is True
    # Older warehouse-claim jobs predate the explicit log marker.
    if row.batch_id:
        from models.batch import Batch

        batch = db.get(Batch, row.batch_id)
        return batch is not None and (batch.settings or {}).get("kind") == "warehouse_claim"
    return False


def _find_in_flight(db: Session, *, account: Account,
                    keys: list[str], operator_id: int | None,
                    ) -> dict[str, dict[str, Any]]:
    """查出哪些商品在本地台账里还有 processing 的发布记录。

    返回 `{warehouseKey: {detailId, shopId, requestedAt, lastRequestedAt}}`。

    锁只管得住同一进程；进程重启、或者有人另起一个实例时锁是空的，
    台账里的 processing 行是唯一还留着的证据。
    processing 只代表结果未确认。超时、断网或进程退出都不能证明平台没有
    受理，因此即使记录很旧，也必须先核对回执，不能自动重新提交。

    **为什么要逐件返回而不是直接抛（2026-11-19 修）**：
      原来这里一命中就 raise，于是一个人先发过 2 件、或上一次任务中断留下
      2 条 processing 记录，就会让新任务的**整批 50 件**全部失败 ——
      明明只有 2 件结果未知，另外 48 件完全没发过。
      现在交给调用方只把命中的那几件剔出去，其余照常发。
    """
    wanted = set(keys)
    if not wanted:
        return {}
    owner_filter = (PublishLog.operator_id.is_(None) if operator_id is None
                    else PublishLog.operator_id == operator_id)
    rows = (db.query(PublishLog)
            .filter(PublishLog.account_id == account.id,
                    owner_filter,
                    PublishLog.status == "processing")
            .all())
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = str(row.warehouse_key or "") or product_key(row.detail_id, row.shop_id)
        if key not in wanted and row.product_id is not None:
            # Legacy carrier logs stored the source-shop warehouse key. The
            # product identity plus the actual target shop still identifies it.
            product = db.get(Product, row.product_id)
            if product is not None:
                key = product_key(product.detail_id, row.shop_id)
        if key not in wanted:
            continue
        if _is_claim_only_log(db, row):
            continue
        found[key] = {"detailId": row.detail_id, "shopId": row.shop_id,
                      "requestedAt": row.requested_at,
                      "lastRequestedAt": row.last_requested_at}
    return found


def _in_flight_blocker(db: Session, *, account: Account,
                       keys: list[str], operator_id: int | None) -> None:
    """还有 processing 的商品就拒绝 —— 内部核对类调用用这个。

    **发布主路径不再用它**（改成 `_find_in_flight` + 逐件剔除），
    否则一件结果未知会拖垮整批。保留给只需要「能不能做」判断的场景。
    """
    found = _find_in_flight(db, account=account, keys=keys,
                            operator_id=operator_id)
    if not found:
        return
    key, row = next(iter(found.items()))
    raise errors.busy(
        "这件商品的发布结果尚未确认，请先刷新发布记录核对",
        warehouseKey=key, detailId=row["detailId"], shopId=row["shopId"],
        status="processing", requestedAt=row["requestedAt"],
        lastRequestedAt=row["lastRequestedAt"])


def _already_published_blocker(db: Session, *, account: Account,
                               entries: list[dict[str, Any]],
                               target_shop_id: str,
                               operator_id: int | None) -> None:
    """拒绝将同一成品重复发布到同一店铺；失败/取消和其他店铺仍可重试。"""
    product_ids = {
        entry["product"].id for entry in entries
        if isinstance(entry.get("product"), Product)
    }
    raw_keys = {
        product_key(entry["detailId"], target_shop_id)
        for entry in entries if not isinstance(entry.get("product"), Product)
    }
    owner_filter = (PublishLog.operator_id.is_(None) if operator_id is None
                    else PublishLog.operator_id == operator_id)
    query = (db.query(PublishLog)
             .filter(PublishLog.account_id == account.id,
                     owner_filter,
                     PublishLog.shop_id == str(target_shop_id),
                     PublishLog.status == "success"))
    clauses = []
    if product_ids:
        clauses.append(PublishLog.product_id.in_(product_ids))
    if raw_keys:
        clauses.append(PublishLog.warehouse_key.in_(raw_keys))
    if not clauses:
        return
    rows = [row for row in query.filter(or_(*clauses)).all()
            if not _is_claim_only_log(db, row)]
    if rows:
        row = rows[0]
        raise errors.AppError(
            "ALREADY_PUBLISHED",
            "该成品已成功发布到此店铺，已阻止重复发布",
            status=409,
            details={"detailId": row.detail_id, "shopId": row.shop_id,
                     "warehouseId": str(row.product_id) if row.product_id else None},
        )


def _require_started_automation_publish(db: Session, *, entries: list[dict[str, Any]],
                                        account: Account, target_shop_id: str,
                                        operator_id: int | None = None
                                        ) -> dict[int, AutomationRunItem]:
    """Automation results can only publish through a started, matching run item."""
    products = [entry["product"] for entry in entries
                if isinstance(entry.get("product"), Product)
                and entry["product"].automation_result]
    if not products:
        return {}
    if any(product.account_id != account.id for product in products):
        raise errors.AppError(
            "CONFLICT", "自动化商品必须使用创建该自动化任务的妙手账号发布", status=409)
    if any(product.draft_verified_revision != product.revision for product in products):
        raise errors.AppError(
            "CONFLICT", "自动化商品没有与当前版本匹配的妙手草稿读回核验", status=409)

    product_ids = {product.id for product in products}
    query = (db.query(AutomationRunItem, AutomationRun)
            .join(AutomationRun, AutomationRun.id == AutomationRunItem.run_id)
            .filter(
                AutomationRunItem.product_id.in_(product_ids),
                AutomationRunItem.process_status == "succeeded",
                AutomationRunItem.publish_status == "running",
                AutomationRun.account_id == account.id,
                AutomationRun.shop_id == str(target_shop_id),
            ))
    if operator_id is not None:
        query = query.filter(AutomationRun.owner_operator_id == operator_id)
    rows = query.all()
    eligible: dict[int, AutomationRun] = {}
    started_items: dict[int, AutomationRunItem] = {}
    for item, run in rows:
        if not isinstance(run.settings, dict) or run.settings.get("publishEnabled") is not True:
            continue
        if item.product_id in started_items:
            raise errors.AppError(
                "CONFLICT", "商品对应多个正在发布的自动化任务，请先核对任务记录", status=409)
        eligible[item.product_id] = run
        started_items[item.product_id] = item
    if product_ids - set(eligible):
        raise errors.AppError(
            "CONFLICT", "自动化商品必须由已启动的匹配自动化任务发布", status=409)
    # 负责人 2026-11-05：去掉「重量/包裹尺寸待核验」拦截。
    # 商品在入库时已按产品标准校验修复（重量、尺寸、图片、规格全查过），
    # 发布时不需要老师再核验一次，直接发。
    return started_items


# --- 记录 -----------------------------------------------------------------
def serialize_log(row: PublishLog, *, account_name: str = "",
                  operator_name: str = "") -> dict[str, Any]:
    product_id = str(row.product_id) if row.product_id else None
    return {
        "logId": str(row.id),
        "detailId": row.detail_id,
        "warehouseId": product_id,
        "warehouseKey": row.warehouse_key or "",
        "shopId": row.shop_id,
        "shopName": row.shop_name or "",
        "title": row.title or "",
        "status": row.status,
        "reason": row.reason or "",
        "mode": row.mode,
        "batchId": row.batch_id or "",
        "scheduleId": row.schedule_id,
        "accountId": str(row.account_id) if row.account_id else None,
        "account": account_name,
        # 提交这条记录的人。空串表示「没有操作员上下文」（定时任务 / 老数据），
        # 前端判空串即可，不用区分 null。定时任务发的也没有名字——
        # 那不是「忘了记」，是真的没有人点这一下。
        "operatorName": operator_name or "",
        "platformItemId": row.platform_item_id,
        "itemEditUrl": row.item_edit_url,
        "attempts": int(row.attempts or 1),
        # requestedAt 是首次提交、lastRequestedAt 是最近一次；两个都给出来，
        # 界面才能算「这单挂了多久」而不只是「上次点是什么时候」。
        "requestedAt": row.requested_at,
        "lastRequestedAt": row.last_requested_at or row.requested_at,
        "finishedAt": row.finished_at,
    }


def list_logs(db: Session, *, page: int = 1, page_size: int = 20,
              status: str | None = None, account_id: Any = None,
              shop_id: str | None = None, schedule_id: str | None = None,
              since: float | None = None,
              platform_total: int | None = None,
              degraded: bool = False,
              operator_id: int | None = None) -> dict[str, Any]:
    if status is not None and status != "" and status not in PUBLISH_STATUSES:
        raise errors.validation("发布状态筛选无效", field="status", value=status)
    if page < 1:
        raise errors.validation("页码必须不小于 1", field="page", value=page)
    if not 1 <= page_size <= 100:
        raise errors.validation("每页数量必须在 1 到 100 之间", field="pageSize", value=page_size)
    query = db.query(PublishLog)
    if status:
        query = query.filter(PublishLog.status == status)
    if account_id not in (None, ""):
        text = str(account_id)
        if text.isdigit():
            query = query.filter(PublishLog.account_id == int(text))
    if shop_id:
        query = query.filter(PublishLog.shop_id == str(shop_id))
    if schedule_id:
        query = query.filter(PublishLog.schedule_id == str(schedule_id))
    if since is not None:
        query = query.filter(PublishLog.requested_at >= float(since))
    if operator_id is not None:
        query = query.filter(PublishLog.operator_id == operator_id)
    total = query.count()
    rows = (query.order_by(PublishLog.requested_at.desc(), PublishLog.id.desc())
            .offset((page - 1) * page_size).limit(page_size).all())
    names = warehouse_service.account_names(db)
    operators = warehouse_service.operator_names(db)
    platform_total, total_source = _platform_total(db, account_id, upstream_total=platform_total)
    return {
        "items": [serialize_log(row, account_name=names.get(row.account_id or 0, ""),
                                operator_name=operators.get(row.operator_id or 0, ""))
                  for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
        "hasMore": page * page_size < total,
        "benchOnly": True,
        "platformTotal": platform_total,
        # 两个 total 语义完全不同：total 是本机台账的行数，platformTotal 是
        # 平台侧账号下的真实总量。界面要能说清「这个数从哪来」，否则回源
        # 失败退回本地 count 时用户会以为平台只有这几条。
        "totalSource": total_source,
        "degraded": degraded,
    }


def _platform_total(db: Session, account_id: Any,
                    *, upstream_total: Any = None) -> tuple[int, str]:
    """平台侧发布总数：优先上游回执的 total，取不到才退回本地行数。

    老版读的是上游 `data["total"]`（平台真实总量）。新版退回 `db.query(...).count()`
    只是本地台账，比平台少得多，界面上「平台侧 N 条」就成了假数。
    """
    value = upstream_total
    if isinstance(value, bool):  # bool 是 int 的子类，别把 true 当成 1
        value = None
    if value not in (None, ""):
        try:
            return max(int(value), 0), "platform"
        except (TypeError, ValueError):
            pass
    query = db.query(PublishLog)
    if account_id not in (None, ""):
        text = str(account_id)
        if text.isdigit():
            query = query.filter(PublishLog.account_id == int(text))
    return query.count(), "local"


def _upsert_log(db: Session, *, account: Account, product: Product | None,
                detail_id: str, shop_id: str, shop_name: str, title: str,
                mode: str, batch_id: str, status: str = "processing",
                schedule_id: str | None = None,
                warehouse_key: str | None = None,
                operator_id: int | None = None) -> PublishLog:
    stamp = now_ts()
    # 优先用调用方给的键：载体重建前的那次 detailId 才是这一单的稳定身份，
    # 重建后的新 id 每次都不一样，拿它当键就永远认不回同一行。
    stable_key = (str(warehouse_key or "").strip()
                  or (product.warehouse_key if product is not None else ""))
    row = _find_log(db, account_id=account.id, detail_id=str(detail_id),
                    shop_id=str(shop_id), warehouse_key=stable_key,
                    operator_id=operator_id)
    if row is None:
        row = PublishLog(account_id=account.id, detail_id=str(detail_id),
                         shop_id=str(shop_id), batch_id=batch_id,
                         attempts=1, requested_at=stamp, last_requested_at=stamp)
        db.add(row)
    else:
        row.attempts = int(row.attempts or 1) + 1
        row.batch_id = batch_id
        # requested_at 是「首次提交」，重发时绝不覆盖：覆盖掉就再也判断不出这单
        # 挂了多久（老版 publish_ledger 保留 requestedAt、另记 lastRequestedAt）。
        row.last_requested_at = stamp
        # 命中旧行时 detailId 以本次为准：载体重建后 detailId 会变，行还挂在
        # 旧 id 上就永远等不到平台回执。shopId 不改——下面的查找本来就按店铺
        # 收窄，改它只会把别的店铺那条历史顶掉。
        row.detail_id = str(detail_id)
    row.product_id = product.id if product is not None else None
    # 有载体的真实键 / 调用方给的稳定键就用它；都没有才退回详情键。
    # 反过来会让同一单在载体重建前后存成两个不同的 warehouse_key。
    row.warehouse_key = stable_key or product_key(detail_id, shop_id)
    row.shop_name = shop_name
    row.title = title[:512]
    row.mode = mode
    row.status = status
    row.reason = ""
    row.finished_at = None
    row.schedule_id = schedule_id
    # 用户触发的发布记录真实操作人；后台定时任务没有请求上下文，但会传入
    # 任务所有者用于学员隔离，不把后台执行伪装成一次手动操作。
    if operator_id is not None:
        row.operator_id = operator_id
    db.flush()
    return row


def _find_log(db: Session, *, account_id: int, detail_id: str, shop_id: str,
              warehouse_key: str, operator_id: int | None) -> PublishLog | None:
    """先按「明细 + 店铺」找，找不到再按「仓库键 + 店铺」找。

    载体模式会把商品重建成一个新 detailId，同一张仓库行因此先后用两个 id
    发布；只按 detailId 去重就会记成两条。warehouse_key 是重建后唯一不变的
    东西，所以它是第二判据。

    两级查找都必须带 shop_id：同一张仓库行可以发到不同店铺，那是两件不同的
    事、应该两行记录；只按仓库键命中会把 A 店铺那条改写成 B 店铺的，历史
    直接丢一次。命中多行时取最新一条，避免脏数据把发布流程打挂。
    """
    owner_filter = (PublishLog.operator_id.is_(None) if operator_id is None
                    else PublishLog.operator_id == operator_id)
    row = (db.query(PublishLog)
           .filter(PublishLog.account_id == account_id,
                   owner_filter,
                   PublishLog.detail_id == detail_id,
                   PublishLog.shop_id == shop_id)
           .order_by(PublishLog.id.desc()).first())
    if row is not None:
        return row
    key = str(warehouse_key or "").strip()
    if not key:
        return None
    return (db.query(PublishLog)
            .filter(PublishLog.account_id == account_id,
                    owner_filter,
                    PublishLog.warehouse_key == key,
                    PublishLog.shop_id == shop_id)
            .order_by(PublishLog.id.desc()).first())


def _submit_persisted_publish(db: Session, client: MiaoshouClient, *,
                              detail_ids: list[str], shop_id: str,
                              logs: list[PublishLog]) -> None:
    """Persist the exact submission before an irreversible upstream request.

    A caller rollback or process exit after submission must not erase the only
    evidence that the platform may already have accepted these products.
    """
    numeric_ids = [int(value) for value in detail_ids]
    numeric_shop_id = int(shop_id)
    if len(logs) != len(numeric_ids):
        raise errors.AppError(
            errors.UPSTREAM_UNKNOWN_RESULT,
            "发布商品与待提交记录不一致，已阻止发布", status=502)
    for row in logs:
        row.reason = "正在提交发布，等待平台回执；请勿重复发布"
    # The committed processing rows take over from the session locks when this
    # checkpoint releases them. Claim-only operations never enter this helper.
    db.commit()
    try:
        client.publish_items(numeric_ids, [numeric_shop_id])
    except MiaoshouError as exc:
        rejected = (
            exc.kind == "rate_limit"
            or (exc.status is not None and 400 <= exc.status < 500 and exc.status != 408)
            or (isinstance(exc.payload, dict)
                and bool(exc.code) and exc.code not in {"0", "200", "success"})
        )
        message = redact(str(exc))[:160]
        for row in logs:
            row.status = "fail" if rejected else "processing"
            row.reason = (message if rejected else
                          f"发布结果未知，请刷新发布记录核对，勿重复提交：{message}")
            row.finished_at = now_ts() if rejected else None
        db.commit()
        if rejected:
            raise map_upstream_error(exc) from None
        raise errors.AppError(
            errors.UPSTREAM_UNKNOWN_RESULT,
            "发布请求可能已被平台受理，请刷新发布记录核对；已阻止重复发布",
            status=502, details={"detailIds": detail_ids, "shopId": shop_id},
        ) from None


# --- 语言校验 -------------------------------------------------------------
def site_language(site: str) -> list[str]:
    return list(SITE_LANGUAGES.get(str(site or "").upper(), []))


def check_language(language: str | None, site: str, *,
                   allow_mismatch: bool) -> str | None:
    """校验商品语言与目标站点是否匹配。

    站点未知时不再静默放过，而是返回一条显式 warning（审查 P1-3）。

    判据优先级（P1 修复）：站点已知就以该站点的期望语言为准，全局白名单只在
    站点未知时兜底。以前是先过全局白名单、再比站点，于是两份表一旦不同步
    （SITE_LANGUAGES["ID"] = ["id"]，而 SUPPORTED_LANGUAGES 里没有 id），
    印尼站的合法语言会在走到站点比对之前就被 400 掉——站点自己的期望语言
    被一张更粗的表否掉了，这是自相矛盾的判据。反过来把站点放前面，站点表
    就是唯一事实来源，白名单只负责「站点未知时挡住乱填的语言」。
    """
    wanted = str(language or "").strip()
    # allow_mismatch 短路必须留在最前面：它是用户显式确认过的「我知道不匹配，
    # 仍然要发」，任何校验都不该越过这个决定。
    if not wanted or allow_mismatch:
        return None
    expected = site_language(site)
    if expected:
        # 站点已知：站点期望的语言天然合法，不再看全局白名单。
        if wanted not in expected:
            names = "、".join(expected)
            raise errors.AppError(
                errors.SITE_LANGUAGE_MISMATCH,
                f"商品文字是 {wanted}，但目标店铺站点 {site}"
                f"（{SITE_NAMES.get(site, site)}）应使用 {names}；"
                "确认无误请传 allowMismatch: true",
                status=422,
                details={"language": wanted, "site": site, "expected": expected},
            )
        return None
    # 站点未知：没有站点期望语言可依据，退回全局白名单挡住乱填的语言。
    if wanted not in SUPPORTED_LANGUAGES:
        raise errors.validation(
            f"语言只能是 {' / '.join(SUPPORTED_LANGUAGES)}",
            field="language", value=wanted)
    return ("目标店铺站点未知，已跳过站点语言比对；"
            "请先重新同步店铺信息或在设置里补全站点后再发布。")


# --- 发布解析 -------------------------------------------------------------
def _resolve_items(db: Session, raw: Iterable[Mapping[str, Any]]
                   ) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    missing: list[str] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise errors.validation(f"第 {index + 1} 项不是对象", field=f"items[{index}]")
        warehouse_id = item.get("warehouseId")
        detail_id = item.get("detailId")
        shop_id = item.get("shopId")
        if warehouse_id not in (None, ""):
            try:
                product = warehouse_service.resolve_product(db, warehouse_id)
            except errors.AppError as exc:
                if exc.code == errors.NOT_FOUND:
                    missing.append(str(warehouse_id))
                    continue
                raise
            resolved.append({
                "product": product,
                "detailId": product.detail_id,
                "shopId": product.shop_id,
                "warehouseId": str(product.id),
                "title": product.title or "",
                "payload": product.payload if isinstance(product.payload, dict) else {},
            })
            continue
        if detail_id in (None, "") or shop_id in (None, ""):
            raise errors.validation(
                f"第 {index + 1} 项必须给 warehouseId，或 detailId + shopId 配对",
                field=f"items[{index}]")
        text = str(detail_id).strip()
        if not text.isdigit():
            raise errors.validation(f"第 {index + 1} 项的 detailId 必须是数字",
                                    field=f"items[{index}].detailId", value=text)
        key = product_key(text, shop_id)
        product = (db.query(Product)
                   .filter(Product.warehouse_key == key, Product.deleted_at.is_(None))
                   .one_or_none())
        resolved.append({
            "product": product,
            "detailId": text,
            "shopId": str(shop_id),
            "warehouseId": str(product.id) if product else None,
            "title": product.title if product else "",
            "payload": (product.payload if product and isinstance(product.payload, dict) else {}),
        })
    if missing:
        raise errors.not_found(f"有 {len(missing)} 件商品不在仓库里：{'、'.join(missing[:5])}",
                               missing=missing)
    if not resolved:
        raise errors.validation("请至少选择一件要发布的商品", field="items")
    return resolved


def _load_carrier_payloads(db: Session, entries: list[dict[str, Any]],
                           account: Account, client: MiaoshouClient | None
                           ) -> list[dict[str, Any]]:
    """没有仓库 payload 时回上游读详情（采集箱里的草稿也能跨店铺发布）。"""
    payloads: list[dict[str, Any]] = []
    for entry in entries:
        payload = entry.get("payload") or {}
        if payload:
            payloads.append(payload)
            continue
        if client is None:
            raise errors.not_found(
                f"商品 {entry['detailId']} 不在仓库里且无法读取上游详情",
                detailId=entry["detailId"])
        try:
            response = client.shop_detail(entry["detailId"], entry["shopId"])
        except MiaoshouError as exc:
            raise map_upstream_error(exc) from None
        info = product_service.detail_block(response)["info"]
        if not info:
            raise errors.not_found(f"上游查无明细 {entry['detailId']}",
                                   detailId=entry["detailId"])
        payloads.append(info)
    return payloads


def _limit_claim_images(payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep warehouse claims within the same image limits used by processing."""
    from copy import deepcopy

    from services import pre_save_check

    limited: list[dict[str, Any]] = []
    for source in payloads:
        payload = deepcopy(source)
        main = payload.get("imgUrls")
        seen_images: set[str] = set()
        if isinstance(main, list):
            unique_main = []
            for image in main:
                url = str(image or "").strip()
                if not url or url in seen_images:
                    continue
                seen_images.add(url)
                unique_main.append(image)
            payload["imgUrls"] = unique_main[:MAIN_IMAGE_LIMIT]
            seen_images = {str(image or "").strip()
                           for image in payload["imgUrls"] if str(image or "").strip()}

        # 详情图与主图是两个独立位置（列表图 vs 描述页图），
        # 同一张图两边都出现是正常的（1688 采集的数据经常如此）。
        # 之前把主图 URL 集合带进详情图判重，结果 1688 数据的详情图
        # 全部被当成「重复」删掉，发布到妙手后描述页一张图都不剩。
        # 这里只用详情图自己的 seen 集合：去重逻辑只针对详情图内部重复。
        notes = payload.get("notes")
        if isinstance(notes, str) and notes:
            # 详情 HTML 必须良构：仓库里有历史商品带着截断尾巴（末张图缺结尾
            # 引号和 '>'），或者图片后面粘着 `</p>`。原样发给妙手，平台抓图时
            # 会拿到 `...jpg</p></p` 这种畸形 URL，判「获取图片【…】失败」整单
            # 失败（2026-11-07 实测）。这里只重建 <img> 标签本身，标签之外的
            # 描述文字原样保留 —— 丢掉文案会变成另一种事故。
            detail_seen: set[str] = set()
            kept = 0

            def rebuild_tag(match: re.Match[str]) -> str:
                nonlocal kept
                urls = pre_save_check.extract_detail_image_urls(match.group(0))
                if not urls:
                    # 标签残缺到抽不出 URL：整段丢掉，留着只会在平台侧报错
                    return ""
                url = urls[0].strip()
                if url in detail_seen or kept >= DETAIL_IMAGE_HARD_LIMIT:  # noqa: B023
                    return ""
                detail_seen.add(url)  # noqa: B023
                kept += 1
                return pre_save_check.detail_images_only([url])

            # 先砍掉尾部被截断的那个 <img（缺结尾引号或 '>'，正则匹配不到，
            # 留在正文里平台会把它当 URL 的一部分），再逐标签重建。
            payload["notes"] = _DETAIL_IMG_TAG.sub(
                rebuild_tag, _TRUNCATED_IMG_TAIL.sub("", notes))
        limited.append(payload)
    return limited


def _fill_claim_package_dimensions(
        payloads: list[dict[str, Any]], entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Use existing category package estimates only on claim-draft copies."""
    adjustments: list[dict[str, Any]] = []
    dimension_fields = (
        ("packageLength", "length"),
        ("packageWidth", "width"),
        ("packageHeight", "height"),
    )
    for payload, entry in zip(payloads, entries, strict=True):
        category = product_service.category_label(payload)
        spec = warehouse_service.category_package_spec(category)
        if not spec:
            continue
        changed: dict[str, float] = {}
        for field, spec_key in dimension_fields:
            try:
                value = float(payload.get(field))
            except (TypeError, ValueError):
                value = 0
            if not math.isfinite(value) or value <= 0:
                payload[field] = float(spec[spec_key])
                changed[field] = payload[field]
        if changed:
            adjustments.append({
                "warehouseId": entry.get("warehouseId"),
                "stage": "package_dimensions",
                "source": "category_default_estimate",
                "verified": False,
                "packageDimensions": {
                    field: payload.get(field) for field, _ in dimension_fields
                },
            })
    return adjustments


def _fill_claim_size_chart(
        payloads: list[dict[str, Any]], entries: list[dict[str, Any]],
        default_url: str) -> list[dict[str, Any]]:
    default_chart = warehouse_service.normalize_size_chart_url(default_url)
    adjustments: list[dict[str, Any]] = []
    for payload, entry in zip(payloads, entries, strict=True):
        try:
            chart = warehouse_service.normalize_size_chart_url(
                payload.get("sizeChart"))
        except errors.AppError:
            chart = ""
        source = "product_payload" if chart else "workflow_setting"
        chart = chart or default_chart
        if not chart:
            continue
        if (payload.get("sizeChart") == chart
                and payload.get("sizeChartType") == "image"):
            continue
        payload["sizeChart"] = chart
        payload["sizeChartType"] = "image"
        adjustments.append({
            "warehouseId": entry.get("warehouseId"),
            "stage": "size_chart",
            "source": source,
        })
    return adjustments


def _ensure_claim_description(payload: dict[str, Any]) -> bool:
    """描述页只放图片，不放文字（负责人 2026-11-05 明确）。

    之前的行为：notes 里没有文字时自动把标题塞进去 → 描述页出现
    一段马来语/英文标题，与图片混排。现在改为：只清理 HTML 结构，
    不注入任何文字。notes 里已经有图（img 标签）就原样保留。
    """
    notes = payload.get("notes")
    notes = notes if isinstance(notes, str) else ""
    if not notes:
        return False
    # 清理无效嵌套与空白段：<p><p></p><p>    </p>...</p> → 平铺的 <p><img/></p> 序列
    cleaned = notes
    # 去掉纯空白/空段
    cleaned = re.sub(r"<p>(?:\s|&nbsp;|<br\s*/?>)*</p>", "", cleaned)
    # 嵌套 <p> 里的 <img> 提出来：外层 <p> 里的换行与空白去掉
    cleaned = re.sub(
        r"<p>((?:\s|&nbsp;)*(<img[^>]*>(?:\s|&nbsp;)*)+)</p>",
        lambda m: "".join(re.findall(r"<img[^>]*>", m.group(1))),
        cleaned,
    )
    if cleaned != notes:
        payload["notes"] = cleaned
        return True
    return False


def _dedupe_exact_duplicate_claim_colors(payload: dict[str, Any]) -> dict[str, int] | None:
    color_props = [
        prop for prop in payload.get("skuPropertyList") or []
        if isinstance(prop, dict)
        and str(prop.get("attrName") or "").casefold() in {
            "warna", "color", "colour", "颜色"}
    ]
    if len(color_props) != 1:
        return None
    prop = color_props[0]
    values = prop.get("attrValueList") or []
    groups: dict[str, list[dict[str, Any]]] = {}
    for value in values:
        if not isinstance(value, dict):
            return None
        name = str(value.get("attrValue") or "").strip()
        if not name:
            return None
        groups.setdefault(name.casefold(), []).append(value)
    duplicate_groups = [group for group in groups.values() if len(group) > 1]
    if not duplicate_groups:
        return None
    sku_map = payload.get("skuMap")
    if not isinstance(sku_map, dict):
        return None

    removed_ids: set[str] = set()
    for group in duplicate_groups:
        ids = [str(value.get("attrValueId") or "") for value in group]
        if not all(ids) or len(set(ids)) != len(ids):
            return None
        normalized_values = []
        for value in group:
            normalized = {key: item for key, item in value.items()
                          if key not in {"attrValueId", "attrValue"}}
            normalized["attrValue"] = str(value.get("attrValue") or "").strip().casefold()
            normalized_values.append(normalized)
        if any(value != normalized_values[0] for value in normalized_values[1:]):
            return None
        variants_by_id: dict[str, dict[tuple[str, ...], dict[str, Any]]] = {}
        for value_id in ids:
            variants: dict[tuple[str, ...], dict[str, Any]] = {}
            for key, sku in sku_map.items():
                if not isinstance(sku, dict):
                    return None
                key_parts = [part for part in str(key).strip(";").split(";") if part]
                color_ids = [part for part in key_parts if part in ids]
                if not color_ids:
                    continue
                if len(color_ids) != 1:
                    return None
                if color_ids[0] != value_id:
                    continue
                dimensions = tuple(sorted(part for part in key_parts if part not in ids))
                if dimensions in variants:
                    return None
                variants[dimensions] = {name: item for name, item in sku.items()
                                        if name != "itemNum"}
            if not variants:
                return None
            variants_by_id[value_id] = variants
        baseline = variants_by_id[ids[0]]
        if any(variants != baseline for variants in variants_by_id.values()):
            return None
        removed_ids.update(ids[1:])

    removed_sku_keys = [
        key for key in sku_map
        if removed_ids.intersection(str(key).strip(";").split(";"))
    ]
    if not removed_sku_keys:
        return None
    prop["attrValueList"] = [
        value for value in values if str(value.get("attrValueId") or "") not in removed_ids
    ]
    payload["skuMap"] = {key: value for key, value in sku_map.items()
                          if key not in removed_sku_keys}
    return {"removedColorValues": len(removed_ids),
            "removedSkuVariants": len(removed_sku_keys)}


def _unique_claim_attribute_value(name: str, seen: set[str]) -> str:
    candidate = name[:50].rstrip()
    if candidate.casefold() not in seen:
        return candidate
    suffix = 2
    while True:
        marker = f" ({suffix})"
        candidate = f"{name[:50 - len(marker)].rstrip()}{marker}"
        if candidate.casefold() not in seen:
            return candidate
        suffix += 1


def _disambiguate_duplicate_claim_colors(payload: dict[str, Any]) -> int:
    """Keep distinct source SKUs while making colliding translated colors unique."""
    renamed = 0
    for prop in payload.get("skuPropertyList") or []:
        if (not isinstance(prop, dict)
                or str(prop.get("attrName") or "").casefold() not in {
                    "warna", "color", "colour", "颜色"}):
            continue
        seen: set[str] = set()
        for value in prop.get("attrValueList") or []:
            if not isinstance(value, dict):
                continue
            name = str(value.get("attrValue") or "").strip()
            if name:
                unique = _unique_claim_attribute_value(name, seen)
                if unique != name:
                    value["attrValue"] = unique
                    renamed += 1
            seen.add(str(value.get("attrValue") or "").strip().casefold())
    return renamed


def _trim_long_claim_size_values(payload: dict[str, Any]) -> int:
    """Drop translated fit advice from overlong size labels, preserving the size."""
    changed = 0
    for prop in payload.get("skuPropertyList") or []:
        if (not isinstance(prop, dict)
                or str(prop.get("attrName") or "").casefold() not in {
                    "saiz", "size", "规格"}):
            continue
        seen: set[str] = set()
        for value in prop.get("attrValueList") or []:
            if not isinstance(value, dict):
                continue
            name = str(value.get("attrValue") or "").strip()
            shortened = name
            if len(name) > 50:
                advice = re.search(
                    r"\s+\(?\s*(?:(?:kami\s+)?mengesyorkan|recommended|recommend|建议|推荐)\b",
                    name, re.IGNORECASE)
                if advice:
                    shortened = name[:advice.start()].rstrip()
            if shortened != name:
                unique = _unique_claim_attribute_value(shortened, seen)
                value["attrValue"] = unique
                changed += 1
            seen.add(str(value.get("attrValue") or "").strip().casefold())
    return changed


def prepare_claim_payloads(
        db: Session, payloads: list[dict[str, Any]], entries: list[dict[str, Any]],
        *, operator_id: int | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Normalize claim drafts without mutating the warehouse source snapshots."""
    from copy import deepcopy

    if len(payloads) != len(entries):
        raise ValueError("认领商品与仓库条目数量不一致")

    source_payloads = payloads
    payloads = [deepcopy(payload) for payload in source_payloads]
    adjustments: list[dict[str, Any]] = []
    for index, payload in enumerate(payloads):
        if _ensure_claim_description(payload):
            adjustments.append({
                "warehouseId": entries[index].get("warehouseId"),
                "stage": "description",
                "source": "title",
            })

    prepared = _limit_claim_images(payloads)
    adjustments.extend(_fill_claim_package_dimensions(prepared, entries))
    configured_size_chart = warehouse_service.normalize_size_chart_url(
        warehouse_service._workflow_setting(
            db, "sizeChartUrl", "", operator_id))
    adjustments.extend(_fill_claim_size_chart(
        prepared, entries, configured_size_chart))

    # 图片转自有图床 + 重量压品类上限（负责人 2026-11-05 定）。
    # 这两项链路1（1688 采集入库）已经有，链路2（仓库→采集箱）必须一致，
    # 否则新入库时漏转的图、超限的重量会带着一起认领过去。
    from services import image_store, product_standard, product_service  # noqa: I001

    for index, item in enumerate(prepared):
        # 1) 图片转自有图床：幂等，已在自己图床的不会重复下载。
        #
        # 这里是**发出去之前**的最后一道：自动化处理阶段按负责人口径不转存
        # （见 warehouse_service.save_from_collect_box 的 automation_result 分支），
        # 所以认领/发布时必须补上，否则平台拿到的是 1688 外链，过期就变商品图挂图。
        store_stats: dict[str, Any] = {}
        try:
            store_stats = image_store.persist_payload_images(item)
        except Exception as exc:  # noqa: BLE001 - 转图失败不阻断认领
            logger.warning("认领前图片转存失败 warehouseId=%s：%s",
                           entries[index].get("warehouseId"), exc)
            store_stats = {"error": str(exc)[:160]}
        if store_stats.get("stored"):
            adjustments.append({
                "warehouseId": entries[index].get("warehouseId"),
                "stage": "imageStore",
                "stored": store_stats.get("stored"),
                "failed": store_stats.get("failed"),
            })

        # 2) 重量压品类上限（轮滑/暴走 2.0kg，普通鞋 1.2kg）
        raw_weight = item.get("weight")
        try:
            weight_value = float(raw_weight)
        except (TypeError, ValueError):
            weight_value = None
        if weight_value is not None and weight_value > 0:
            cat_name = product_service.category_label(item)
            _dims, cap = product_standard.category_spec(cat_name)
            if weight_value > cap:
                item["weightBeforeCap"] = weight_value
                item["weight"] = cap
                adjustments.append({
                    "warehouseId": entries[index].get("warehouseId"),
                    "stage": "weight",
                    "categoryName": cat_name,
                    "weightBefore": weight_value,
                    "weightAfter": cap,
                })

    from services.pre_save_check import extract_detail_image_urls

    for index, item in enumerate(prepared):
        renamed_colors = _disambiguate_duplicate_claim_colors(item)
        trimmed_sizes = _trim_long_claim_size_values(item)
        if renamed_colors or trimmed_sizes:
            adjustments.append({
                "warehouseId": entries[index].get("warehouseId"),
                "stage": "sku",
                "renamedColorValues": renamed_colors,
                "trimmedSizeValues": trimmed_sizes,
            })
        original = entries[index].get("payload") or source_payloads[index]
        main_before = len(original.get("imgUrls") or [])
        main_after = len(item.get("imgUrls") or [])
        detail_before = len(extract_detail_image_urls(original.get("notes")))
        detail_after = len(extract_detail_image_urls(item.get("notes")))
        if main_before != main_after or detail_before != detail_after:
            adjustments.append({
                "warehouseId": entries[index].get("warehouseId"),
                "stage": "images",
                "mainImagesBefore": main_before,
                "mainImagesAfter": main_after,
                "detailImagesBefore": detail_before,
                "detailImagesAfter": detail_after,
            })
    return prepared, adjustments


def _repricing(payloads: list[dict[str, Any]], entries: list[dict[str, Any]],
               template: Mapping[str, Any] | None, rate: Any
               ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按模板给每件商品重算售价（用它自己的重量与采购价）。"""
    if template is None:
        return payloads, []
    # 币种按模板所属站点取，不能写死 MYR —— 同一批可能发 PH/TH/VN/SG，
    # 明细里显示「47.56 MYR」而实际是比索，用户会按错的钱数做判断。
    from services import exchange_rate as exchange_rate_module

    currency = exchange_rate_module.currency_for_site(template.get("site"))
    priced: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    for payload, entry in zip(payloads, entries, strict=True):
        try:
            new_payload, report = price_template_module.apply_template(
                payload, template, rate=rate)
        except price_template_module.PriceTemplateError as exc:
            raise errors.AppError(errors.TEMPLATE_INVALID,
                                  f"商品 {entry['detailId']} 无法按模板重新定价：{exc}",
                                  status=422, details={"field": "template"}) from None
        samples = report.get("samples") or []
        before = samples[0].get("before") if samples else None
        after = samples[0].get("after") if samples else None
        reports.append({
            "warehouseId": entry.get("warehouseId"),
            "detailId": entry["detailId"],
            "priceBefore": money(before),
            "priceAfter": money(after),
            "currency": currency,
            "weightKg": _weight_of(new_payload),
            "changed": report.get("changedCount"),
            "skuCount": report.get("skuCount"),
        })
        priced.append(new_payload)
    return priced, reports


def _weight_of(payload: Mapping[str, Any]) -> str | None:
    value = payload.get("weight")
    return str(value) if value not in (None, "") else None


def _template_name_for_site(db: Session, name: Any, site: str,
                            *, operator_id: int | None = None) -> Any:
    """模板站点与目标店铺站点不一致时，换成同站点的模板（找不到就原样返回）。

    为什么需要：多店铺账号常常同时发 MY 和 PH，而模板是按国家配的
    （马来模板用 MYR 费率、菲律宾模板用 PHP 费率）。拿马来模板去发菲律宾店，
    算出来的数字套的是 MYR 的税率结构，报价一定不对。
    """
    wanted_site = str(site or "").strip().upper()
    if not wanted_site:
        return name
    # 没选模板就保持没选：这里替用户"补一个"会绕过「学员必须选模板」的校验，
    # 等于替他做了一个涉及钱的决定。
    chosen = str(name or "").strip()
    if not chosen:
        return name
    # 模板库按操作员隔离：学员改的是自己那份，找同站点模板也要找他自己的。
    stored = setting_service.price_templates(db, operator_id=operator_id)
    if not isinstance(stored, dict) or not stored:
        return name
    chosen_raw = stored.get(chosen)
    chosen_site = ""
    if isinstance(chosen_raw, Mapping):
        chosen_site = str(chosen_raw.get("site") or "").strip().upper()
    if chosen_site == wanted_site:
        return name
    for candidate, raw in stored.items():
        if not isinstance(raw, Mapping):
            continue
        if str(raw.get("site") or "").strip().upper() == wanted_site:
            logger.info("模板「%s」站点 %s 与目标店铺站点 %s 不一致，改用「%s」",
                        chosen or "(未选)", chosen_site or "?", wanted_site, candidate)
            return candidate
    return name


def _find_template(db: Session, name: str | None,
                   *, operator_id: int | None = None) -> Mapping[str, Any] | None:
    wanted = str(name or "").strip()
    if not wanted:
        return None
    raw = setting_service.price_templates(db, operator_id=operator_id).get(wanted)
    if not raw:
        raise errors.AppError(errors.TEMPLATE_INVALID, f"定价模板「{wanted}」不存在",
                              status=422, details={"field": "template"})
    try:
        return price_template_module.normalize_template(raw)
    except price_template_module.PriceTemplateError as exc:
        raise errors.AppError(errors.TEMPLATE_INVALID, f"定价模板不可用：{exc}",
                              status=422, details={"field": "template"}) from None


def publish(db: Session, payload: Mapping[str, Any], *,
            operator_id: int | None = None,
            _log_operator_id: int | None = None,
            _claim_progress: Callable[[dict[str, Any]], None] | None = None,
            _category_trees: dict[str, Any] | None = None,
            _reuse_carriers: dict[str, int] | None = None,
            _should_pause: Callable[[], bool] | None = None) -> dict[str, Any]:
    """POST /publish。发布不可撤销，所有守卫都在这里。

    `_should_pause`（2026-12-15）：认领任务「暂停」用。为真时
    `collect_and_fill_carriers` 写完当前这件就收手，没写到的那部分留在
    pending（不记失败），返回值里 `paused=True` 让任务层把批次标成已暂停。

    `_reuse_carriers`（2026-12-11）：`{warehouseId: 载体ID}`。认领任务续跑时
    由 `claim_job_service.continue_job` 传入 —— 上一轮已经建出草稿、只是没
    覆盖成功的那部分商品，直接用原草稿重新覆盖，不再复制新的。

    学员可发布本人已认领的成品，或本人匹配自动化任务已核验的处理结果。
    定时任务（schedule_service.run_due）不传 operator_id，不属于学员发布。

    `_category_trees`（2026-12-01）：跨组共享的类目树缓存。
    `claim_job_service.run()` 把它提到分组循环外，一次认领只查一次类目树
    而不是每组一次。267 件分 3 组能省下 2 次查询（每次 3~5 个上游调用）。
    """
    if payload.get("confirm") is not True:
        raise errors.AppError(errors.CONFIRM_REQUIRED,
                              "发布需要确认：请求体必须包含 \"confirm\": true",
                              status=400)
    # 「认领到采集箱」不是发布：它只把商品放进目标店铺的采集箱，不上架。
    # 发布总开关只管「上架」，不该拦住认领——否则用户没开发布也要能正常认领。
    _claim_only_request = payload.get("claimOnly") is True
    if not _claim_only_request and not setting_service.publish_enabled(db):
        raise errors.AppError(errors.PUBLISH_DISABLED,
                              "发布总开关未打开：请先在设置里开启发布",
                              status=403)
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise errors.validation("items 必须是非空数组", field="items")
    if len(items) > PUBLISH_MAX_ITEMS:
        raise errors.validation(f"一次最多发布 {PUBLISH_MAX_ITEMS} 件商品",
                                field="items", value=len(items))
    target_shop_id = clean_text(payload.get("shopId"))
    if not target_shop_id:
        raise errors.validation("请选择发布到哪个店铺", field="shopId")

    account, client = account_client_for(db, payload.get("accountId"))
    target_shop = require_shop(db, account, target_shop_id)
    from services import operator_service

    operator = operator_service.get(db, operator_id) if operator_id is not None else None
    member_publish = (operator is not None
                      and operator_service.role_of(operator) == operator_service.ROLE_MEMBER
                      )
    # 妙手账号是团队共享资源（负责人 2026-11-02 明确：一个账号可以多人绑定），
    # 因此不再按 owner_operator_id 拦「其他学员的账号」。
    # 台账返回里要显示「谁发的」，先取一次名字（一次查询，不逐行查）
    log_operator_id = operator_id if operator_id is not None else _log_operator_id
    operator_name = ""
    if log_operator_id is not None:
        operator_name = warehouse_service.operator_names(db).get(int(log_operator_id), "")
    entries = _resolve_items(db, items)
    automation_items = _require_started_automation_publish(
        db, entries=entries, account=account, target_shop_id=target_shop_id,
        operator_id=operator_id)
    claim_only = payload.get("claimOnly") is True
    member_automation_publish = False
    if member_publish:
        # 负责人 2026-11-05 明确：发布就是要上架，不需要先认领。
        # 学员可以直接把成品发到店铺（后端会自动建载体），
        # 所以这里不再要求「必须先认领」或「必须是本人自动化结果」。
        # 保留的唯一约束：必须是仓库里的成品（warehouseId），
        # 否则拿不到 payload，也就没法建载体。
        automation_ids = {entry["product"].id for entry in entries
                          if isinstance(entry.get("product"), Product)
                          and entry["product"].automation_result
                          and entry["product"].operator_id == operator.id
                          and entry["product"].account_id == account.id}
        member_automation_publish = bool(automation_ids)
        # 负责人 2026-11-05：去掉「待核验规格」拦截。
        # 商品数据在入库时已经按标准校验修复过，发布不需要人工再核验一次。
        unverified_specs = []
        for entry in entries:
            product = entry.get("product")
            if not isinstance(product, Product):
                continue
            quality_status, reasons = warehouse_service._quality_review_summary(product)
            if quality_status != "verified":
                unverified_specs.append({"warehouseId": str(product.id),
                                         "reasons": reasons})
        # 不再因未核验而拦截；记录进日志便于追溯
        if unverified_specs:
            logger.info("学员发布包含未核验规格商品 %s（不拦截）",
                        [item["warehouseId"] for item in unverified_specs])
    batch_id = str(payload.get("batchId") or "").strip() or new_batch_id("pub")
    # 语言校验已停用（负责人 2026-11-17：允许跨站点发布，不再按站点语言拦截）。
    # 原来这里还留着一个没被使用的 language 变量和注释掉的调用，ruff F841 一直报。
    language_warning: str | None = None

    # 发布互斥的键：每件商品在**目标店铺**上的仓库键。
    # 用目标店铺而不是源店铺，是因为「同一件发到同一个店铺」才是真正重复的
    # 那件事；发到两个不同店铺是两条独立的生产线，不该互相挡。
    publish_keys = [product_key(entry["detailId"], target_shop_id)
                    for entry in entries]

    template_name = payload.get("template")
    member_claimed_publish = member_publish and not member_automation_publish
    if member_claimed_publish and not str(template_name or "").strip():
        template_name = setting_service.selected_template_name(
            db, str(account.id), operator_id=operator_id)
    # 模板站点必须和目标店铺站点一致，否则报价必错：
    # 一个「马来」模板（MYR 费率、VAT 10%）套到菲律宾店铺，
    # 会用 MYR 的费率结构算出一个 PHP 数字，既不是马来价也不是菲律宾价。
    #
    # 前端已经按站点自动选模板；这里再兜一道，是因为：
    #   · 老版本客户端只会传一个全局模板名；
    #   · 定时任务等非弹窗路径没有前端参与。
    # 只在「传进来的模板站点 ≠ 目标站点」且「库里存在同站点模板」时才替换，
    # 不做任何隐式猜测（找不到同站点模板就保持原样，让上游自己报错）。
    template_name = _template_name_for_site(
        db, template_name, str(target_shop.get("site") or ""), operator_id=operator_id)
    template = _find_template(db, template_name, operator_id=operator_id)
    if member_claimed_publish and template is None:
        raise errors.AppError(errors.TEMPLATE_INVALID,
                              "学员发布需要先选择可用的定价模板",
                              status=422, details={"field": "template"})
    rate = payload.get("exchangeRate")
    if rate not in (None, ""):
        try:
            rate_d = float(str(rate))
        except (TypeError, ValueError):
            raise errors.validation("汇率必须是数字", field="exchangeRate", value=rate) from None
        if not 0 < rate_d <= 1000:
            raise errors.validation("汇率必须大于 0 且不超过 1000",
                                    field="exchangeRate", value=rate)
        rate = rate_d
    titles = payload.get("titles") if isinstance(payload.get("titles"), dict) else {}

    # same_shop：商品来源店铺就是目标店铺 → 可以直接发布已有的采集箱草稿。
    # 但「来源店铺相同」不代表「那个草稿还在」：草稿被删、被发布过、
    # 或被妙手清理后，直接发 detailId 会报「没有需要发布的数据」。
    # 所以还要确认载体在采集箱里真实存在，否则退回 carrier 分支重建。
    same_shop = (not member_claimed_publish and
                 all(str(entry["shopId"]) == str(target_shop_id) for entry in entries))
    if same_shop:
        from services import collect_box_service

        try:
            alive = collect_box_service.verify_items_present(
                client,
                [str(entry["detailId"]) for entry in entries],
                str(target_shop_id))
        except Exception as exc:  # noqa: BLE001 - 查不到就当不存在，走重建
            logger.warning("校验采集箱载体失败，改走载体重建：%s", exc)
            alive = set()
        missing = {str(entry["detailId"]) for entry in entries} - set(alive)
        if missing:
            logger.info("采集箱草稿已失效 %s，改走载体重建", sorted(missing))
            same_shop = False
    mode = "direct" if same_shop else "carrier"
    warning: str | None = language_warning
    filled_sources: list[int] = []
    # 认领任务「暂停」：本轮写到一半就收手（2026-12-15）
    claim_paused = False

    published: list[str] = []
    claimed_ids: list[str] = []
    failures: list[dict[str, Any]] = []
    repriced: list[dict[str, Any]] = []
    claim_adjustments: list[dict[str, Any]] = []
    claim_price_adjustments: list[dict[str, Any]] = []
    logged: list[PublishLog] = []

    # 发布互斥。位置是刻意的：所有参数校验都做完了，还没碰上游。
    # 抢不到立刻 409（非阻塞），不用等一个几十秒的载体重建；
    # 抢到之后再用台账查一遍在途发布，挡住「进程重启 / 另起一个实例」的情况。
    #
    # 会话级锁：一直持到路由里 commit 之后。函数级的锁在这里同样会漏 ——
    # 台账行（processing）是在提交时才可见的，锁早放一秒，第二个人就查不到
    # 这行在途记录，然后对同一件商品再发一次。
    # 同一个妙手账号可能绑定多个软件用户。锁和台账阻止重复发布时按软件
    # 用户隔离，避免一个学员的操作锁住或覆盖另一个学员的记录。
    scoped_publish_keys = [f"{log_operator_id or 0}:{key}" for key in publish_keys]
    hold_for_session(
        db, scoped_publish_keys, blocking=False,
        busy_message="这件正在发布中，请等上一轮结束")
    try:
        # 在途台账只挡住「结果还没确认的那几件」，不拖垮整批。
        #
        # 2026-11-19 修：原来一条 processing 记录会让整批 50 件全失败。
        # 实测场景是「先发过 2 件验证、再发 50 件」，那 2 件的 processing
        # 把另外 48 件一起废掉 —— 而那 48 件根本没发过。
        in_flight = _find_in_flight(db, account=account, keys=publish_keys,
                                    operator_id=log_operator_id)
        if in_flight:
            # key 形如 `<detailId>:<shopId>`，按 entry 的 warehouseId 反查回来
            blocked_products: set[str] = set()
            for entry in entries:
                key = product_key(entry["detailId"], target_shop_id)
                if key in in_flight:
                    warehouse_id = str(entry.get("warehouseId") or "")
                    if warehouse_id:
                        blocked_products.add(warehouse_id)
                    failures.append({
                        "stage": "in_flight",
                        "certain": False,
                        "warehouseId": entry.get("warehouseId"),
                        "detailId": in_flight[key]["detailId"],
                        "reason": "这件商品的发布结果尚未确认，请先在发布记录里刷新回执核对",
                    })
            kept = [entry for entry in entries
                    if str(entry.get("warehouseId") or "") not in blocked_products]
            if blocked_products:
                logger.info("发布剔除在途未确认的商品 %s（其余 %s 件继续）",
                            sorted(blocked_products), len(kept))
                entries = kept
            if not entries:
                # 全部都在途：这才是真该拦的情况，但仍给出结构化原因
                first = next(iter(in_flight.values()))
                raise errors.busy(
                    "这一批商品的发布结果都尚未确认，请先刷新发布记录核对",
                    detailId=first["detailId"], shopId=first["shopId"],
                    status="processing", count=len(in_flight))
        if not claim_only:
            pass  # 不再阻止重复发布到同一店铺
        if claim_only:
            # A write with a lost response may still have reached Miaoshou.
            # Drop the target account's cached snapshot before any upstream call.
            from services import collect_box_service

            collect_box_service.invalidate_account(account)
            # 认领一律走「用本地 payload 新建载体并写入」。
            #
            # 为什么不试同店 claim_to_shop（负责人 2026-11-04 明确）：
            #   这个软件是多人共用一套服务器、各自认领到各自采集箱的场景，
            #   实际全都是「跨店」。同店路径要求上游采集箱里还留着那件商品，
            #   而仓库里的商品是历史采集的，上游早已清掉，一调就报
            #   「未找到采集箱产品信息」，既慢又必然失败。
            #   载体复制只依赖本地 payload + 链接池，稳定且对所有店铺一致。
            need_rebuild = True

            if need_rebuild or (not claimed_ids and entries):
                # 用本地 payload 在目标店铺新建载体并写入商品内容。
                source_payloads = _load_carrier_payloads(db, entries, account, client)
                payloads, adjustments = prepare_claim_payloads(
                    db, source_payloads, entries, operator_id=log_operator_id)
                claim_adjustments.extend(adjustments)
                # === 认领必须按目标站点币种重算价格（负责人 2026-11-25）===
                #
                #   「现在的价格是人民币，认领到对应的国家店铺就换算成
                #     对应的国家价格，再套定价模板修改」
                #
                # `prepare_claim_payloads` 只做清洗/图片/重量，**不动价格**，
                # 于是 skuMap.price 还是库里存的原值。这一步漏了，认领任务
                # （claim_job_service → publish → 这条 claimOnly 分支）就会把
                # 马币售价原样发给菲律宾店铺 —— 实测 18.71（马币口径）被当成
                # 18.71 PHP 提交，妙手按菲律宾运费表算出 225.50 PHP 的成本线，
                # 直接被拒：「本地展示价 18.71PHP，无法覆盖基础成本 225.50PHP」。
                #
                # `claim_site_batch` / `claim_carrier_batch` 早就有这一步，只有
                # 这条路径漏了，所以「别人认领 9 个一直失败」而单件认领正常。
                from services import collect_box_service

                claim_adjustments.extend(
                    collect_box_service._reset_claim_prices_to_purchase(
                        db, account, payloads, entries,
                        target_shop_id=str(target_shop_id)))
                carrier_service.harvest_from_payloads(db, payloads)
                try:
                    listing = client.common_box_list(page_no=1, page_size=20)
                    box_rows_ = (listing.get("data") or {}).get("detailList") or []
                    if box_rows_:
                        carrier_service.harvest_from_common_box(db, box_rows_)
                        db.flush()
                except Exception as exc:  # noqa: BLE001 - 补不到就让下面报缺料
                    logger.warning("认领前补链接池失败：%s", exc)
                # 价格重算改的是 products 行 —— 必须在上游调用前提交（2026-12-05）。
                #
                # 不提交的话，这些行锁一直持有到 `collect_and_fill_carriers`
                # （调妙手认领，最慢的一步）之后，别的任务碰到同一件商品就卡死。
                # 与 settings 行锁事故同源：锁的存活时间不能由上游响应时间决定。
                db.commit()
                try:
                    if _claim_progress is not None:
                        def report_claim_progress(event: dict[str, Any]) -> None:
                            enriched = dict(event)
                            source_index = enriched.get("sourceIndex")
                            if (isinstance(source_index, int)
                                    and 0 <= source_index < len(entries)):
                                enriched["warehouseId"] = entries[source_index].get(
                                    "warehouseId")
                            _claim_progress(enriched)

                        progress_options = {"progress": report_claim_progress}
                    else:
                        progress_options = {}
                    # 跨组共享类目树（2026-12-01）：调用方给了就复用，
                    # 没给就让 collect_and_fill_carriers 本批自建。
                    if _category_trees is not None:
                        progress_options["category_trees"] = _category_trees
                    # 续跑复用已建好的载体（2026-12-11）：认领任务续跑时，
                    # 上一轮「建出草稿但没覆盖成功」的那部分商品不该重建 ——
                    # 空壳载体天生就是拿来覆盖的。见 claim_job_service.continue_job。
                    if _reuse_carriers:
                        # 键要换成「本组 payload 下标」：调用方的 key 是
                        # 全局 warehouseId，这一组只包含其中一部分商品。
                        local_reuse: dict[int, int] = {}
                        for local_index, entry in enumerate(entries):
                            value = str(entry.get("warehouseId") or "")
                            carrier = _reuse_carriers.get(value)
                            if carrier:
                                local_reuse[local_index] = int(carrier)
                        if local_reuse:
                            progress_options["reuse_carriers"] = local_reuse
                    # 暂停（2026-12-15）：认领任务点了暂停就写完当前这件收手
                    if _should_pause is not None:
                        progress_options["should_pause"] = _should_pause
                    # 妙手接口偶发超时（下游服务响应慢/限流）时重试 2 次。
                    # 定时任务在后台跑，没人看着重试，一次超时就让整轮失败
                    # 体验很差；这里自己退避重试，把偶发问题吃掉。
                    filled = None
                    last_error: Exception | None = None
                    for attempt in range(3):
                        try:
                            filled = carrier_service.collect_and_fill_carriers(
                                db, client, payloads=payloads,
                                shop_id=int(target_shop_id),
                                verify_readback=not claim_only,
                                **progress_options)
                            # 暂停和「写出去了」一样算这一轮有结果，别重试 3 次
                            if filled.get("saved") or filled.get("paused"):
                                break
                            last_error = carrier_service.CarrierError(
                                "载体全部写入失败")
                        except carrier_service.CarrierError as exc:
                            last_error = exc
                            # 永久错误（采集源未授权 / 应用被禁用 / 令牌失效）
                            # 重试三次只是把 3 秒 ×3 的等待白烧掉，而且报出来的
                            # 还是「失败」而不是「去授权」（2026-12-08：
                            # 未授权【阿里1688】）。原样上抛，让外层用它自己的文案。
                            if (exc.details or {}).get("permanent"):
                                raise
                        if attempt < 2:
                            logger.warning(
                                "载体重建失败（第 %d/3 次），3 秒后重试：%s",
                                attempt + 1, str(last_error)[:120])
                            time.sleep(3)

                    if filled is None:
                        raise errors.unprocessable(
                            f"认领需要新建载体并写入商品，但失败了：{last_error}") from None
                except carrier_service.CarrierError as exc:
                    details = dict(exc.details or {})
                    if details.get("permanent"):
                        # 永久错误（采集源未授权）**不要把原文裹成「失败了」**：
                        # 那一层包装会把「去妙手后台授权 1688 采集源」这句
                        # 可执行的话变成一句没用的「失败了」（2026-12-08）。
                        raise errors.AppError(
                            errors.CARRIER_UNAVAILABLE,
                            str(exc), status=422,
                            details=details) from None
                    raise errors.unprocessable(
                        f"认领需要新建载体并写入商品，但失败了：{exc}") from None

                rebuilt = [str(v) for v in (filled.get("saved") or [])]
                claim_paused = bool(filled.get("paused"))
                claimed_ids = rebuilt
                filled_sources = filled.get("savedSources") or []
                claim_price_adjustments = [
                    {"warehouseId": entries[item["sourceIndex"]].get("warehouseId"),
                     "stage": "price",
                     "oldPrice": item.get("oldPrice"),
                     "costFloor": item.get("costFloor"),
                     "newPrice": item.get("newPrice"),
                     "skuKeys": item.get("skuKeys") or []}
                    for item in filled.get("priceAdjustments") or []
                    if isinstance(item.get("sourceIndex"), int)
                    and 0 <= item["sourceIndex"] < len(entries)
                ]
                failure_details = filled.get("failureDetails") or []
                if failure_details:
                    for item in failure_details:
                        source_index = item.get("sourceIndex")
                        entry = (entries[source_index]
                                 if isinstance(source_index, int)
                                 and 0 <= source_index < len(entries) else {})
                        failures.append({
                            "stage": "carrier",
                            "sourceIndex": source_index,
                            "warehouseId": entry.get("warehouseId"),
                            "detailId": item.get("detailId"),
                            "certain": item.get("certain") is True,
                            "reason": str(item.get("reason") or "载体写入失败")[:200],
                        })
                    rejected_carriers = [
                        int(item["detailId"])
                        for item in failure_details
                        if item.get("certain") is True
                        and str(item.get("detailId") or "").isdigit()
                    ]
                    if rejected_carriers:
                        try:
                            client.delete_collect_box(rejected_carriers)
                        except Exception as exc:  # noqa: BLE001 - retain original failures
                            logger.warning("清理明确拒绝的临时载体失败 %s: %s",
                                           rejected_carriers, exc)
                else:
                    for reason in (filled.get("failures") or []):
                        failures.append({"stage": "carrier", "certain": False,
                                         "reason": str(reason)[:200]})
                if not rebuilt and not claim_paused:
                    reason = "用本地商品数据新建载体并写入时失败"
                    if failures:
                        reason += "：" + "；".join(
                            str(item.get("reason") or "") for item in failures)[:180]
                    if any(item.get("certain") is not True for item in failures):
                        reason += "；部分结果未知，请先检查采集箱，勿重复认领"
                    raise errors.unprocessable(reason)

            # A successful save/claim response is not enough: the upstream
            # collect-box list is the observable result the learner relies on.
            from services import collect_box_service

            confirmed_ids = collect_box_service.verify_items_present(
                client, claimed_ids, str(target_shop_id))
            missing_ids = set(claimed_ids) - confirmed_ids
            if missing_ids:
                missing_sources = {str(detail_id): source_index
                                   for detail_id, source_index in zip(
                                       claimed_ids, filled_sources, strict=False)}
                failures.extend({
                    "stage": "collect_box_verify",
                    "detailId": detail_id,
                    "sourceIndex": missing_sources.get(detail_id),
                    "warehouseId": (entries[missing_sources[detail_id]].get("warehouseId")
                                    if missing_sources.get(detail_id) is not None else None),
                    "certain": False,
                    "reason": "已提交，但目标店铺采集箱列表尚未确认到该商品",
                } for detail_id in sorted(missing_ids))
                logger.warning("认领回执未出现在目标采集箱 account=%s shop=%s detailIds=%s",
                               account.id, target_shop_id, sorted(missing_ids))
            if filled_sources:
                confirmed_pairs = [
                    (str(detail_id), source_index)
                    for detail_id, source_index in zip(
                        claimed_ids, filled_sources, strict=False)
                    if str(detail_id) in confirmed_ids
                ]
                claimed_ids = [detail_id for detail_id, _ in confirmed_pairs]
                filled_sources = [source_index for _, source_index in confirmed_pairs]
            else:
                claimed_ids = [detail_id for detail_id in claimed_ids
                               if str(detail_id) in confirmed_ids]

            for entry, claimed_detail_id in _pair_entries(
                    entries, [], claimed_ids, saved_sources=filled_sources):
                product = entry.get("product")
                if product is not None and isinstance(product, Product):
                    state = dict(product.collected or {})
                    state[f"account:{account.id}"] = {
                        "at": now_ts(), "detailId": claimed_detail_id,
                        "shopId": str(target_shop_id),
                    }
                    if log_operator_id is not None:
                        state[f"operator:{log_operator_id}:account:{account.id}"] = dict(
                            state[f"account:{account.id}"])
                        warehouse_service.claim_product(db, product.id, log_operator_id)
                    product.collected = state
                    product.claimed = True
                    product.claimed_at = now_ts()
                    product.claimed_shop_id = str(target_shop_id)
                    # 认领也改了这一行，推版本号（理由同 _mark_published）
                    warehouse_service.bump_revision(product)
            # 认领结果必须**立刻提交**，不能挂着行锁等后面的上游调用（2026-12-05）。
            #
            # 原来这里只有 `db.flush()`：products 的行锁一直持有到
            # `claim_job_service.run` 最后那次 `db.commit()`，而中间横跨
            # `collect_and_fill_carriers`（调妙手认领，最慢的一步）和
            # `client.delete_collect_box`。
            #
            # 后果与 settings 行锁事故同源：上游慢多久，这些商品行就被锁多久。
            # 另一个任务只要碰到同一件商品就卡死，界面上表现为进度不动。
            #
            # 提交后这些改动已经落库；后面若上游失败，失败信息由调用方的
            # `_claim_chunk_outcome` 记到批次结果里，不会因为提前 commit 而丢失
            # ——「商品已认领」比「批次记录」更事实，先落它是对的。
            db.commit()
        elif same_shop:
            detail_ids = [int(entry["detailId"]) for entry in entries]
            published = [str(value) for value in detail_ids]
            if template is not None:
                template_warning = (
                    f"这 {len(entries)} 件就在目标店铺，发布的是平台里已有的草稿，"
                    f"价格已经固定；模板「{template.get('name')}」没有生效。"
                    "要改价请先在处理页按该模板重新保存这些商品。")
                warning = (f"{warning}；{template_warning}" if warning else template_warning)
        else:
            payloads = _load_carrier_payloads(db, entries, account, client)
            payloads, repriced = _repricing(payloads, entries, template, rate)
            # 载体重建前先用待发布商品的货源补链接池（与旧实现 sync_source_links 一致）
            carrier_service.harvest_from_payloads(db, payloads)
            # 串行两段：先把载体全复制出来，再逐个写入。
            #
            # 2026-11-18 试过改成流水线（collect_and_fill_carriers，边复制边写入），
            # 同一批 10 件实测 **更慢**：串行 70.8s（复制17.9+写入53.0）vs 流水线 80.5s。
            #
            # 原因：MiaoshouClient 的 Pacer 是「按账号共享的一把锁 + 1.5s 间隔」。
            # 生产者复制和消费者写入抢同一把锁，每个请求都要排队等满 1.5s；而串行时
            # 上游响应本身（复制 1.8s / 写入 5.2s）已经超过 1.5s，排队等待被自然吸收。
            # 换句话说：**并发在这里没有收益，只会多出净等待**。所以保持串行。
            #
            # 读回核验按负责人 2026-11-18 口径关闭：仓库商品在入仓阶段已完整质检，
            # 发布时再逐件拉回详情核对（约 3s/件）属于重复劳动。
            carriers = carrier_service.collect_carriers(db, client, count=len(entries))
            # 类目树在整批里只该查一次（1.8s/次）。
            #
            # 2026-11-18 负责人：「查类目树…不是这一批货都要的吗，重复处理不是麻烦吗」——
            # 之前这里没传 category_trees，fill_carriers 收到 None 后
            # resolve_leaf_cid(tree=None) 每件都会自己去查一次类目树，
            # 10 件就白查 10 次（约 18 秒）。这里提前查好传进去，整批复用。
            site_of_payload = str((payloads[0] or {}).get("site") or "MY").upper()
            category_trees: dict[str, Any] = {}
            try:
                category_trees[site_of_payload] = client.category_tree(site_of_payload)
            except Exception as exc:  # noqa: BLE001 - 查不到就保持原类目，不阻断发布
                logger.warning("发布前查类目树失败（按原类目发布）：%s", exc)
                category_trees[site_of_payload] = False
            filled = carrier_service.fill_carriers(client, carriers, payloads,
                                                   shop_id=int(target_shop_id),
                                                   verify_readback=False,
                                                   category_trees=category_trees)
            failures.extend({"detailId": item.split(":", 1)[0], "reason": item}
                            for item in filled["failures"])
            if not filled["saved"]:
                # 必须把真实原因一起带出去。原来是一句笼统的「载体全部写入失败」，
                # 用户和运维都看不出是「账号 9 的两个店铺在妙手侧报了
                # 未选择预发布店铺」（2026-11-18 实测），只能去翻日志。
                # failureDetails 里是逐条原因，failures 是精简串，两者都带上。
                reasons = [str(item) for item in (filled.get("failures") or [])]
                headline = reasons[0] if reasons else "载体写入失败"
                raise errors.AppError(
                    errors.CARRIER_UNAVAILABLE,
                    f"载体全部写入失败，本次没有发布任何商品。原因：{headline}",
                    status=422,
                    details={"failures": reasons[:5],
                             "failureDetails": (filled.get("failureDetails") or [])[:5],
                             "shopId": str(target_shop_id),
                             "accountId": str(account.id)})
            sources = filled.get("savedSources") or []
            filled_sources = [int(i) for i in sources if isinstance(i, int)
                              and 0 <= i < len(entries)]
            published = [str(value) for value in filled["saved"]]
            # 载体重建后 detailId 变了：保留原 id 供标题/日志回溯
            for index, detail_id in zip(sources, filled["saved"], strict=True):
                if isinstance(index, int) and 0 <= index < len(entries):
                    entry = entries[index]
                    entry["originDetailId"] = entry["detailId"]
                    entry["detailId"] = str(detail_id)

        # 写台账（processing）：detailId 用发布后的 id（载体重建是新 id）
        for entry, detail_id in _pair_entries(entries, published, claimed_ids,
                                              saved_sources=filled_sources):
            title = clean_text(titles.get(entry.get("originDetailId") or entry["detailId"])
                               or titles.get(entry["detailId"])
                               or entry.get("title") or "", 512)
            row = _upsert_log(db, account=account, product=entry.get("product"),
                              detail_id=detail_id, shop_id=str(target_shop_id),
                              shop_name=str(target_shop.get("name") or ""),
                              title=title, mode=mode, batch_id=batch_id,
                              status="processing",
                              schedule_id=payload.get("scheduleId"),
                              # 载体重建会换掉 detailId，originDetailId 是重建前
                              # 那个 id；用它拼出的仓库键才是这一单的稳定身份。
                              warehouse_key=product_key(
                                  entry.get("originDetailId") or entry["detailId"],
                                  target_shop_id),
                              operator_id=log_operator_id)
            row.detail = {**(row.detail or {}), "claimOnly": claim_only}
            if claim_only and entry.get("warehouseId") not in (None, ""):
                warehouse_id = str(entry["warehouseId"])
                applied_adjustments = [
                    adjustment for adjustment in claim_adjustments
                    if str(adjustment.get("warehouseId") or "") == warehouse_id
                ]
                if applied_adjustments:
                    row.detail = {**row.detail,
                                  "claimAdjustments": applied_adjustments}
            item = automation_items.get(row.product_id)
            if item is not None and not claim_only:
                # Persist the exact request identity before contacting upstream.
                # Losing the HTTP response must not lose the receipt association.
                row.detail = {**row.detail, "automationRunId": item.run_id,
                              "automationRunItemId": str(item.id)}
                item.publish_result = {"batchId": batch_id,
                                       "publishLogId": str(row.id)}
                item.updated_at = now_ts()
            logged.append(row)
        db.flush()
        if published and not claim_only:
            _submit_persisted_publish(
                db, client, detail_ids=published, shop_id=str(target_shop_id), logs=logged)
        # 平台只「已受理」时**不能**记 success：发布是异步的，平台侧稍后才判
        # 成功或失败。强制写 success 有两个后果——界面上把未确认的发布显示成
        # 「发布成功」，而且 /logs/refresh 只回源 processing 行，这些行再也
        # 拿不到回执，平台判 failed 也改不回来。
        # 保留 processing，等后台回源确认。
        for row in logged:
            row.status = "processing"
            row.reason = "已提交，等待平台回执"
            row.finished_at = None
        db.flush()
    except MiaoshouError as exc:
        raise map_upstream_error(exc) from None
    # 这里**没有** finally 释放锁，是故意的：锁活到路由里那次 commit/rollback
    # 之后才由会话事件释放（core/locks.py 的 session_lock）。
    # 用 finally 立刻释放会漏：台账里那行 processing 还没提交，第二个人查不到，
    # 照样能把同一件商品再发一遍 —— 这正是这把锁要挡的事。

    # 发布/认领都落一条批次记录，前端「认领到采集箱」面板才完整。
    # 这段必须排在 return 之前：之前写在 return 后面成了死代码，
    # 批次表永远少一条，「发布不算在批次里」正是这个 bug 的表象。
    # 记录失败不阻断发布本身 —— 上游已经提交了，回滚批次没意义。
    try:
        _record_publish_batch(db, batch_id=batch_id, account_id=account.id,
                              shop_id=str(target_shop_id),
                              operator_id=log_operator_id, logs=logged,
                              claim_only=claim_only)
    except Exception as exc:  # noqa: BLE001 - 批次记录失败不影响发布本身
        logger.warning("发布批次记录失败 batchId=%s：%s", batch_id, exc)

    return {
        "publishRequested": True,
        "mode": mode,
        "batchId": batch_id,
        "targetShopId": str(target_shop_id),
        "targetShopName": str(target_shop.get("name") or ""),
        "published": published,
        "claimed": claimed_ids,
        "claimedWarehouseIds": [str(entry["product"].id) for entry, _ in
                                _pair_entries(entries, [], claimed_ids,
                                              saved_sources=filled_sources)
                                if isinstance(entry.get("product"), Product)],
        "failures": failures,
        "claimAdjustments": claim_adjustments + claim_price_adjustments,
        "paused": claim_paused,
        "warning": warning,
        "repriced": repriced,
        "records": {
            "total": len(logged),
            "items": [serialize_log(row, account_name=account.name,
                                    operator_name=operator_name) for row in logged],
        },
    }


def _record_publish_batch(db: Session, *, batch_id: str, account_id: int,
                          shop_id: str, operator_id: int | None,
                          logs: list, claim_only: bool) -> None:
    """把这次发布/认领落成一条批次记录，让「认领到采集箱」面板能看到。

    认领走 /claim-jobs 有批次；发布走 /publish 之前没有，
    前端批次列表就少一条，看起来像「发布不算在批次里」。
    kind=warehouse_claim 与认领批次一致（前端面板按 kind 过滤），
    settings 里记 mode=publish 区分。
    """
    from models.batch import Batch

    existing = db.get(Batch, batch_id)
    if existing is not None:
        return
    results = [{
        "detailId": str(row.detail_id or ""),
        "status": str(row.status or ""),
        "message": str(row.reason or "")[:200],
        "at": row.last_requested_at,
    } for row in logs]
    status = "done" if all(r["status"] == "success" for r in results) else (
        "failed" if results and all(r["status"] in ("fail", "failed") for r in results)
        else "processing" if results and any(r["status"] == "processing" for r in results)
        else "done")
    batch = Batch(
        id=batch_id,
        status=status if results else "done",
        account_id=account_id,
        shop_id=str(shop_id or ""),
        detail_ids=[str(row.detail_id or "") for row in logs],
        current_index=len(results),
        settings={"kind": "warehouse_claim", "mode": "publish",
                  "claimOnly": claim_only},
        results=results,
        errors=[],
        finished_at=now_ts(),
        operator_id=operator_id,
    )
    db.add(batch)
    db.flush()


def sync_publish_batch_statuses(db: Session, account_id: int) -> int:
    """刷新日志后，把对应的 pub_ 批次状态从 processing 更新到最终状态。

    _record_publish_batch 只在发布时创建批次（existing is not None 则跳过），
    之后即使平台回执到了、日志已改判，批次本身永远停在 processing。
    此函数按 batch_id 拉取日志，只要所有日志都已落定（非 processing），
    就把批次状态同步过来。
    """
    from models.batch import Batch
    from models.publish_log import PublishLog

    processing_batches = [
        b for b in db.query(Batch).filter(
            Batch.account_id == account_id,
            Batch.status == "processing",
        ).all()
        if (b.settings or {}).get("kind") == "warehouse_claim"
        and (b.settings or {}).get("mode") == "publish"
    ]
    synced = 0
    for batch in processing_batches:
        logs = db.query(PublishLog).filter(
            PublishLog.batch_id == batch.id
        ).all()
        if not logs:
            continue
        statuses = [str(log.status or "") for log in logs]
        if any(s == "processing" for s in statuses):
            continue  # 仍有未确认，等下一次刷新
        new_status = "done" if any(s == "success" for s in statuses) else "failed"
        results = [{
            "detailId": str(log.detail_id or ""),
            "status": str(log.status or ""),
            "message": str(log.reason or "")[:200],
            "at": log.last_requested_at or log.finished_at,
        } for log in logs]
        batch.status = new_status
        batch.results = results
        batch.current_index = len(results)
        batch.finished_at = now_ts()
        batch.updated_at = now_ts()
        synced += 1
    return synced


def _pair_entries(entries: list[dict[str, Any]], published: list[str],
                  claimed: list[str],
                  saved_sources: list[int] | None = None
                  ) -> list[tuple[dict[str, Any], str]]:
    """把「发布后的 id」与「仓库条目」配对。

    载体部分失败时 published 只含成功项，必须按 savedSources 的下标配对；
    仅当没有 savedSources（direct / claimOnly 分支）时才按顺序整体配对。
    """
    ids = claimed or published
    if not ids:
        return []
    if saved_sources and len(saved_sources) == len(ids):
        paired: list[tuple[dict[str, Any], str]] = []
        for index, detail_id in zip(saved_sources, ids, strict=True):
            if isinstance(index, int) and 0 <= index < len(entries):
                paired.append((entries[index], str(detail_id)))
        return paired
    if len(ids) == len(entries):
        return list(zip(entries, ids, strict=True))
    # 无配对信息时宁可少记日志，也不张冠李戴
    return []


def reconcile_product_publish(db: Session, log: PublishLog) -> None:
    """Only a final successful receipt can mark a teacher's shared product published."""
    if log.status != "success" or log.product_id is None or _is_claim_only_log(db, log):
        return
    if log.operator_id is not None:
        from models.operator import Operator
        from services import operator_service

        operator = db.get(Operator, log.operator_id)
        # A member's publication is represented by their own log and never
        # changes the shared product for other members.
        if operator is None or operator_service.role_of(operator) == operator_service.ROLE_MEMBER:
            return
    product = db.get(Product, log.product_id)
    account = db.get(Account, log.account_id) if log.account_id is not None else None
    if product is None or product.deleted_at is not None or account is None:
        return
    _mark_published(db, [{"product": product, "detailId": log.detail_id}], log.shop_id, account)


def _mark_published(db: Session, entries: list[dict[str, Any]], shop_id: str,
                    account: Account) -> None:
    stamp = now_ts()
    for entry in entries:
        product = entry.get("product")
        if not isinstance(product, Product):
            continue
        draft_verified = product.draft_verified_revision == product.revision
        quality_verified = warehouse_service._quality_review_summary(product)[0] == "verified"
        product.claimed = True
        product.claimed_at = product.claimed_at or stamp
        product.claimed_shop_id = str(shop_id)
        product.status = "published"
        state = dict(product.collected or {})
        state[account.name] = {"at": stamp, "detailId": entry.get("detailId")}
        product.collected = state
        product.updated_at = stamp
        # 发布也会改商品行（status → published）。漏了这一步，别人手上那份
        # 「发布前」的详情页仍然能拿旧版本号改标题，把刚发布的商品改回 ready。
        warehouse_service.bump_revision(product)
        # Only publication metadata changed; verified product contents stay valid.
        if draft_verified:
            product.draft_verified_revision = product.revision
        if quality_verified:
            product.quality_review = {
                **(product.quality_review or {}), "verifiedRevision": product.revision,
            }
    db.flush()


def account_client_for(db: Session, account_id: Any) -> tuple[Account, MiaoshouClient]:
    from services.account_service import require_account

    account = require_account(db, account_id)
    return account, account_client(account)


def available_shops(db: Session, account: Account) -> list[dict[str, Any]]:
    from services.account_service import cached_shops, fetch_shops

    shops = cached_shops(account)
    if shops:
        return shops
    shops, _degraded = fetch_shops(db, account, refresh=True)
    return shops
