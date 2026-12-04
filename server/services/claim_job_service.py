"""Persist each claim before calling the upstream service."""
from __future__ import annotations

import logging
import os
import time
from typing import Any

from sqlalchemy.orm import Session

from core import errors
from core.locks import hold_for_session
from core.utils import new_batch_id, now_ts
from db.session import SessionLocal
from models.automation_run import AutomationRun, AutomationRunItem
from models.batch import Batch, BatchItem
from models.operator import Operator
from models.product import Product
from services import (
    account_service,
    batch_service,
    operator_service,
    publish_service,
)

logger = logging.getLogger(__name__)
KIND = "warehouse_claim"
# 发布到店铺的任务（publish_job_service）和认领任务共用同一个批次页与同一套
# 批次表，只是 kind 不同。批次页要能同时看到两种，所以这里放行两个 kind。
VISIBLE_KINDS = (KIND, "publish_job")
MAX_ITEMS = 5000
# 一个认领批次多久没动静就判定「已经死了」。
#
# 认领是进程内跑的，进程被杀时没人把 status 改回来。启动恢复
# （recover_interrupted_on_startup）能收拾「重启前」的残留，但如果进程
# 一直活着、那条 worker 线程自己死了（比如卡在一个永不返回的 HTTP 上），
# 启动恢复管不到 —— 它会一直挂着，并且把「重新认领」拦住。
#
# 这个超时是最后一道闸：超过它，任何一次新建认领都会顺手把这条标记成失败。
STALE_JOB_SECONDS = 30 * 60

# 商品被别的任务占着时，认领等多久（2026-12-04）。
#
# 现场：负责人先发起发布任务（68 件），两分钟后又对同一批商品发起认领，
# 认领一秒内 68 件全失败，提示「这件正在发布中，请等上一轮结束」。
# 两个都是我们自己的任务，发布跑完锁就自动释放，认领排队等一下就行，
# 不该让人手工重试。
#
# 步长 10 秒、上限 10 分钟：发布 68 件大约 3~8 分钟，够它跑完。
# 超过上限说明对面真的卡死了（那时候报失败是对的，但也说明有别的问题）。
BUSY_WAIT_STEP_SECONDS = 10
BUSY_WAIT_MAX_SECONDS = 10 * 60


def _is_busy_conflict(exc: BaseException) -> bool:
    """是不是「商品正被另一个任务占用」的互斥冲突（2026-12-04）。

    只认 `CONFLICT_BUSY`。这个码专门表示「等一会儿就能成」，
    与真正的参数错、上游错区分开（见 core/errors.py 里两个码的注释）。
    上游错误绝不能当成 BUSY 去等 —— 等多久上游也不会好。
    """
    return (isinstance(exc, errors.AppError)
            and str(getattr(exc, "code", "") or "") == errors.CONFLICT_BUSY)

COPY_BATCH_SIZE = 100


def create(db: Session, body: dict[str, Any], account_id: int, operator_id: int | None) -> Batch:
    if body.get("confirm") is not True:
        raise errors.validation("请确认认领", field="confirm")
    if not str(body.get("shopId") or "").strip():
        raise errors.validation("请选择目标店铺", field="shopId")
    items = body.get("items") or []
    ids = [str(item.get("warehouseId") or "").strip() for item in items]
    if not ids or any(not value.isdigit() for value in ids):
        raise errors.validation("请选择仓库商品", field="items")
    if len(ids) > MAX_ITEMS or len(set(ids)) != len(ids):
        raise errors.validation("商品重复或数量超过 5000 件", field="items")
    operator = operator_service.get(db, operator_id) if operator_id is not None else None
    _validate_member_items(db, ids, operator, account_id)
    hold_for_session(db, [f"claim-create:{account_id}:{operator_id}"], blocking=False,
                     busy_message="认领任务正在创建，请稍后查看批次")
    # 先收掉已经死掉的批次，否则下面那条「已在认领」会把它永久拦死
    reap_stale(db, account_id=account_id)
    active = db.query(Batch).filter(
        Batch.account_id == account_id, Batch.operator_id == operator_id,
        Batch.shop_id == str(body["shopId"]),
        Batch.status.in_(["pending", "running"])).all()
    for previous in active:
        if ((previous.settings or {}).get("kind") == KIND
                and set(ids).intersection(str(value) for value in previous.detail_ids or [])):
            raise errors.busy("这些商品已有认领任务，请在批次中查看进度", batchId=previous.id)
    batch = Batch(id=new_batch_id("clm"), status="pending", account_id=account_id,
                  shop_id=str(body["shopId"]), detail_ids=ids, current_index=0,
                  settings={"kind": KIND, "request": body}, results=[], errors=[],
                  operator_id=operator_id)
    db.add(batch)
    db.flush()
    db.add_all([BatchItem(batch_id=batch.id, detail_id=value, status="pending") for value in ids])
    db.flush()
    return batch


def continue_job(db: Session, batch_id: str, account_id: int,
                 operator: Operator | None = None) -> Batch:
    """「继续」一个中断的认领任务：把**还没处理过**的商品重新排一个任务。

    ## 为什么要有这个（2026-12-04）

    负责人：「这种中断的怎么继续没有继续按键吗」。

    现场：500 件的认领跑到 100 件被中断（服务重启），界面显示
    「失败 · 100/500 件 · 20%」，只能「查看明细」和「删除」——
    剩下 400 件没有任何入口能继续，只能重新去仓库里再选一遍。

    ## 只继续 pending 的，绝不碰 failed 的

    两类子项必须分开，因为**风险完全不同**：

      · `pending`（从来没跑过）→ 重跑是安全的，继续的就是它们
      · `failed` + 「结果未知」→ 上游可能**已经把草稿建出来了**，
        再认领一次会多出一份重复草稿。这类必须人工先去采集箱核对，
        所以这里**不带它们**，并且在返回里说明有多少件被留下。
      · `ok` → 已经成功，当然不重跑

    返回新建的批次；调用方拿它去投递后台任务。
    """
    source = get(db, batch_id, account_id, operator)
    if (source.settings or {}).get("kind") != KIND:
        raise errors.validation("只有认领任务可以继续", field="batchId")
    if source.status in {"pending", "running"}:
        raise errors.busy("这个任务还在跑，等它结束再继续", batchId=batch_id)
    items = batch_service.items_of(db, batch_id)
    pending_ids = [str(item.detail_id) for item in items
                   if item.status in {"pending", "running"}]
    if not pending_ids:
        raise errors.validation(
            "没有可继续的商品：剩下的都是已成功或结果未知的。"
            "结果未知的那些请先到采集箱核对", field="batchId")
    body = {
        "confirm": True,
        "claimOnly": True,
        "shopId": source.shop_id,
        "items": [{"warehouseId": value} for value in pending_ids],
    }
    return create(db, body, account_id, source.operator_id)


def reap_stale(db: Session, *, account_id: int | None = None) -> int:
    """把长时间没动静的 pending/running 认领批次标记为失败。

    返回处理条数。**只动认领类批次**（`settings.kind == KIND`），
    发布批次有自己的 recover 逻辑，不要在这里顺手改。
    """
    cutoff = now_ts() - STALE_JOB_SECONDS
    query = db.query(Batch).filter(Batch.status.in_(["pending", "running"]))
    if account_id is not None:
        query = query.filter(Batch.account_id == account_id)
    reaped = 0
    for batch in query.all():
        if (batch.settings or {}).get("kind") != KIND:
            continue
        # 用 updated_at 判断：worker 每推进一件都会 touch 一次
        touched = float(batch.updated_at or batch.created_at or 0)
        if touched >= cutoff:
            continue
        for item in batch_service.items_of(db, batch.id):
            if item.status in {"pending", "running"}:
                item.status = "failed"
                item.message = "任务长时间没有进展，已判定中断，可以重新认领"
        batch.status = "failed"
        batch.errors = [*(batch.errors or []),
                        "任务长时间没有进展，已判定中断"]
        batch.finished_at = now_ts()
        batch.updated_at = now_ts()
        reaped += 1
    if reaped:
        db.commit()
        logger.warning("回收了 %d 个卡死的认领批次", reaped)
    return reaped


def _validate_member_items(db: Session, warehouse_ids: list[str],
                           operator: Operator | None, account_id: int) -> None:
    """Members may import shared finished products or their own automation results."""
    if operator is None or operator_service.role_of(operator) != operator_service.ROLE_MEMBER:
        return
    if not account_service.has_account_access(db, account_id, operator.id):
        raise errors.AppError(errors.FORBIDDEN,
                              "无权访问该妙手账号", status=403)
    from services import group_access
    from services.warehouse_service import active_query

    # 受限分组：学员不能把「自营海外仓 / 海外仓定制款 / 精品」的货导入采集箱。
    # 负责人 2026-11-19 明确这三组只给老师和管理员。
    # 放在账号校验之后、逐件校验之前 —— 分组拦截是更粗的边界，
    # 先拦掉能省一轮查询，报错信息也更直接。
    restricted_rows = (db.query(Product.group_id)
                       .filter(Product.id.in_([int(v) for v in warehouse_ids
                                               if str(v).isdigit()]),
                               Product.group_id.isnot(None))
                       .distinct().all())
    group_access.guard_products(db, operator, [row[0] for row in restricted_rows],
                                action="导入采集箱")

    # Keep each query below SQLite's bind-parameter limit; large claim jobs may
    # contain thousands of items, while execution rechecks only 100 at a time.
    for start in range(0, len(warehouse_ids), COPY_BATCH_SIZE):
        id_chunk = warehouse_ids[start:start + COPY_BATCH_SIZE]
        product_ids = [int(ident) for ident in id_chunk]
        products = {
            str(product.id): product
            for product in active_query(db).filter(Product.id.in_(product_ids)).all()
        }
        missing = next((ident for ident in id_chunk if ident not in products), None)
        if missing is not None:
            raise errors.not_found(f"仓库里没有商品 {missing}", id=missing)

        owned_automation_results = {
            int(row[0]) for row in db.query(AutomationRunItem.product_id)
            .join(AutomationRun, AutomationRun.id == AutomationRunItem.run_id)
            .filter(AutomationRunItem.product_id.in_(product_ids),
                    AutomationRun.owner_operator_id == operator.id)
            .all()
        }
        for ident in id_chunk:
            product = products[ident]
            if product.automation_result:
                if (product.id in owned_automation_results
                        and product.account_id is not None
                        and account_service.has_account_access(
                            db, product.account_id, operator.id)):
                    continue
                raise errors.AppError(
                    errors.FORBIDDEN,
                    "无权访问其他学员的自动化处理结果", status=403,
                    details={"warehouseId": ident},
                )


def _is_global_operator(operator: Operator | None) -> bool:
    return (operator is None
            or operator_service.role_of(operator) in {
                operator_service.ROLE_ADMIN, operator_service.ROLE_TEACHER})


def _assert_job_owner(batch: Batch, operator: Operator | None) -> None:
    if not _is_global_operator(operator) and batch.operator_id != operator.id:
        raise errors.not_found("任务不存在", batchId=batch.id)


def _claim_chunk_outcome(result: Any, chunk: list[dict[str, Any]]) -> tuple[
        set[str], dict[str, str], bool]:
    """Resolve one completed publish response without guessing on unknown results."""
    if not isinstance(result, dict):
        return set(), {}, False
    claimed = result.get("claimedWarehouseIds")
    if not isinstance(claimed, list):
        return set(), {}, False

    expected = [str(item.get("warehouseId") or "").strip() for item in chunk]
    expected_set = set(expected)
    succeeded = {str(value) for value in claimed if str(value) in expected_set}
    if (len(succeeded) != len(claimed)
            or any(str(value) not in expected_set for value in claimed)):
        return succeeded, {}, False

    missing = expected_set - succeeded
    messages: dict[str, str] = {}
    failures = result.get("failures")
    if isinstance(failures, str):
        failures = [failures] if failures else []
    if not isinstance(failures, list):
        return succeeded, messages, not missing and not failures
    if not missing:
        return succeeded, messages, not failures
    if not failures:
        return succeeded, messages, False

    has_failure_identity = False
    has_unmapped_failure = False
    for failure in failures:
        if isinstance(failure, dict):
            reason = str(failure.get("reason") or failure.get("message")
                         or failure.get("error") or "").strip()
            stage = str(failure.get("stage") or "").strip().lower()
            warehouse_id = str(failure.get("warehouseId") or "").strip()
            source_index = failure.get("sourceIndex")
            if source_index is not None:
                if isinstance(source_index, bool) or not isinstance(source_index, int):
                    return succeeded, messages, False
                try:
                    index = int(source_index)
                except (TypeError, ValueError):
                    return succeeded, messages, False
                if index < 0 or index >= len(expected):
                    return succeeded, messages, False
                indexed_id = expected[index]
                if warehouse_id and warehouse_id != indexed_id:
                    return succeeded, messages, False
                warehouse_id = warehouse_id or indexed_id
            has_failure_identity = (
                has_failure_identity or bool(warehouse_id) or source_index is not None)
            if (stage in {"collect_box_verify", "claim_result_unknown", "upstream_unknown"}
                    or any(marker in reason for marker in (
                        "结果未知", "尚未确认", "勿重复操作", "先检查采集箱"))):
                return succeeded, messages, False
            if not reason:
                return succeeded, messages, False
            if warehouse_id in succeeded:
                return succeeded, messages, False
            if warehouse_id:
                if warehouse_id not in missing:
                    return succeeded, messages, False
                if warehouse_id in messages and messages[warehouse_id] != reason:
                    return succeeded, messages, False
                messages[warehouse_id] = reason[:500]
            else:
                has_unmapped_failure = True
            if failure.get("certain") is False:
                if warehouse_id in messages:
                    messages[warehouse_id] = (
                        f"结果未知，请先核对采集箱：{messages[warehouse_id]}")[:500]
                return succeeded, messages, False
        elif not str(failure or "").strip():
            return succeeded, messages, False
        else:
            has_unmapped_failure = True

    if missing == messages.keys():
        return succeeded, messages, not has_unmapped_failure

    if not has_failure_identity and len(missing) == 1 and len(failures) == 1:
        # Older responses omitted per-item identity. A single missing product
        # and a single explicit failure still have an unambiguous mapping.
        legacy_reasons = [
            str(value.get("reason") or value.get("message") or value.get("error") or "").strip()
            if isinstance(value, dict) else str(value or "").strip()
            for value in failures
        ]
        legacy_reasons = [reason for reason in legacy_reasons if reason]
        if legacy_reasons:
            return succeeded, {next(iter(missing)): legacy_reasons[0][:500]}, True
    return succeeded, messages, False


def get(db: Session, batch_id: str, account_id: int,
        operator: Operator | None = None) -> Batch:
    batch = batch_service.get(db, batch_id)
    if (batch.account_id != account_id
            or (batch.settings or {}).get("kind") not in VISIBLE_KINDS):
        raise errors.not_found("任务不存在", batchId=batch_id)
    _assert_job_owner(batch, operator)
    return batch


def _decorate_names(db: Session, items: list[dict[str, Any]]) -> None:
    """给任务补上**账号名和店铺名**（2026-12-04）。

    负责人：「这种都不知道是发到哪个账号的哪个店铺不能显示吗，
    只显示店铺的数字看不出来」。

    原来卡片上只有 `shopId=18776500` 这种妙手内部数字，人和店铺对不上号。
    这里一次性查两张小表把名字补上，避免逐行查库：

      · `accountName` —— 妙手账号名（吴丽玲 / 梁静 …）
      · `shopNames`   —— 该账号下的店铺名列表

    `Batch.shop_id` 可能是逗号分隔的多个店铺（发布任务会跨店），
    所以按逗号拆开逐个解析。查不到就退回原始数字 —— 宁可用 id 也不能空着。
    """
    from models.account import Account
    from models.shop import Shop

    accounts = {str(row.id): (row.name or "") for row in db.query(Account).all()}
    # (account_id, 妙手shop_id) → 店铺名。同一个妙手店铺 id 可能挂在
    # 不同账号下（不同代理商），所以必须带 account_id 一起做键。
    shops = {(str(row.account_id), str(row.shop_id)): (row.name or "")
             for row in db.query(Shop).all()}
    for item in items:
        account_id = str(item.get("accountId") or "")
        item["accountName"] = accounts.get(account_id, "")
        names: list[str] = []
        for raw in str(item.get("shopId") or "").split(","):
            shop_id = raw.strip()
            if not shop_id:
                continue
            names.append(shops.get((account_id, shop_id)) or shop_id)
        item["shopNames"] = names


def list_jobs(db: Session, account_id: int | None, limit: int,
              operator: Operator | None = None) -> dict[str, Any]:
    """任务台账。`account_id=None` 表示**看这个操作者的全部任务**。

    ## 为什么必须支持「全部账号」（2026-12-04）

    负责人：「为什么创建了批次里面不显示」。

    实物数据：界面选的是「吴丽玲 / c wll shop」，点发布后建出两个任务：

        pub_9fd2b95f3c99  acc=9（梁静）   shop=19956376,20080061
        pub_8d44f6a33464  acc=12（奚佳玥） shop=19977183,20193320

    一个发布动作会把**多个账号**下的商品按账号拆成多个任务
    （`publish_job_service.create` 按商品所属账号分组）。而原来这里
    `filter(Batch.account_id == account_id)` 只查当前选中的那个账号，
    于是刚建的两个任务在界面上**一个都不显示** —— 弹窗还写着
    「可到批次查看进度」，用户去了却什么都没有。

    批次是**任务台账**，不是商品列表的下级视图，不该被「商品当前选中
    哪个账号」过滤掉。所以这里放开成业务语义上的「我的任务」。

    权限：非全局操作者（学员）仍然只能看到自己建的任务（operator_id 过滤），
    不会因为放开账号维度就看到别人的。
    """
    query = db.query(Batch)
    if account_id is not None:
        query = query.filter(Batch.account_id == account_id)
    if not _is_global_operator(operator):
        query = query.filter(Batch.operator_id == operator.id)
    rows = query.order_by(Batch.created_at.desc()).all()
    jobs = [row for row in rows if (row.settings or {}).get("kind") in VISIBLE_KINDS]
    items = [batch_service.serialize(row) for row in jobs[:limit]]
    _decorate_names(db, items)
    return {"items": items, "total": len(jobs)}


def recover_interrupted_on_startup() -> int:
    """把上次进程死掉时残留的 pending/running 认领批次收尾。

    ## 为什么必须做

    认领是**进程内**跑的（`run()` 里直接循环调妙手），进程一重启，那些
    停在 `running` 的批次就再也没人推进了。表现为：

      · 界面一直显示「认领中」，一天都不动
      · 进度停在 0/203（子项还全是 running）
      · 想重新认领 —— `create()` 里有 `Batch.status.in_(["pending","running"])`
        的去重检查，会被当成「任务还在跑」直接拦住

    ## 原实现为什么没生效

    第一行是 `if os.getenv("AOHUANG_CLAIM_RECOVER_SINGLE_WORKER") != "1":
    return 0`，而这个变量谁都没设过（2026-11-25 在
    `/etc/aohuang-listing-v2.env` 里确认不存在）。于是这个函数**从来没
    执行过一次**，两个批次就这样卡了 19 小时。

    现在的取值规则（默认就恢复，不要靠人去设环境变量）：
      · 显式设 `0` → 不恢复（多 worker 部署时用，避免互相踩）
      · 其他任何情况 → 恢复

    多 worker 之所以需要关掉：几个 worker 同时启动，A 会把 B 正在跑的任务
    误判成「服务中断」。当前服务是 `--workers 1`，所以默认开。
    """
    if os.getenv("AOHUANG_CLAIM_RECOVER_SINGLE_WORKER", "1") == "0":
        return 0
    count = 0
    db = SessionLocal()
    try:
        for batch in db.query(Batch).filter(Batch.status.in_(["pending", "running"])).all():
            kind = (batch.settings or {}).get("kind")
            # 2026-12-04 扩到 publish_job：原来只收尾认领任务，
            # 发布任务重启后会**永远停在「进行中」**。
            #
            # 现场（负责人截图：进行中 · 店铺 19897907 · 0/68 件 · 待处理 68）：
            # `pub_e3a6cd553e0b` 建于 17:26，24 分钟 `updated_at` 没动，
            # 进度还写着「正在发布第 1/1 个店铺，单店约 30~60 秒」。
            # 真因是当天多次重启服务（0.1.75/76/77 发版）把后台线程杀了，
            # 而 `publish_job_service.run()` 只从 `pending` 起跑，
            # 没有任何代码会接手 `running` 的残留 —— 于是它永远挂着，
            # 还会一直占着那 68 件商品的锁，把后续认领全挡在门外。
            if kind not in VISIBLE_KINDS:
                continue
            is_publish = kind == "publish_job"
            interrupted = ("服务中断，发布结果未知，请先到妙手核对后再重试"
                           if is_publish else
                           "服务中断，认领结果未知，请先到采集箱核对")
            for item in batch_service.items_of(db, batch.id):
                if item.status != "running":
                    continue
                item.status = "failed"
                item.message = interrupted
                if not is_publish:
                    batch.results = [*(batch.results or []),
                                     {"detailId": item.detail_id,
                                      "status": "failed", "message": item.message,
                                      "at": now_ts()}]
                    batch.current_index = int(batch.current_index or 0) + 1
            batch.status = "failed"
            batch.errors = [*(batch.errors or []), interrupted]
            # 进度也要落到 failed，否则界面读 settings.progress 仍显示进行中
            batch.settings = {**(batch.settings or {}), "progress": {
                **((batch.settings or {}).get("progress") or {}),
                "stage": "failed",
                "interrupted": True}}
            batch.finished_at = now_ts()
            batch.updated_at = now_ts()
            count += 1
        db.commit()
        return count
    finally:
        db.close()


def delete(db: Session, batch_id: str, account_id: int,
           operator: Operator | None = None) -> dict[str, Any]:
    """删掉一条已结束的任务记录（只删台账，不动妙手侧任何商品）。"""
    batch = get(db, batch_id, account_id, operator)
    if batch.status in {"pending", "running"}:
        raise errors.busy("任务还在跑，等它结束再删", batchId=batch.id)
    db.query(BatchItem).filter(BatchItem.batch_id == batch.id).delete(
        synchronize_session=False)
    db.delete(batch)
    db.flush()
    return {"deleted": 1, "batchId": batch_id}


def run(batch_id: str) -> None:
    db = SessionLocal()
    try:
        batch = batch_service.get(db, batch_id)
        if (batch.settings or {}).get("kind") != KIND:
            return
        # Repeated worker delivery must not copy the same batch twice.
        started = db.query(Batch).filter(
            Batch.id == batch_id, Batch.status == "pending").update(
                {Batch.status: "running"}, synchronize_session=False)
        db.commit()
        if started != 1:
            return
        db.refresh(batch)
        body = dict((batch.settings or {}).get("request") or {})
        source_items = body.get("items") or []
        item_ids = [item.id for item in batch_service.items_of(db, batch_id)]
        # 跨组共享的类目树缓存（2026-12-01）。
        #
        # 原来它在 `collect_and_fill_carriers` 里是局部变量，每组重建一次。
        # 267 件分 3 组 = 多付 2 次类目树查询（每次约 3~5 个上游调用，
        # 按 Pacer 0.9s 算约 3~5 秒 + 响应时间）。负责人问的
        # 「200 超过那不是又要从头开始很慢啊」—— 就是这笔。
        #
        # 类目树在整个认领周期内不变（同一个站点），完全可以提出来共享。
        category_trees: dict[str, Any] = {}
        # 因为「商品被别的任务占着」而等待的累计秒数（见 BUSY_WAIT_* 常量）
        waited = 0
        # 等锁的墙钟截止时间（None 表示还没开始等）
        busy_deadline: float | None = None
        # 用 while 而不是 for：撞到 BUSY 时要**重跑同一块**。
        #
        # 2026-12-04 踩到的坑（被真跑测试抓出来的）：原来是
        # `for start in range(...)`，BUSY 分支里 `continue` 会直接推进到
        # 下一个 start —— 而单块任务（≤100 件）根本没有下一个 start，
        # 于是那一块**一次都没重跑**，批次还被标成 done。
        # 表现就是「显示成功，但商品一件没处理」。
        #
        # while + 手动 `start += COPY_BATCH_SIZE` 之后，BUSY 分支的
        # `continue` 回到同一个 start，才是真正的「排队等锁再干活」。
        start = 0
        while start < len(source_items):
            chunk = source_items[start:start + COPY_BATCH_SIZE]
            chunk_ids = item_ids[start:start + len(chunk)]
            for item_id in chunk_ids:
                item = db.get(BatchItem, item_id)
                item.status = "running"
                item.attempt += 1
            progress = {"stage": "copying", "offset": start,
                        "total": len(source_items), "groupSize": len(chunk),
                        "processed": 0, "verified": 0, "failed": 0,
                        "created": 0,
                        # 速度必须用「本组」口径：offset 是跨组累计（第二组从
                        # 100 开始），而这个时间每组重置。第一版 ETA 把两者
                        # 相除 —— 第二组 30 件时拿「本组已用 60 秒」除以
                        # 「跨组已完成 130 件」，算出个位数秒/件，纯属胡来
                        # （2026-11-30 负责人看到 12/15 秒就是这么来的）。
                        "groupStartedAt": now_ts()}
            batch.settings = {**(batch.settings or {}), "progress": progress}
            batch.updated_at = now_ts()
            db.commit()
            body["items"] = chunk
            body["accountId"] = str(batch.account_id)
            body["batchId"] = batch.id
            body["forceRebuild"] = True
            body["claimOnly"] = True

            def report(event: dict[str, Any], _progress: dict[str, Any] = progress) -> None:
                # Commit progress separately without releasing publish locks.
                # SQLite allows one writer, so retain its group boundaries.
                if db.get_bind().dialect.name == "sqlite":
                    return
                # `created` 必须放行（2026-11-30）：
                #
                # 认领是「先建空草稿（复制），再逐件写入」。复制阶段的进度
                # 只在 carrier_created 事件里，而原来这个 key 被白名单挡掉了 ——
                # 于是复制跑了多久，界面上都是 0%，用户以为卡死（负责人：
                # 「一直是0其实很慢，已经五分钟了还是显示这个」）。
                # 现在把已建出的草稿数也存下来，界面能显示「已建出 X / N」。
                #
                # 2026-12-01 又补了几个「卡住时唯一能看的东西」：
                #   · built / need  —— 已建出多少、还缺多少（采集阶段）
                #   · attempt / rounds —— 第几次尝试 / 共几次（等妙手采集）
                #   · elapsed       —— 本组已用多少秒（判断是不是吊死了）
                # 现场那次两个批次卡在 0/67、0/100 十几分钟，界面上只有一句
                # 「正在批量复制采集箱载体」，分不清是慢还是死了。
                # 2026-12-03 补：漏了 link / error / reason 就会「界面上什么都看不到」。
                #
                # 现场：账号 18 的妙手应用被禁用，每次认领一件都立刻失败，
                # progress 里只有 created=0 / elapsed=0，界面停在 0 进度，
                # 负责人只能反复重试。真正的错误在 `error` / `reason` 字段里，
                # 但白名单没放行，写库时被丢掉了。
                #
                # 放行这三个字段后，界面能直接显示「第 N 次尝试失败：<原因>」。
                _progress.update({key: value for key, value in event.items()
                                  if key in {"stage", "processed", "verified", "saved", "failed",
                                             "warehouseId", "created", "detailId",
                                             "built", "need", "attempt", "rounds", "elapsed",
                                             "link", "error", "reason", "commonId",
                                             "copies", "sourceIndex", "deferred"}})
                progress_db = SessionLocal()
                try:
                    current = progress_db.get(Batch, batch_id)
                    if current is not None and current.status == "running":
                        current.settings = {**(current.settings or {}),
                                            "progress": dict(_progress)}
                        current.updated_at = now_ts()
                        progress_db.commit()
                except Exception:
                    progress_db.rollback()
                    logger.warning("Could not persist claim progress for %s", batch_id,
                                   exc_info=True)
                finally:
                    progress_db.close()
            stop_after_chunk = False
            unknown_message = "处理失败或结果未知，请先在采集箱核对"
            try:
                # Recheck live membership/claims immediately before the upstream
                # side effect; ownership or product claims may change while a job waits.
                owner = (operator_service.get(db, batch.operator_id)
                         if batch.operator_id is not None else None)
                if batch.operator_id is not None and owner is None:
                    raise errors.AppError(errors.FORBIDDEN,
                                          "任务所属账号已失效", status=403)
                if owner is not None:
                    operator_service.require_enabled(owner)
                _validate_member_items(
                    db,
                    [str(raw.get("warehouseId") or "").strip() for raw in chunk],
                    owner,
                    batch.account_id,
                )
                # This is an internal, persisted claim job. Run through the
                # non-student publish branch so claimOnly stays unavailable to
                # direct student publish requests, while still attributing the
                # resulting ledger rows to the job owner.
                result = publish_service.publish(
                    db, body, _log_operator_id=batch.operator_id, _claim_progress=report,
                    _category_trees=category_trees)
                succeeded, failure_messages, known_outcome = _claim_chunk_outcome(
                    result, chunk)
                if not known_outcome:
                    stop_after_chunk = True
                    logger.warning(
                        "Claim job %s batch at %s returned an unknown outcome",
                        batch_id, start)
                db.commit()
            except Exception as exc:  # upstream outcome can be unknown; never retry automatically
                db.rollback()
                succeeded = set()
                failure_messages = {}
                # 「正被另一个任务占着」要排队等待，不能整批判失败（2026-12-04）。
                #
                # 现场：负责人 17:26 发起发布任务（68 件），17:28 又对同一批商品
                # 发起认领，认领**一秒内 68 件全失败**，提示
                # 「这件正在发布中，请等上一轮结束」。
                #
                # 这是两个我们自己的任务在抢同一批商品的锁（core/locks.py 的
                # 会话级互斥）。互斥本身是对的 —— 同一件商品不能边发布边认领。
                # 但**不该让用户去手工重试**：发布任务跑完锁自然释放，认领
                # 只要排队等它就行。
                #
                # 所以这里识别 CONFLICT_BUSY：不判失败，睡一会儿重跑同一块。
                # 上限 BUSY_WAIT_MAX_SECONDS，超时才按失败处理（那时候确实
                # 有别的任务卡死了，得让人知道）。
                if _is_busy_conflict(exc):
                    # 用**墙钟截止时间**而不是累加 slept 秒数：
                    # 步长被配成 0（或未来改成动态退避）时，累加式上限会
                    # 变成死循环 —— 加不出秒数就永远不超限。
                    if busy_deadline is None:
                        busy_deadline = time.monotonic() + BUSY_WAIT_MAX_SECONDS
                    remaining = busy_deadline - time.monotonic()
                    if remaining > 0:
                        waited = BUSY_WAIT_MAX_SECONDS - int(remaining)
                        logger.info(
                            "Claim job %s 等待其他任务释放商品锁（已等 %d 秒）",
                            batch_id, waited)
                        db.expire_all()
                        batch = batch_service.get(db, batch_id)
                        batch.settings = {**(batch.settings or {}), "progress": {
                            **((batch.settings or {}).get("progress") or {}),
                            "stage": "waiting_lock",
                            "waitSeconds": waited}}
                        batch.updated_at = now_ts()
                        db.commit()
                        time.sleep(min(BUSY_WAIT_STEP_SECONDS, remaining))
                        # 不推进 start：while 循环会重跑同一块
                        continue
                stop_after_chunk = True
                unknown_message = f"处理失败或结果未知，请先在采集箱核对：{exc}"[:500]
                logger.warning("Claim job %s batch at %s failed", batch_id, start, exc_info=True)
            db.expire_all()
            batch = batch_service.get(db, batch_id)
            rows = list(batch.results or [])
            for item_id in chunk_ids:
                item = db.get(BatchItem, item_id)
                item.status = "ok" if item.detail_id in succeeded else "failed"
                if item.status == "ok":
                    item.message = "认领成功"
                else:
                    item.message = (failure_messages.get(item.detail_id)
                                    or (unknown_message if stop_after_chunk
                                        else "认领失败，旧版回执未提供单件原因"))
                rows.append({"detailId": item.detail_id, "status": item.status,
                             "message": item.message, "at": now_ts()})
            batch.current_index = start + len(chunk)
            batch.results = rows
            batch.updated_at = now_ts()
            db.commit()
            if stop_after_chunk:
                break
            # 只有真正处理完一块才推进；BUSY 等待走的是上面的 continue，
            # 不会执行到这里，所以同一块会被重跑。
            start += COPY_BATCH_SIZE
        batch.status = (
            "failed"
            if any(row.status == "failed" for row in batch_service.items_of(db, batch_id))
            else "done"
        )
        batch.finished_at = now_ts()
        batch.settings = {**(batch.settings or {}), "progress": {
            **(batch.settings or {}).get("progress", {}), "stage": batch.status}}
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Claim job %s stopped unexpectedly", batch_id)
        # Preserve confirmed results and pending work. Unknown upstream writes
        # require manual reconciliation rather than an automatic duplicate copy.
        try:
            batch = batch_service.get(db, batch_id)
            if batch.status == "running":
                rows = list(batch.results or [])
                for item in batch_service.items_of(db, batch_id):
                    if item.status == "running":
                        item.status = "failed"
                        item.message = "任务中断，入箱结果未知，请先到采集箱核对"
                        rows.append({"detailId": item.detail_id, "status": "failed",
                                     "message": item.message, "at": now_ts()})
                batch.results = rows
                batch.current_index = len(rows)
                batch.status = "failed"
                batch.errors = [*(batch.errors or []), "任务中断，未处理商品仍为待处理"]
                batch.finished_at = now_ts()
                batch.updated_at = now_ts()
                db.commit()
        except Exception:
            db.rollback()
            logger.exception("Could not finalize interrupted claim job %s", batch_id)
    finally:
        db.close()
