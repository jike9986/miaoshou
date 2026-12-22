"""Persistent run records for the collect-box automation screen."""
from __future__ import annotations

import logging
import secrets
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy.orm import Session

from core import errors
from core.utils import now_ts
from models.account import Account
from models.automation_run import AutomationRun, AutomationRunItem
from models.image_job import ImageJob
from models.operator import Operator
from models.product import Product
from models.publish_log import PublishLog
from services import account_service, operator_service, warehouse_service

logger = logging.getLogger("aohuang.automation_run")

PROCESS_STATUSES = {"queued", "running", "succeeded", "failed", "needs_review"}
PUBLISH_STATUSES = {"not_requested", "queued", "running", "succeeded", "failed", "needs_review"}
# `images.queued=true` 挂多久算僵尸残骸（2026-12-01）。
#
# 背景见 `_row_images_pending` 的 docstring：文本刚处理完、图片还没提交的
# 那一瞬间，数据长得跟「卡了 70 小时的残骸」一模一样，只能靠时间区分。
#
# 取 60 分钟：
#   · 正常中间态是秒~分钟级（提交图片任务是个本地操作 + 一次接口调用）
#   · 真在跑的任务有 jobs/submitted 痕迹，根本走不到这里
#   · 宁可设长一点 —— 误判放行会发脏图，误判拦住只是多等一会儿
STALE_IMAGE_MARKER_SECONDS = 60 * 60
# 整个 run 卡在 running 多久算「没人管了」，读取时自动 recover（2026-12-01）。
#
# 取 10 分钟：单件处理最慢也就几分钟；超过这个时长且没有任何件在跑，
# 必然是恢复链断了（部署重启、客户端崩溃、上游中断后没人收尾）。
# 比这更短会误伤「刚开始跑、第一件还没报状态」的正常任务。
STALE_RUN_SECONDS = 10 * 60


def recover_interrupted_runs_on_startup(db: Session) -> int:
    """服务重启时把所有卡在 running 状态的 item/run 标记为 failed。

    服务被 OOM-kill 或部署重启时，正在处理的 item 的 process_status 会永远停在
    'running'，前端收到后认为任务仍在进行，显示「正在恢复」且无法开始新任务。
    启动时一次性清理，让用户可以直接重试失败的件。

    同时把这些 item 关联的 Product.automation_images.queued 重置为 False，
    防止紧随其后的 _resume_stuck_image_jobs 看到 queued=True 而重新拉起
    图片线程 —— 那会导致用户重试时因线程持锁而报「正在处理中」。
    """
    import logging
    logger = logging.getLogger("aohuang.api")

    items = db.query(AutomationRunItem).filter(
        AutomationRunItem.process_status == "running"
    ).all()
    if not items:
        return 0

    run_ids: set[str] = set()
    product_ids: set[int] = set()
    for item in items:
        # ## 先核对商品实际状态，别急着判失败（2026-12-14）
        #
        # 负责人：「现在是全部失败，但是自动化结果里面二十个我看都处理好了
        # 都入仓库了到底是什么情况」「你不觉得很矛盾吗」。
        #
        # 矛盾是真的：主流程「保存商品 → 标成功」是两步，服务重启打断在
        # 两步之间，商品已经完好（status=ready、草稿核验一致），任务记录
        # 却停在 running → 一律标 failed。界面上 20/20 失败，仓库里 20 件
        # 全好好的 —— 两边都没错，错在恢复逻辑没看商品。
        #
        # 修法：重启恢复时先查商品。文字处理完成（textDone=True）且草稿
        # 核验一致（draft_verified_revision == revision）的，说明实际工作
        # 已经做完，只差「标成功」这一步 —— 直接恢复成 succeeded，
        # automation_result 由正常链路补上，用户看到的就是「全部成功」。
        # 真没做完的（商品不存在/核验不一致）才标 failed。
        product_id = item.product_id
        recovered = False
        if product_id:
            try:
                product = db.query(Product).filter(
                    Product.id == int(product_id)).one_or_none()
                if product is not None:
                    result = item.process_result if isinstance(
                        item.process_result, dict) else {}
                    text_done = result.get("textDone") is True
                    draft_ok = (
                        product.draft_verified_revision is not None
                        and product.draft_verified_revision == product.revision
                        and product.status in ("ready", "published")
                        and product.deleted_at is None)
                    if text_done and draft_ok:
                        item.process_status = "succeeded"
                        item.process_reason = ""
                        item.updated_at = now_ts()
                        run_ids.add(str(item.run_id))
                        recovered = True
            except Exception:  # noqa: BLE001 - 核对失败按原来的 failed 处理
                pass
        if not recovered:
            item.process_status = "failed"
            item.process_reason = "处理过程中断（服务重启），请重试这一件。"
            item.updated_at = now_ts()
            run_ids.add(str(item.run_id))
            if item.product_id:
                product_ids.add(int(item.product_id))

    # Also fix publish_status=running
    pub_items = db.query(AutomationRunItem).filter(
        AutomationRunItem.publish_status == "running"
    ).all()
    for item in pub_items:
        item.publish_status = "failed"
        item.publish_reason = "发布过程中断（服务重启），请重试发布。"
        item.updated_at = now_ts()
        run_ids.add(str(item.run_id))

    # 重置中断商品的图片排队状态：queued=True 的产品会被 _resume_stuck_image_jobs
    # 在启动末尾重新拉起图片线程，导致线程持锁、用户重试时报「正在处理中」。
    # 把这些产品的 automation_images.queued 置 False 来阻止恢复。
    if product_ids:
        prods = db.query(Product).filter(Product.id.in_(list(product_ids))).all()
        for prod in prods:
            ai = prod.automation_images
            if isinstance(ai, dict) and ai.get("queued") is True:
                prod.automation_images = {**ai, "queued": False, "completed": False}

    # Recompute run status for all affected runs
    for run_id in run_ids:
        run = db.query(AutomationRun).filter(AutomationRun.id == run_id).one_or_none()
        if run is not None:
            _recompute(run, _items(db, run_id))

    logger.info("启动恢复：重置 %d 件中断的自动化处理 item（清除 %d 件图片排队状态）",
                len(items), len(product_ids))
    return len(items)


def recover_abandoned_queued_items(db: Session) -> int:
    """把「永远等不到执行」的 queued 项收尾（2026-12-05）。

    ## 为什么需要

    `recover_interrupted_runs_on_startup` 只收拾 `running`，`queued` 没人管。

    而 queued 的执行者是**浏览器**：`AutomationPage` 的并发池从队列里取下一件
    逐件调 `/process`。只要页面刷新、浏览器关闭、或者前端判定超时停止，
    队列里剩下的项就永远停在 queued —— 数据库里没有别的东西会去跑它们。

    现场（2026-12-05 100 件批次 `arun_173ba63766635177d46aefae`）：
    批次界面显示 100/100 完成，实际库里有 6 件 queued，run 状态卡在 queued
    一直不结束。用户看到「完成」与「还有没处理的」并存，无从下手。

    ## 判据

    只收「批次本身已经不是 running」时还挂着的 queued —— 那说明执行者走了。
    批次还在 running 的话，queued 是**正常的等待队列**，绝不能动。

    标记为 needs_review（不是 failed）：这些商品从没被处理过，没有未知的
    上游副作用，标成「待复核」比「失败」更准确，用户点重试即可。
    """
    import logging
    logger = logging.getLogger("aohuang.api")

    runs = db.query(AutomationRun).filter(
        AutomationRun.status.in_(["done", "stopped", "failed", "queued"])).all()
    if not runs:
        return 0
    run_ids = [str(run.id) for run in runs]
    items = db.query(AutomationRunItem).filter(
        AutomationRunItem.run_id.in_(run_ids),
        AutomationRunItem.process_status == "queued").all()
    if not items:
        return 0

    touched: set[str] = set()
    for item in items:
        # ## 未开始处理的也算失败，不再用「待核对」（2026-12-15）
        #
        # 负责人反复强调：「只显示失败或者成功」「不要出现待核对，我是做全自动的」。
        # 这些条目从来没被处理过（执行端已退出），没有未知的上游副作用 ——
        # 按「成功/失败」两态口径就该记 failed，用户点重试即可。
        item.process_status = "failed"
        item.process_reason = "未开始处理（执行端已退出），请重试这一件。"
        item.updated_at = now_ts()
        touched.add(str(item.run_id))
    db.commit()

    for run_id in touched:
        run = db.query(AutomationRun).filter(AutomationRun.id == run_id).one_or_none()
        if run is not None:
            _recompute(run, _items(db, run_id))

    logger.info("收尾 %d 件未开始处理的自动化 item（执行端已退出）", len(items))
    return len(items)


def _teacher_or_admin(operator: Operator) -> bool:
    return operator_service.role_of(operator) in {
        operator_service.ROLE_ADMIN, operator_service.ROLE_TEACHER}


def _require_product_owner(db: Session, run: AutomationRun, product: Product) -> None:
    owner = operator_service.get(db, run.owner_operator_id)
    if (operator_service.role_of(owner) == operator_service.ROLE_MEMBER
            and product.operator_id != run.owner_operator_id):
        raise errors.AppError(
            errors.FORBIDDEN, "自动化运行只能使用本人处理的商品", status=403)


def _assert_account_access(db: Session, account: Account, operator: Operator) -> None:
    if not account_service.has_account_access(db, account.id, operator.id):
        raise errors.AppError(errors.FORBIDDEN, "无权访问其他学员的自动化运行", status=403)


def _recompute(run: AutomationRun, rows: list[AutomationRunItem]) -> None:
    process = [row.process_status for row in rows]
    publish = [row.publish_status for row in rows]
    images_queued = any(_row_images_pending(row) for row in rows)
    if "running" in process or "running" in publish or images_queued:
        run.status = "running"
        run.finished_at = None
    elif "queued" in process or "queued" in publish:
        run.status = "queued"
        run.finished_at = None
    elif "needs_review" in process or "needs_review" in publish:
        run.status = "needs_review"
        run.finished_at = now_ts()
    elif "failed" in process or "failed" in publish:
        run.status = "partial"
        run.finished_at = now_ts()
    else:
        run.status = "completed"
        run.finished_at = now_ts()
    run.updated_at = now_ts()


def _row_images_pending(row: AutomationRunItem, *, now: float | None = None,
                        images_override: Mapping[str, Any] | None = None) -> bool:
    """这一件的图片任务是否还在进行中（run 该保持 running）。

    ## 不能只看 `queued is True`（2026-12-01 修）

    现场那条卡了 70 小时的 run（`arun_22251fd67cd44becb023d6ca`）里，
    有一件的 `process_result["images"]` 是：

        {"queued": true, "completed": false,
         "requested": 0, "submitted": 0, "failed": 0, "jobs": []}

    图片任务**从来没提交过**，只是 queued 标记被留成了 true。
    `_recompute` 拿它判定「还在跑」→ run 永远 running → 前端永远
    「正在读取上次任务记录…」，点开始处理弹「正在恢复上次任务」。

    更根本的是 `recover()` 清的是 `product.automation_images`，
    这里读的是 `row.process_result["images"]` —— **两份数据**。
    product 那份早就 `queued=False, completed=True` 了，
    于是 recover 每轮判定「不用修」，_recompute 每轮说「还在跑」，死循环。

    ## 但「queued 且没有 jobs」本身是合法状态

    `test_queued_without_image_jobs_cannot_publish` 钉住的是：
    文本处理刚完成、图片还没提交的那一瞬间，run 必须保持 running，
    而且**不许发布**（草稿里还是中文原图，发出去就是脏图）。

    这跟上面那种僵尸残骸数据完全一样，只能靠**时间**区分：
    正常中间态只存在几秒到几分钟，僵尸残骸会挂几小时。

    所以：`queued=true` 且无提交痕迹时，只有超过
    `STALE_IMAGE_MARKER_SECONDS` 才判定为残骸。

    ## `images_override`（2026-12-14）

    默认读 `row.process_result["images"]` —— 那是**已经落库的**状态。
    但 `mark_process` 在**标成功之前**就要判断，此时 row 还是 running，
    传进来的 `images` 来自 product（更新、更真实）。

    传了 override 就跳过 `process_status == "succeeded"` 这个前提，
    直接按传入的 images 判断 —— 否则 mark_process 里永远返回 False，
    等于没检查。
    """
    override = images_override is not None
    if not override and row.process_status != "succeeded":
        return False
    result = row.process_result if isinstance(row.process_result, dict) else {}
    images = images_override if override else result.get("images")
    if not isinstance(images, Mapping):
        return False
    # override 模式下（mark_process 标成功前的检查）：
    # 只拦「图片确实还没跑完」的两种情况，别的一律放行 ——
    # 这里的职责是**别把没翻的图当成功**，不是重新实现整套状态机。
    #   ① queued=True：还在队列里
    #   ② completed=True 但一张都没提交过（submitted==0 且无 jobs）
    #      —— `completed` 只是默认值，没有提交痕迹就不是证据
    if override:
        if images.get("queued") is True:
            return True
        jobs = images.get("jobs")
        has_jobs = isinstance(jobs, (list, tuple)) and len(jobs) > 0
        submitted = images.get("submitted")
        has_submit = isinstance(submitted, int) and submitted > 0
        if images.get("completed") is True and not has_jobs and not has_submit:
            return True
        return False
    if not images.get("queued"):
        return False
    # 有实际提交痕迹 → 真的在跑，多点耐心
    jobs = images.get("jobs")
    if isinstance(jobs, (list, tuple)) and len(jobs) > 0:
        return True
    for key in ("submitted", "requested"):
        value = images.get(key)
        if isinstance(value, int) and value > 0:
            return True
    # 没有任何提交痕迹：可能只是「刚开始」，也可能是残骸 —— 看时间
    at = now if now is not None else now_ts()
    started = images.get("startedAt") or row.updated_at or 0
    try:
        started_f = float(started)
    except (TypeError, ValueError):
        started_f = 0.0
    if started_f <= 0:
        # 没有时间戳可用：保守当成还在跑（宁可多等，不要误判放行脏图）
        return True
    return (at - started_f) < STALE_IMAGE_MARKER_SECONDS


def _row_has_only_stale_image_marker(row: AutomationRunItem, *,
                                     now: float | None = None) -> bool:
    """这一件的 images.queued 是不是挂太久没动静的僵尸标记。

    跟 `_row_images_pending` 互为反面（时间维度）。
    """
    if not isinstance(row.process_result, dict):
        return False
    images = row.process_result.get("images")
    if not isinstance(images, Mapping) or not images.get("queued"):
        return False
    return not _row_images_pending(row, now=now)


def _items(db: Session, run_id: str) -> list[AutomationRunItem]:
    return (db.query(AutomationRunItem).filter(AutomationRunItem.run_id == run_id)
            .order_by(AutomationRunItem.id.asc()).all())


def serialize_item(row: AutomationRunItem) -> dict[str, Any]:
    return {
        "id": str(row.id), "key": row.key, "detailId": row.detail_id,
        "shopId": row.source_shop_id, "title": row.title,
        "processStatus": row.process_status, "processReason": row.process_reason or "",
        "productId": str(row.product_id) if row.product_id else None,
        "processResult": row.process_result if isinstance(row.process_result, dict) else {},
        "publishStatus": row.publish_status, "publishReason": row.publish_reason or "",
        "publishResult": row.publish_result if isinstance(row.publish_result, dict) else {},
        "updatedAt": row.updated_at,
    }


def serialize_run(run: AutomationRun, rows: list[AutomationRunItem]) -> dict[str, Any]:
    return {
        "id": run.id, "ownerOperatorId": str(run.owner_operator_id),
        "accountId": str(run.account_id), "shopId": run.shop_id,
        "status": run.status, "settings": run.settings or {},
        "createdAt": run.created_at, "updatedAt": run.updated_at,
        "finishedAt": run.finished_at, "items": [serialize_item(row) for row in rows],
    }


def create(db: Session, operator: Operator, *, account_id: Any, shop_id: Any,
           settings: Mapping[str, Any], items: Iterable[Mapping[str, Any]]) -> AutomationRun:
    account_text = str(account_id or "").strip()
    if not account_text.isdigit():
        raise errors.validation("accountId 必须是数字", field="accountId")
    account = db.query(Account).filter(Account.id == int(account_text)).one_or_none()
    if account is None:
        raise errors.not_found(f"账号 {account_text} 不存在", accountId=account_text)
    _assert_account_access(db, account, operator)
    shop_text = str(shop_id or "").strip()
    if not shop_text.isdigit():
        raise errors.validation("shopId 必须是数字", field="shopId")
    wants_publish = settings.get("publishEnabled") is True
    if wants_publish:
        if settings.get("textEnabled") is not True:
            raise errors.validation("开启正式发布前必须启用文字处理", field="settings")
        if settings.get("imagesEnabled") is not True:
            raise errors.validation("开启正式发布前必须启用图片处理", field="settings")
        template = settings.get("template")
        if (settings.get("priceTemplateEnabled") is not True
                or not isinstance(template, str) or not template.strip()):
            raise errors.validation("开启正式发布前必须启用并选择定价模板", field="settings")

    clean: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        detail_id = str(item.get("detailId") or "").strip()
        source_shop_id = str(item.get("shopId") or "").strip()
        key = str(item.get("key") or f"{detail_id}:{source_shop_id}").strip()
        if not detail_id.isdigit() or not source_shop_id.isdigit():
            raise errors.validation("商品 detailId 和 shopId 必须是数字", field="items")
        if key in seen:
            continue
        if len(key) > 80:
            raise errors.validation("商品 key 不能超过 80 个字符", field="items")
        seen.add(key)
        clean.append({"key": key, "detail_id": detail_id,
                      "shop_id": source_shop_id,
                      "title": str(item.get("title") or "")[:500]})
        if len(clean) > 200:
            raise errors.validation("一次最多运行 200 件商品", field="items")
    if not clean:
        raise errors.validation("请至少选择一件商品", field="items")

    run = AutomationRun(
        id=f"arun_{secrets.token_hex(12)}", owner_operator_id=operator.id,
        account_id=account.id, shop_id=shop_text, status="queued",
        settings={key: value for key, value in settings.items()
                  if key not in {"specificationConfirmations",
                                 "confirmUnverifiedSpecifications"}},
        created_at=now_ts(), updated_at=now_ts(),
    )
    db.add(run)
    db.flush()
    for item in clean:
        db.add(AutomationRunItem(
            run_id=run.id, key=item["key"], detail_id=item["detail_id"],
            source_shop_id=item["shop_id"], title=item["title"],
            process_status="queued", process_result={},
            publish_status="queued" if wants_publish else "not_requested",
            publish_result={}, created_at=now_ts(), updated_at=now_ts(),
        ))
    db.flush()
    return run


def get(db: Session, run_id: str, operator: Operator) -> AutomationRun:
    run = db.query(AutomationRun).filter(AutomationRun.id == str(run_id)).one_or_none()
    if run is None:
        raise errors.not_found(f"自动化运行 {run_id} 不存在", runId=str(run_id))
    if not _teacher_or_admin(operator):
        if run.owner_operator_id != operator.id:
            raise errors.AppError(errors.FORBIDDEN, "无权访问其他学员的自动化运行", status=403)
        if not account_service.has_account_access(db, run.account_id, operator.id):
            # Treat a revoked run like a missing one so the old owner cannot
            # use its identifier to confirm that another user's history exists.
            raise errors.not_found(f"自动化运行 {run_id} 不存在", runId=str(run_id))
    return _heal_if_stale(db, run) or run


def latest(db: Session, operator: Operator, *, account_id: Any,
           shop_id: Any = None) -> AutomationRun | None:
    text = str(account_id or "").strip()
    if not text.isdigit():
        raise errors.validation("accountId 必须是数字", field="accountId")
    account = db.query(Account).filter(Account.id == int(text)).one_or_none()
    if account is None:
        raise errors.not_found(f"账号 {text} 不存在", accountId=text)
    _assert_account_access(db, account, operator)
    query = db.query(AutomationRun).filter(AutomationRun.account_id == account.id)
    if shop_id not in (None, ""):
        query = query.filter(AutomationRun.shop_id == str(shop_id))
    if not _teacher_or_admin(operator):
        query = query.filter(AutomationRun.owner_operator_id == operator.id)
    run = query.order_by(
        AutomationRun.created_at.desc(), AutomationRun.id.desc()).first()
    return _heal_if_stale(db, run)


def _heal_if_stale(db: Session, run: AutomationRun | None) -> AutomationRun | None:
    """读取时顺手把「卡死的 running」修掉（2026-12-01）。

    ## 为什么必须放在读路径上

    负责人：「这个任务为什么还在还没修好」。

    原来只有前端在**页面挂载时**调一次 `POST /{run_id}/recover`。
    页面只要开着，或者用户切来切去没重新加载，就再没有任何东西去驱动
    恢复 —— 那条 11-28 的 run 因此卡了 70 小时，界面一直「正在恢复上次任务」。

    现在改成服务端自愈：任何一次读取（latest / get / list）发现
    「status=running 但已经很久没动静」就跑一次 recover。
    这样无论前端版本新旧、页面开多久，下次读取就自动归位。

    判据（两条都要满足，避免误伤正在跑的任务）：
      · 没有任何件处于 running / publish running / 真实图片排队中
      · updated_at 超过 STALE_RUN_SECONDS
    """
    if run is None or run.status != "running":
        return run
    now = now_ts()
    if (now - float(run.updated_at or 0)) < STALE_RUN_SECONDS:
        return run
    rows = _items(db, run.id)
    if any(row.process_status == "running" or row.publish_status == "running"
           for row in rows):
        return run
    if any(_row_images_pending(row, now=now) for row in rows):
        return run
    logger.warning("自动化任务 %s 卡在 running 已 %.0f 分钟，读取时自动恢复",
                   run.id, (now - float(run.updated_at or 0)) / 60)
    try:
        recover(db, run)
    except Exception:  # noqa: BLE001 - 自愈失败不能连累读取
        db.rollback()
        logger.warning("自动恢复任务 %s 失败", run.id, exc_info=True)
        return db.get(AutomationRun, run.id)
    return db.get(AutomationRun, run.id) or run


def list_runs(db: Session, operator: Operator, *, account_id: Any,
              shop_id: Any = None, limit: int = 30) -> list[dict[str, Any]]:
    """执行历史：按时间倒序列出这个人能看到的运行记录。

    只给「列表页」用，所以每一条都带汇总计数而不是逐项明细 —— 明细走
    get_full(run_id)。运营要的是「哪几批跑过、成了几件、挂了几件」，
    而不是一屏几百行 SKU。
    """
    text = str(account_id or "").strip()
    if not text.isdigit():
        raise errors.validation("accountId 必须是数字", field="accountId")
    account = db.query(Account).filter(Account.id == int(text)).one_or_none()
    if account is None:
        raise errors.not_found(f"账号 {text} 不存在", accountId=text)
    _assert_account_access(db, account, operator)
    query = db.query(AutomationRun).filter(AutomationRun.account_id == account.id)
    if shop_id not in (None, ""):
        query = query.filter(AutomationRun.shop_id == str(shop_id))
    if not _teacher_or_admin(operator):
        query = query.filter(AutomationRun.owner_operator_id == operator.id)
    rows = (query.order_by(AutomationRun.created_at.desc(), AutomationRun.id.desc())
            .limit(max(1, min(100, int(limit or 30)))).all())
    result: list[dict[str, Any]] = []
    for run in rows:
        items = _items(db, run.id)
        succeeded = sum(1 for row in items if row.process_status == "succeeded")
        failed = sum(1 for row in items if row.process_status == "failed")
        review = sum(1 for row in items if row.process_status == "needs_review"
                     or row.publish_status in ("needs_review", "failed"))
        settings = run.settings or {}
        # 逐件异常明细：只给「不是成功」的那些，带上详情号 / 标题 / 原因。
        # 负责人口径 2026-11-12：「要检查到底要检查什么，哪里有问题就写出来
        # 不要哪里有问题都不清楚」—— 之前列表只给「挂 2 件」这个数字，
        # 运营点开也看不到是哪两件、为什么挂，等于没有信息。
        issues: list[dict[str, Any]] = []
        for row in items:
            if row.process_status in ("succeeded", "queued", "running"):
                continue
            problem = row.process_reason or row.publish_reason or ""
            if not problem:
                # 状态是失败的但没记原因：别让界面留空，明确说「没记到原因」。
                problem = ("处理未完成，但没有记录具体原因；"
                           "请点开商品详情核对妙手草稿")
            issues.append({
                "detailId": str(row.detail_id or ""),
                "productId": str(row.product_id) if row.product_id else "",
                "title": str(getattr(row, "title", "") or "")[:80],
                "stage": "publish" if str(row.publish_status or "") in
                         ("failed", "needs_review") else "process",
                "status": str(row.process_status or ""),
                "reason": str(problem)[:400],
            })
        result.append({
            "id": run.id,
            "status": run.status,
            "issues": issues,
            "accountId": str(run.account_id),
            "shopId": run.shop_id,
            "createdAt": run.created_at,
            "finishedAt": run.finished_at,
            "total": len(items),
            "succeeded": succeeded,
            "failed": failed,
            "needsReview": review,
            "textEnabled": settings.get("textEnabled") is True,
            "imagesEnabled": settings.get("imagesEnabled") is True,
            "publishEnabled": settings.get("publishEnabled") is True,
            "language": settings.get("language") or "",
            "template": settings.get("template") or "",
        })
    return result




def delete_run(db: Session, run: AutomationRun) -> dict[str, Any]:
    """删掉一条执行历史（连带逐件明细）。

    负责人 2026-11-12：「还有能在这个历史加上×能够删除这个」。
    只清历史记录本身：已经入库的成品商品、妙手草稿都不动 ——
    运营删的是「这批跑过的痕迹」，不是撤回处理结果。
    运行中的批次不给删（线程还在写这张表）。
    """
    if run.status == "running":
        raise errors.AppError(
            "CONFLICT", "这批还在运行，不能删除；等跑完或先停止", status=409)
    run_id = run.id
    bill = (db.query(AutomationRunItem)
            .filter(AutomationRunItem.run_id == run_id)
            .delete(synchronize_session=False))
    db.delete(run)
    db.flush()
    return {"deleted": run_id, "items": int(bill or 0)}
def get_full(db: Session, run: AutomationRun) -> dict[str, Any]:
    return serialize_run(run, _items(db, run.id))


def recover(db: Session, run: AutomationRun) -> dict[str, Any]:
    for row in _items(db, run.id):
        product = db.get(Product, row.product_id) if row.product_id is not None else None
        images = product.automation_images if product is not None else None
        if (isinstance(images, dict) and images.get("queued") is True
                and images.get("startedAt", now_ts()) < now_ts() - 600):
            from core.locks import hold_for_session

            hold_for_session(db, [f"automation-image-result:{product.id}"])
            db.refresh(product)
            images = product.automation_images
            if (images.get("queued") is True
                    and images.get("startedAt", now_ts()) < now_ts() - 600):
                product.automation_images = {
                    **images, "queued": False, "completed": True, "failed": 1,
                    "reason": "图片处理已中断或超时，请核对已提交任务；未自动重新扣费提交",
                }
                product.draft_verified_revision = None
                complete_image_processing(db, product)
        # 中断一律记 failed，不再是 needs_review（负责人口径 2026-11-12：
        # 「这里显示的待核对不需要，要不就成功要不就失败，不要出现待核对，
        #   我是做全自动的」）。
        #
        # 「客户端在处理响应前中断」的真实成因是服务端重启（部署）或网络断，
        # 商品本身没问题 —— 标成待核对等于把「重跑一次就好」的事丢给人。
        # 记 failed 后运营直接重试即可，状态只有成功/失败两种。
        #
        # ## 但「还在跑」的不能判死（2026-12-15）
        #
        # 负责人：「为什么又失败了能不能行」。
        #
        # 现场：`arun_3820bce89a3e1f99872f87c7` 16:51:43 起了 5 件，
        # 16:54:29 前端调了一次 `POST /recover`，5 件全部被这行判成 failed
        #（「处理过程中断（服务重启或网络断开）」）—— **没有任何重启**，
        # 服务日志里那 5 件的上游请求还在正常返回。
        #
        # 触发路径：`AutomationPage` 的 useEffect 只要看到
        # `latestRunQuery.data.run.status === "running"` 且本地 `running`
        # 为 false（刷新页面 / 切页回来 / 重新挂载），就调 recover。
        # 而 recover 无条件把所有 running 判死 —— 于是**刷新一次页面
        # 就杀掉一批正在处理的商品**。
        #
        # 修法：只有「真的很久没动静」的 running 才判死。
        # 阈值用 STALE_RUN_SECONDS（10 分钟）—— 正常一件 3-5 分钟，
        # 没有被 touch 超过 10 分钟就是真卡住，这时候判失败才对。
        stale_before = now_ts() - STALE_RUN_SECONDS
        if (row.process_status == "running"
                and float(row.updated_at or row.created_at or 0) < stale_before):
            row.process_status = "failed"
            row.process_reason = "处理过程中断（服务重启或网络断开），请重试这一件。"
            row.updated_at = now_ts()
        if (row.publish_status == "running"
                and float(row.updated_at or row.created_at or 0) < stale_before):
            row.publish_status = "failed"
            row.publish_reason = "发布过程中断（服务重启或网络断开），请重试发布。"
            row.updated_at = now_ts()

        # 清掉 process_result 里没跑完的图片标记（2026-12-01 修）。
        #
        # 上面那段只清 `product.automation_images`，但 `_recompute` 读的是
        # `row.process_result["images"]` —— 两份数据。product 清干净了，
        # row 这份还留着 queued=True，于是 recover 每轮都判定「不用修」、
        # _recompute 每轮都说「还在跑」，run 永远出不来。
        #
        # 实测卡了 70 小时的那条 run 就是这种残骸：
        #   {"queued": true, "requested": 0, "submitted": 0, "jobs": []}
        # 图片任务根本没提交过，却把整个任务锁在 running。
        #
        # 这里把「挂超过 STALE_IMAGE_MARKER_SECONDS 且无提交痕迹」的残骸
        # 清成已完成。刚进队列（几秒~几分钟）的不动 —— 那是正常中间态，
        # 该保持 running 且**不许发布**（草稿里还是中文原图）。
        if _row_has_only_stale_image_marker(row):
            result = dict(row.process_result or {})
            images = dict(result.get("images") or {})
            images.update({"queued": False, "completed": True})
            result["images"] = images
            row.process_result = result
            row.updated_at = now_ts()
            logger.info(
                "recover 清理 item %s 的僵尸图片标记（queued 无提交痕迹且已超时）",
                row.id)
        elif row.process_status == "succeeded" and row.publish_status == "queued":
            process_result = row.process_result if isinstance(row.process_result, dict) else {}
            image_result = process_result.get("images")
            has_image_job = (db.query(ImageJob.id).filter(
                ImageJob.product_id == row.product_id,
            ).first() if row.product_id is not None else None)
            image_work_submitted = (
                run.settings.get("publishEnabled") is True
                and run.settings.get("imagesEnabled") is True
                and isinstance(image_result, Mapping)
                and (image_result.get("queued") is True
                     or (isinstance(image_result.get("submitted"), int)
                         and image_result["submitted"] > 0))
            )
            if image_work_submitted:
                row.publish_status = "needs_review"
                row.publish_reason = "图片处理尚需核对；请确认图片任务状态后再发布。"
                row.publish_result = (
                    {"resumeKind": "images_pending"}
                    if has_image_job is not None or images is not None else {}
                )
                row.updated_at = now_ts()
    _recompute(run, _items(db, run.id))
    db.commit()
    return get_full(db, run)


def start_item(db: Session, run: AutomationRun, item_id: Any) -> dict[str, Any]:
    row = db.query(AutomationRunItem).filter(
        AutomationRunItem.run_id == run.id,
        AutomationRunItem.id == int(item_id),
    ).one_or_none()
    if row is None:
        raise errors.not_found("自动化运行商品不存在", itemId=str(item_id))
    # needs_review 和 failed 都允许重新开始：这类商品上次处理结果不确定或已失败，
    # 客户端会把它加入「可复用」集合并重跑；server 侧必须同步允许这个转换。
    # 只有 running / succeeded 才真正拦，不让重复启动。
    changed = (db.query(AutomationRunItem).filter(
        AutomationRunItem.id == row.id,
        AutomationRunItem.process_status.in_(["queued", "needs_review", "failed"]),
    ).update({"process_status": "running", "process_reason": "",
              "updated_at": now_ts()}, synchronize_session="fetch"))
    if changed != 1:
        raise errors.AppError("CONFLICT", "该商品已开始或已有处理结果，不会重复启动",
                              status=409)
    # 重跑时同步把已终态的发布状态还原为 queued，让本次处理成功后可以正常进入发布流程。
    # 只还原「曾经因处理失败而被动设成终态」的状态（failed/needs_review）；
    # 还没开始（queued）和不需要（not_requested）不动。
    db.query(AutomationRunItem).filter(
        AutomationRunItem.id == row.id,
        AutomationRunItem.publish_status.in_(["failed", "needs_review"]),
    ).update({"publish_status": "queued", "publish_reason": "",
              "updated_at": now_ts()}, synchronize_session="fetch")
    run.status = "running"
    run.finished_at = None
    run.updated_at = now_ts()
    db.commit()
    return get_full(db, run)


def image_processing_result(product: Product) -> dict[str, Any] | None:
    state = product.automation_images
    if not isinstance(state, dict):
        return None
    return {key: value for key, value in state.items()
            if key not in {"generation", "revision", "startedAt"}}


def _require_images_complete(product: Product) -> None:
    images = image_processing_result(product)
    if images is not None and (images.get("completed") is not True
                               or images.get("failed", 0) != 0):
        raise errors.AppError(
            "CONFLICT", images.get("reason") or "图片仍在处理或尚未通过草稿核验，暂不能发布",
            status=409)


def complete_image_processing(db: Session, product: Product) -> None:
    """Bind the final image draft proof only to the run which queued this work."""
    images = image_processing_result(product)
    if images is None:
        return
    db.flush()  # updated_at must describe the exact payload and readback proof.
    # 查 succeeded / needs_review / **running**（2026-12-14 加 running）。
    #
    # running 是 12-14 改动引入的中间态：主流程标成功时发现图片还在跑，
    # 就把条目留成 running（「图片处理中，等待完成」）。图片线程跑完后
    # 必须把它捞起来恢复成 succeeded —— 否则 20 条永远卡在 running，
    # 界面却显示「已完成」，负责人问「为什么显示待核对」就是这一批。
    #
    # 只查 succeeded 会漏掉「图片线程上一轮把它标成 needs_review」的项：
    # 那次失败的图片最终跑成功了，但 process_status 永远停在 needs_review，
    # 于是成品仓库的自动化结果列表（要求 succeeded）一直看不到这件商品
    # （2026-11-11 实测：负责人问「都处理好了为什么成品仓库没有」）。
    rows = (db.query(AutomationRunItem, AutomationRun)
            .join(AutomationRun, AutomationRun.id == AutomationRunItem.run_id)
            .filter(AutomationRunItem.product_id == product.id,
                    AutomationRun.owner_operator_id == product.operator_id,
                    AutomationRunItem.process_status.in_(
                        ["succeeded", "needs_review", "running"])).all())
    for row, run in rows:
        previous = dict(row.process_result or {})
        if previous.get("_imageGeneration") != product.automation_images.get("generation"):
            continue
        previous["images"] = images
        # 判定「图片处理成功」= 翻译跑完 + 没有失败 + 本地核验版本一致。
        #
        # 最后一项（draft_verified_revision == revision）看着像内部记账，
        # 但它同时挡住了一个真实风险：图片写回后主流程又改过商品，
        # 此时草稿里的图和本地记录已经对不上，不能直接放行发布。
        # tests/test_automation_image_lifecycle 的 upstream-change 用例
        # 就是守这条，所以保留。
        #
        # 「处理完就待核对、要人点一下」的根因已经在上游修掉了：
        #   1. 图片线程不再因为「图片换 URL」误判草稿被改；
        #   2. 主流程写完会同步把 draft_verified_revision 推到 revision，
        #      两者正常情况下是一致的。
        verified = (images.get("completed") is True and images.get("failed", 0) == 0
                    and product.draft_verified_revision == product.revision)
        previous["draftVerified"] = verified
        if verified:
            previous["_serverVerification"] = {
                "productId": str(product.id), "productUpdatedAt": product.updated_at,
                "productRevision": product.revision,
            }
            # 上一轮因图片问题被标成 needs_review、或者被 12-14 改动留成
            # running（「图片处理中，等待完成」）的，核验通过后必须恢复
            # succeeded：否则成品仓库的「自动化结果」列表永远过滤掉它
            # （那个列表要求 process_status == succeeded）。
            if row.process_status in ("needs_review", "running"):
                row.process_status = "succeeded"
                row.process_reason = ""
        else:
            previous.pop("_serverVerification", None)
            # 核验没过只有两种真实情况需要区分（2026-11-28）：
            #
            #   a) 图片任务根本没跑完（进程重启/超时打断）—— 重跑一次就好，
            #      这是 **failed**，运营直接重试。原来记 needs_review，界面挂着
            #      「待核对」等人点，负责人明确反对：「这里显示的待核对不需要，
            #      要不就成功要不就失败，不要出现待核对，我是做全自动的」。
            #      实测 15 件全是 `图片处理已中断或超时` 且 `requested=0`
            #      （一张都没提交出去），全被我重启服务打断 —— 商品本身没问题。
            #
            #   b) 图片真跑完了但有失败张数 / 本地核验版本对不上 —— 这才是
            #      真正需要人看一眼的，保留 needs_review。
            interrupted = (images.get("requested") == 0
                           and images.get("reason")
                           and "中断或超时" in str(images.get("reason")))
            if interrupted:
                # 记 failed（运营直接重试），但**照样挡住发布**：
                # 这批一张图都没提交，草稿里的图还是中文原图，发出去就是脏图。
                # `publish_status` 留 needs_review 只作为内部闸门，界面主状态
                # 是「失败」—— 负责人要的是「要不就成功要不就失败」。
                row.process_status = "failed"
                row.process_reason = str(images.get("reason") or "图片处理被中断，请重试这一件")[:2000]
            else:
                row.process_status = "needs_review"
                row.process_reason = str(images.get("reason") or "图片处理未通过核验")[:2000]
        row.process_result = previous
        if (run.settings.get("publishEnabled") is True
                and row.publish_status in {"queued", "needs_review"}):
            row.publish_status = "needs_review"
            row.publish_reason = ("图片已完成，请核对后继续发布" if verified
                                  else row.process_reason)
            row.publish_result = {"resumeKind": "images_pending"} if verified else {}
        row.updated_at = now_ts()
        _recompute(run, _items(db, run.id))


def finish_process(db: Session, run: AutomationRun, item_id: Any, *, status: str,
                   reason: str = "", product_id: Any = None,
                   result: Mapping[str, Any] | None = None) -> dict[str, Any]:
    if status not in {"succeeded", "failed", "needs_review"}:
        raise errors.validation("处理结果状态无效", field="status")
    row = _get_item(db, run, item_id)
    if row.process_status not in {"running", "needs_review"}:
        raise errors.AppError("CONFLICT", "该商品不处于可记录处理结果的状态",
                              status=409)
    product_pk = None
    if product_id not in (None, ""):
        text = str(product_id)
        if not text.isdigit():
            raise errors.validation("productId 必须是数字", field="productId")
        product_pk = int(text)
    server_verification: dict[str, Any] | None = None
    images = None
    if status == "succeeded":
        if product_pk is None:
            raise errors.AppError(
                "CONFLICT", "处理成功必须关联已保存并核验的商品", status=409)
        from core.locks import hold_for_session

        hold_for_session(db, [f"automation-image-result:{product_pk}"])
        # ## 已入仓商品也要认（2026-12-16）
        #
        # 原来这里写死了 `Product.automation_result.is_(True)`。商品一旦被
        # 「加入成品仓库」（automation_result=False），重试这一件时
        # `save_from_collect_box` 不会把它改回 True（见 warehouse_service
        # 里 `if automation_result and (existing is None or existing.automation_result)`），
        # 于是这里查不到商品 → 抛 409「商品没有与当前版本匹配的妙手草稿读回核验」
        # → 前端把「已收到处理响应后的报错」记成 needs_review → 界面出现「待核对」。
        # 现场 12-16 的 4 件（3611899492 / 3611899451 / 3611899382 / 3611899359）就是这样。
        #
        # 身份由 account_id + detail_id + shop_id 锁定；automation_result 只是
        # 「这件商品在哪个仓库区」的标记，不能拿来当「是不是这件商品」的判据。
        product = db.query(Product).populate_existing().filter(
            Product.id == product_pk,
            Product.account_id == run.account_id,
            Product.detail_id == row.detail_id,
            Product.shop_id == row.source_shop_id,
        ).one_or_none()
        images = image_processing_result(product) if product is not None else None
        # ## 「图片一张没提交」也必须算未完成（2026-12-14）
        #
        # 负责人：「为什么图片都没翻译就成功了，很多图片都没翻译为什么就显示成功了」。
        #
        # 实测同批 20 件里的 3 件（product 1036/1037/1038）：
        #   1036: queued=false, completed=true, submitted=5, ImageJob 3 个 ready → 真翻了
        #   1037: queued=true,  completed=false, submitted=0, ImageJob 0 个      → 一张没提交
        #   1038: queued=false, completed=true,  submitted=0, ImageJob 0 个      → 一张没提交
        #
        # 后两件 `process_status` 都是 succeeded，界面算进「已完成 19/20」，
        # 但草稿里还是中文原图 —— 用户看图就能发现。
        #
        # 根因：原来只把 `queued=True` 当「还在处理」。1038 那种
        # `queued=false, completed=true, submitted=0` 是**图片线程还没真正
        # 提交任务**时的中间态，`completed` 只是默认值，不是证据。
        #
        # 修法：直接复用 `_row_images_pending` 的判定 —— 它已经把
        # 「queued 但无提交痕迹」按时间分成「正常中间态」和「僵尸残骸」，
        # 是这套状态机里唯一权威的判断。这里再写一份必然跑偏。
        pending_images = _row_images_pending(
            row, now=now_ts(), images_override=images)
        failed_images = images is not None and images.get("failed", 0) != 0
        # 图片处理进行中（queued=True）或已完成/失败（queued=False 但 automation_images 存在）
        # 时，draft_verified_revision 可能还未由后台线程写回 —— 后台线程负责最终核验，
        # 此处只要商品存在、时间戳合理即可。只在纯文字路径（imagesEnabled=False 或商品
        # 根本没有 automation_images）时才严格要求 draft_verified_revision 已匹配。
        images_in_progress = images is not None  # 任何图片任务都算「图片流程进行中」
        if (product is None or product.updated_at < row.updated_at
                or (not pending_images and not failed_images and not images_in_progress
                    and (product.draft_verified_revision is None
                    or product.draft_verified_revision != product.revision))):
            raise errors.AppError(
                "CONFLICT", "商品没有与当前版本匹配的妙手草稿读回核验", status=409)
        _require_product_owner(db, run, product)
        if images is not None and images.get("failed", 0) != 0:
            status = "needs_review"
            reason = str(images.get("reason") or "图片处理未通过核验")
        if (images is None and run.settings.get("publishEnabled") is True
                and run.settings.get("imagesEnabled") is True
                and (not isinstance(result, Mapping)
                     or not isinstance(result.get("images"), Mapping)
                     or result["images"].get("failed") != 0)):
            raise errors.AppError(
                "CONFLICT", "发布前需确认图片处理无失败", status=409)
        server_verification = None if pending_images or status != "succeeded" else {
            "productId": str(product.id),
            "productUpdatedAt": product.updated_at,
            "productRevision": product.revision,
        }
        # ## 图片没跑完就不许标 succeeded（2026-12-14）
        #
        # 原来 `pending_images` 只用来决定 `server_verification` 是否为 None，
        # `row.process_status` 照样被写成 succeeded —— 于是「图片还在队列」
        # 和「图片一张没提交」都被算成「已完成」。
        #
        # 负责人看到的「识别中·已完成 19/20 件」，其中 3 件草稿里还是中文原图。
        # 这是**假成功**：用户以为处理完了，实际发出去是没翻译的图。
        #
        # 处理方式：**保持 running**，不标 succeeded 也不标 needs_review。
        #
        # 为什么不是 needs_review：那是「需要人看一眼」的终态，会让人以为
        # 出了问题。图片只是还在跑，`_recompute` 会维持 run 为 running，
        # 等图片线程跑完由 `complete_image_processing` 恢复成 succeeded。
        # `test_queued_without_image_jobs_cannot_publish` 钉的就是这条：
        # 图片待处理时 run 必须是 running（既不能算完成，也不能算待核对）。
        if pending_images and status == "succeeded":
            status = "running"
            reason = "图片处理中，等待完成"
    row.process_status = status
    row.process_reason = str(reason or "")[:2000]
    row.product_id = product_pk
    row.process_result = {
        key: value for key, value in (result or {}).items()
        if key not in {"_serverVerification", "_imageGeneration", "saved", "draftVerified"}
    }
    if images is not None:
        row.process_result["images"] = images
        row.process_result["_imageGeneration"] = product.automation_images.get("generation")
    if status == "succeeded":
        row.process_result.update({"saved": True, "draftVerified": server_verification is not None})
    if server_verification is not None:
        row.process_result["_serverVerification"] = server_verification
    if row.publish_status == "queued" and status in {"failed", "needs_review"}:
        row.publish_status = status
        row.publish_reason = (
            "商品处理失败，未进入发布。" if status == "failed"
            else "商品处理状态待核对，暂不发布。"
        )
    row.updated_at = now_ts()
    _recompute(run, _items(db, run.id))
    db.commit()
    return get_full(db, run)


def _confirm_automation_specifications(
        db: Session, run: AutomationRun, product: Product,
        confirmed_product_id: Any, confirmed_revision: Any) -> None:
    quality_status, reasons = warehouse_service._quality_review_summary(product)
    if quality_status == "verified":
        return
    product_id = str(product.id)
    revision = int(product.revision or 0)
    if (str(confirmed_product_id or "") == product_id
            and type(confirmed_revision) is int
            and confirmed_revision == revision):
        settings = dict(run.settings or {})
        confirmations = settings.get("specificationConfirmations")
        confirmations = dict(confirmations) if isinstance(confirmations, dict) else {}
        confirmations[product_id] = revision
        settings["specificationConfirmations"] = confirmations
        settings.pop("confirmUnverifiedSpecifications", None)
        run.settings = settings
        return
    raise errors.AppError(
        "QUALITY_REVIEW_REQUIRED",
        "商品重量或包裹尺寸尚未由老师按当前版本核验；明确确认后才能自动发布",
        status=409,
        details={"items": [{"warehouseId": product_id, "revision": revision,
                             "reasons": reasons}],
                 "field": "confirmedProductId,confirmedRevision",
                 "confirmationStale": confirmed_product_id is not None
                 or confirmed_revision is not None},
    )


def start_publish(db: Session, run: AutomationRun, item_id: Any, *,
                  confirmed_product_id: Any = None,
                  confirmed_revision: Any = None) -> dict[str, Any]:
    row = _get_item(db, run, item_id)
    if row.process_status != "succeeded" or row.product_id is None:
        raise errors.AppError("CONFLICT", "商品处理完成后才能发布", status=409)
    process_result = row.process_result if isinstance(row.process_result, dict) else {}
    server_verification = process_result.get("_serverVerification")
    if (run.settings.get("publishEnabled") is not True
            or process_result.get("saved") is not True
            or process_result.get("draftVerified") is not True
            or not isinstance(server_verification, dict)
            or server_verification.get("productId") != str(row.product_id)):
        raise errors.AppError(
            "CONFLICT", "商品草稿未通过保存与读回核验，不能发布", status=409)
    # 同 finish_process：已加入成品仓库（automation_result=False）的商品同样要认，
    # 否则「处理完 → 入仓 → 再发布」这条链路会 409。身份由 product_id + account_id
    # 锁定，automation_result 只是仓库区标记。
    product = db.query(Product).filter(
        Product.id == row.product_id,
        Product.account_id == run.account_id,
    ).one_or_none()
    if product is not None:
        _require_images_complete(product)
    if (product is None
            or product.updated_at != server_verification.get("productUpdatedAt")
            or product.revision != server_verification.get("productRevision")
            or product.draft_verified_revision != product.revision):
        raise errors.AppError(
            "CONFLICT", "商品自处理核验后发生变化，请重新处理并核对", status=409)
    _require_product_owner(db, run, product)
    _confirm_automation_specifications(
        db, run, product, confirmed_product_id, confirmed_revision)
    if run.settings.get("imagesEnabled") is True:
        unfinished_query = db.query(ImageJob.id).filter(
            ImageJob.product_id == product.id,
            ImageJob.status != "ready",
        )
        if product.automation_images is not None:
            unfinished_query = unfinished_query.filter(ImageJob.id.in_(
                [job["id"] for job in product.automation_images.get("jobs", [])
                 if job.get("id")]))
        unfinished_images = unfinished_query.first()
        if unfinished_images:
            raise errors.AppError(
                "CONFLICT", "图片翻译任务尚未全部完成，请完成并核对后再发布", status=409)
    changed = (db.query(AutomationRunItem).filter(
        AutomationRunItem.id == row.id,
        AutomationRunItem.publish_status == "queued",
    ).update({"publish_status": "running", "publish_reason": "",
              "updated_at": now_ts()}, synchronize_session="fetch"))
    if changed != 1:
        raise errors.AppError("CONFLICT", "该商品发布已开始或已有结果，不会重复启动",
                              status=409)
    run.status = "running"
    run.finished_at = None
    run.updated_at = now_ts()
    db.commit()
    return get_full(db, run)


def finish_publish(db: Session, run: AutomationRun, item_id: Any, *, status: str,
                    reason: str = "", result: Mapping[str, Any] | None = None) -> dict[str, Any]:
    if status not in {"succeeded", "failed", "needs_review"}:
        raise errors.validation("发布结果状态无效", field="status")
    if status == "succeeded":
        raise errors.AppError(
            "CONFLICT", "发布成功状态只能由妙手发布回执确认", status=409)
    row = _get_item(db, run, item_id)
    if row.publish_status not in {"running", "needs_review"} and not (
        row.publish_status == "queued" and status == "needs_review"
    ):
        raise errors.AppError("CONFLICT", "该商品不处于可记录发布结果的状态",
                              status=409)
    previous_status = row.publish_status
    previous_result = row.publish_result if isinstance(row.publish_result, dict) else {}
    row.publish_status = status
    row.publish_reason = str(reason or "")[:2000]
    row.publish_result = dict(result or {})
    # A server-bound publish identity survives a missing response and cannot be
    # replaced by the client's subsequently reported (possibly empty) result.
    if previous_result.get("publishLogId"):
        for key in ("publishLogId", "batchId"):
            row.publish_result[key] = previous_result.get(key)
    process_result = row.process_result if isinstance(row.process_result, dict) else {}
    image_result = process_result.get("images")
    has_image_job = (db.query(ImageJob.id).filter(
        ImageJob.product_id == row.product_id,
    ).first() if row.product_id is not None else None)
    if (previous_status == "queued" and status == "needs_review"
            and row.process_status == "succeeded"
            and run.settings.get("publishEnabled") is True
            and run.settings.get("imagesEnabled") is True
            and isinstance(image_result, Mapping)
            and isinstance(image_result.get("submitted"), int)
            and image_result["submitted"] > 0
            and has_image_job is not None):
        row.publish_result["resumeKind"] = "images_pending"
    product = db.get(Product, row.product_id) if row.product_id is not None else None
    images = image_processing_result(product) if product is not None else None
    if (status == "needs_review" and previous_status in {"queued", "needs_review"}
            and row.process_status == "succeeded"
            and run.settings.get("publishEnabled") is True
            and run.settings.get("imagesEnabled") is True
            and images is not None and images.get("failed", 0) == 0):
        row.publish_result["resumeKind"] = "images_pending"
    row.updated_at = now_ts()
    _recompute(run, _items(db, run.id))
    db.commit()
    return get_full(db, run)


def resume_publish_after_images(db: Session, run: AutomationRun,
                                item_id: Any, *,
                                confirmed_product_id: Any = None,
                                confirmed_revision: Any = None) -> dict[str, Any]:
    row = _get_item(db, run, item_id)
    result = row.publish_result if isinstance(row.publish_result, dict) else {}
    if (row.publish_status != "needs_review"
            or result.get("resumeKind") != "images_pending"
            or row.process_status != "succeeded"
            or row.product_id is None
            or run.settings.get("publishEnabled") is not True
            or run.settings.get("imagesEnabled") is not True):
        raise errors.AppError("CONFLICT", "该商品不符合图片完成后的续发条件", status=409)

    process_result = row.process_result if isinstance(row.process_result, dict) else {}
    server_verification = process_result.get("_serverVerification")
    # 同 finish_process / start_publish：已加入成品仓库的商品也要认。
    product = db.query(Product).filter(
        Product.id == row.product_id,
        Product.account_id == run.account_id,
    ).one_or_none()
    if product is not None:
        _require_images_complete(product)
    if (product is None
            or not isinstance(server_verification, dict)
            or server_verification.get("productId") != str(product.id)
            or product.updated_at != server_verification.get("productUpdatedAt")
            or product.revision != server_verification.get("productRevision")
            or product.draft_verified_revision != product.revision):
        raise errors.AppError("CONFLICT", "商品草稿已变化或核验已失效，请重新核对", status=409)
    _require_product_owner(db, run, product)

    _confirm_automation_specifications(
        db, run, product, confirmed_product_id, confirmed_revision)

    unfinished_query = db.query(ImageJob.id).filter(
        ImageJob.product_id == product.id,
        ImageJob.status != "ready",
    )
    if product.automation_images is not None:
        unfinished_query = unfinished_query.filter(ImageJob.id.in_(
            [job["id"] for job in product.automation_images.get("jobs", []) if job.get("id")]))
    unfinished_images = unfinished_query.first()
    if unfinished_images:
        raise errors.AppError("CONFLICT", "图片翻译任务尚未全部完成", status=409)

    changed = (db.query(AutomationRunItem).filter(
        AutomationRunItem.id == row.id,
        AutomationRunItem.publish_status == "needs_review",
    ).update({
        "publish_status": "running",
        "publish_reason": "",
        "publish_result": {"resumeKind": "images_ready"},
        "updated_at": now_ts(),
    }, synchronize_session="fetch"))
    if changed != 1:
        raise errors.AppError("CONFLICT", "该商品发布已开始或已有结果，不会重复续发", status=409)
    run.status = "running"
    run.finished_at = None
    run.updated_at = now_ts()
    db.commit()
    return get_full(db, run)


def retry_publish(db: Session, run: AutomationRun, item_id: Any) -> dict[str, Any]:
    row = _get_item(db, run, item_id)
    result = row.publish_result if isinstance(row.publish_result, dict) else {}
    log_id = result.get("publishLogId")
    platform_status = result.get("platformStatus")
    if (row.process_status != "succeeded" or row.publish_status != "failed"
            or platform_status not in {"fail", "cancel"}
            or not str(log_id or "").isdigit()):
        raise errors.AppError(
            "CONFLICT", "只有妙手回执确认失败或取消的商品才可以重试", status=409)

    log = db.query(PublishLog).filter(
        PublishLog.id == int(log_id),
        PublishLog.account_id == run.account_id,
        PublishLog.product_id == row.product_id,
        PublishLog.shop_id == run.shop_id,
        PublishLog.batch_id == str(result.get("batchId") or ""),
        PublishLog.status.in_(("fail", "cancel")),
    ).one_or_none()
    if (log is None or log.status != platform_status
            or (log.operator_id is not None and log.operator_id != run.owner_operator_id)):
        raise errors.AppError(
            "CONFLICT", "发布失败记录已变化或无法匹配，请刷新发布记录后再试", status=409)

    row.publish_status = "queued"
    row.publish_reason = ""
    row.publish_result = {
        "retryOfBatchId": log.batch_id,
        "retryOfPublishLogId": str(log.id),
    }
    row.updated_at = now_ts()
    _recompute(run, _items(db, run.id))
    db.commit()
    return get_full(db, run)


def reconcile_publish_log(db: Session, log: PublishLog) -> bool:
    """Copy a final publish receipt to the automation item that submitted it."""
    if log.status not in {"success", "fail", "cancel"} or not log.batch_id:
        return False
    query = (db.query(AutomationRunItem)
             .join(AutomationRun, AutomationRun.id == AutomationRunItem.run_id)
             .filter(AutomationRun.account_id == log.account_id,
                     AutomationRun.shop_id == log.shop_id,
                     AutomationRunItem.product_id == log.product_id,
                     AutomationRunItem.publish_status.in_(("running", "needs_review", "failed"))))
    if log.operator_id is not None:
        query = query.filter(AutomationRun.owner_operator_id == log.operator_id)
    matched = []
    identity = log.detail if isinstance(log.detail, dict) else {}
    for item in query.all():
        result = item.publish_result if isinstance(item.publish_result, dict) else {}
        if result.get("batchId") != log.batch_id:
            continue
        if identity.get("automationRunItemId"):
            if (str(item.id) != str(identity["automationRunItemId"])
                    or item.run_id != identity.get("automationRunId")
                    or str(result.get("publishLogId")) != str(log.id)):
                continue
        elif item.publish_status != "needs_review":
            # Legacy records without a server-bound identity remain conservative.
            continue
        if result.get("publishLogId") not in (None, str(log.id)):
            continue
        matched.append(item)
    if len(matched) != 1:
        return False

    item = matched[0]
    item.publish_status = "succeeded" if log.status == "success" else "failed"
    item.publish_reason = str(log.reason or "")[:2000]
    item.publish_result = {
        **(item.publish_result if isinstance(item.publish_result, dict) else {}),
        "publishLogId": str(log.id),
        "platformStatus": log.status,
        "platformItemId": log.platform_item_id,
    }
    item.updated_at = now_ts()
    run = db.query(AutomationRun).filter(AutomationRun.id == item.run_id).one()
    _recompute(run, _items(db, run.id))
    return True


def _get_item(db: Session, run: AutomationRun, item_id: Any) -> AutomationRunItem:
    try:
        ident = int(str(item_id))
    except (TypeError, ValueError):
        raise errors.not_found("自动化运行商品不存在", itemId=str(item_id)) from None
    row = db.query(AutomationRunItem).filter(
        AutomationRunItem.run_id == run.id, AutomationRunItem.id == ident,
    ).one_or_none()
    if row is None:
        raise errors.not_found("自动化运行商品不存在", itemId=str(item_id))
    return row
