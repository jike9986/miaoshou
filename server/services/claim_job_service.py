"""Persist each claim before calling the upstream service."""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any

from sqlalchemy.orm import Session

from core import errors
from core.locks import hold_for_session
from core.utils import new_batch_id, now_ts
from db.session import SessionLocal
from models.automation_run import AutomationRun, AutomationRunItem
from models.account import Account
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

# 同一妙手账号（app_key）的排队参数（2026-12-07）。
#
# 妙手的限流是按 app_key 算的，同一 key 起两个任务只会互相抢配额、
# 把对方打成 504。所以同一 account 必须串行：后到的任务排队等前一个结束。
#
# 步长 5 秒（比 BUSY 的 10 秒快，因为这是「等上一个任务跑完」的常态等待，
# 用户盯着界面看）；上限 2 小时 —— 一个 600 件的任务按 7 秒/件要 70 分钟，
# 排队超过 2 小时说明前面那个卡住了，那时候报出来比无限等更好。
ACCOUNT_QUEUE_STEP_SECONDS = 5
ACCOUNT_QUEUE_MAX_SECONDS = 2 * 60 * 60


# ---------------------------------------------------------------------------
# 「暂停」（2026-12-15 负责人：成品仓库认领到采集箱加入一个暂停功能）
#
# 认领是**进程内后台线程**在跑（uvicorn 单 worker + BackgroundTasks）。
# 所以暂停只能是协作式的：接口把标志置上，线程在自己的循环里看到就
# 写完当前这件收手。已写完的结果照常落库，没动过的留在 pending ——
# 这和「中断」不同，不是失败。
#
# 续跑走现成的「继续未完成」：continue_job 会捡 pending/running/failed，
# 并按 BatchItem.carrier_id 复用上一轮建出来的空壳载体，不会多建草稿。
#
# 标志放进程内存而不是 settings 列，是因为 run() 会频繁用自己会话里
# 的 batch 对象整体覆盖 settings —— 存库里会被下一次进度写入冲掉。
# 进程重启后线程本身就没了，那时由 recover_interrupted_on_startup 收尾。
# ---------------------------------------------------------------------------
_PAUSE_LOCK = threading.Lock()
_PAUSE_EVENTS: dict[str, threading.Event] = {}


def pause_event(batch_id: str) -> threading.Event:
    """取（或新建）某个批次的暂停标志。run() 与 request_pause() 共用同一个。"""
    with _PAUSE_LOCK:
        event = _PAUSE_EVENTS.get(batch_id)
        if event is None:
            event = threading.Event()
            _PAUSE_EVENTS[batch_id] = event
        return event


def request_pause(batch_id: str) -> None:
    pause_event(batch_id).set()


def clear_pause(batch_id: str) -> None:
    with _PAUSE_LOCK:
        event = _PAUSE_EVENTS.pop(batch_id, None)
    if event is not None:
        event.clear()


def pause_job(db: Session, batch_id: str, account_id: int,
              operator: Operator | None = None) -> Batch:
    """「暂停」一个正在跑（或排队中）的认领任务。

    真正的收尾由后台线程自己写 —— 它才知道当前这件写完没有。
    这里只置标志 + 把进度阶段改成 pausing，让界面立刻有反馈。
    """
    batch = get(db, batch_id, account_id, operator)
    if (batch.settings or {}).get("kind") != KIND:
        raise errors.validation("只有认领任务可以暂停", field="batchId")
    if batch.status not in {"pending", "running"}:
        raise errors.validation("这个任务已经结束，不需要暂停", field="batchId")
    request_pause(batch_id)
    batch.settings = {**(batch.settings or {}), "progress": {
        **((batch.settings or {}).get("progress") or {}),
        "stage": "pausing"}}
    batch.updated_at = now_ts()
    db.flush()
    return batch


def _is_permanent_error(exc: BaseException) -> bool:
    """是不是「重试一百次也一样」的永久错误（2026-12-08）。

    认两类：
      · `details.permanent` —— carrier_service 判定过的授权/凭据类错误
      · `details.accountReauth` —— 「账号得重新授权」这个老标记

    为什么要在批次层单独判：永久错误落在 `_is_upstream_transient` 之外，
    但它也不该走后面的「整块失败 → 继续下一块」。账号没授权时后面每一块
    都会以同样的方式失败，跑完 500 件只是把 500 条一样的错误刷进结果表。
    """
    if not isinstance(exc, errors.AppError):
        return False
    details = getattr(exc, "details", None) or {}
    if not isinstance(details, dict):
        return False
    return bool(details.get("permanent") or details.get("accountReauth"))


def _permanent_error_record(exc: BaseException) -> dict[str, Any]:
    """把永久错误整理成**界面能直接显示**的一条记录（2026-12-08）。

    负责人：「这种各种各样的报错都要显示出来，这种没绑1688的也显示出来啊」。

    原来授权类错误只落在 `BatchItem.message` 里 —— 要点「查看明细」才看得到，
    卡片上一句都没有。现在统一成一条结构化记录，写进 `Batch.errors`，
    界面上直接显示 `message`，并据 `needAuth` / `action` 给出可执行指引。

    字段约定（前端按这几个键读，别改名）：
      · kind     —— 固定 `permanent`，与逐件失败区分
      · code     —— 上游错误码（未授权时可能是 `fail`）
      · message  —— 人话结论，直接上屏
      · action   —— 该做什么（「去妙手后台授权 阿里1688 采集源」）
      · needAuth —— true 表示必须重新授权，重试无用
      · channel  —— 缺授权的采集渠道（认出来的话）
      · at       —— 时间戳，同一批次可能先后出现不同原因
    """
    details = getattr(exc, "details", None) or {}
    message = str(getattr(exc, "message", "") or exc or "").strip()
    upstream = str(details.get("upstream") or "") if isinstance(details, dict) else ""
    code = ""
    match = re.search(r"\[([^\]]+)\]", upstream or message)
    if match:
        code = match.group(1)
    # 采集渠道：妙手原文形如「未授权【阿里1688】，请先授权」。
    channel = ""
    text = f"{message} {upstream}"
    for marker, name in (("阿里1688", "阿里1688"), ("1688", "阿里1688"),
                         ("淘宝", "淘宝/天猫"), ("天猫", "淘宝/天猫"),
                         ("拼多多", "拼多多"), ("抖店", "抖店"), ("TikTok", "TikTok")):
        if marker in text:
            channel = name
            break
    action = ""
    if isinstance(details, dict) and str(details.get("action") or "").strip():
        action = str(details["action"]).strip()
    elif channel:
        action = f"用这个妙手账号登录妙手后台，授权/绑定「{channel}」采集源，然后重新认领。"
    else:
        action = "到妙手后台确认该账号的采集源授权与应用状态，处理完再重新认领。"
    return {"kind": "permanent",
            "code": code or "authorization",
            "message": message or "妙手拒绝了该账号的授权",
            "action": action,
            "channel": channel,
            "needAuth": True,
            "upstream": upstream[:300],
            "at": now_ts()}


def _ensure_failure_reason(db: Session, batch: Batch, batch_id: str) -> None:
    """有失败件却没有可读原因时，补一条批次级记录（2026-12-08）。

    负责人：「这种各种各样的报错都要显示出来，这种没绑1688的也显示出来啊」。

    现实是原因的来源很散：有的在 `BatchItem.message`，有的在 `Batch.errors`，
    有的只进了日志。卡片上要能直接看到「为什么失败」，所以这里做一次兜底：

      · 已经有 kind=permanent 的授权类记录 → 不动（那条最具体）
      · 否则把第一件失败件的 message 提上来，没有就用一条通用兜底

    只追加不覆盖：已有的逐件原因不动，`errors` 里允许多条形如 `{kind: ...}`。
    """
    try:
        items = batch_service.items_of(db, batch_id)
    except Exception:  # noqa: BLE001 - 收尾逻辑不能反过来把批次搞崩
        return
    failed = [item for item in items if item.status == "failed"]
    if not failed:
        return
    errors_log = list(batch.errors or [])
    has_permanent = any(isinstance(row, dict) and row.get("kind") == "permanent"
                        for row in errors_log)
    has_reason = any(isinstance(row, dict) and str(row.get("kind") or "") == "failure"
                     for row in errors_log)
    if has_permanent or has_reason:
        return
    sample = next((str(item.message or "").strip() for item in failed
                   if str(item.message or "").strip()), "")
    if not sample:
        sample = "认领失败，妙手没有给出单件原因；请展开明细或到采集箱核对。"
    errors_log.append({"kind": "failure",
                       "code": "claim_failed",
                       "message": sample[:500],
                       "failedCount": len(failed),
                       "action": "展开明细看每一件的原因；同一原因反复出现时，"
                                 "按提示去妙手后台处理后重新认领。",
                       "needAuth": False,
                       "at": now_ts()})
    batch.errors = errors_log


def _is_busy_conflict(exc: BaseException) -> bool:
    """是不是「商品正被另一个任务占用」的互斥冲突（2026-12-04）。

    只认 `CONFLICT_BUSY`。这个码专门表示「等一会儿就能成」，
    与真正的参数错、上游错区分开（见 core/errors.py 里两个码的注释）。
    上游错误绝不能当成 BUSY 去等 —— 等多久上游也不会好。
    """
    return (isinstance(exc, errors.AppError)
            and str(getattr(exc, "code", "") or "") == errors.CONFLICT_BUSY)


# 上游瞬时故障的退避秒数（2026-12-07）。
#
# ## 为什么必须重试
#
# 负责人：「超时应该是暂停啊怎么可能是失败」「1 件超时那就等啊，不超时继续啊」。
#
# 现场事故（12-07 15:17~15:41，账号 21 任秀俊）：
#
#     15:28:56  妙手接口失败：下游服务响应超时  → 批次 50 件全部失败
#     15:41:00  同上                            → 批次 200 件全部失败
#
# 而当天「下游服务响应超时」在日志里**总共只出现 2 次**。2 次瞬时 504
# 报废了 250 件商品，全部要人工重跑 —— 这是纯损失。
#
# 妙手的 `下游服务响应超时` 是网关等后端超时，属于**瞬时**故障：
# 隔几秒重试往往就好了。这种错误必须重试，不能直接判死。
#
# 退避 2 / 4 / 8 秒，三次累计 14 秒 —— 足够熬过妙手侧的瞬时抖动，
# 又不至于让用户觉得卡住。三次都失败才按真实失败处理。
UPSTREAM_RETRY_BACKOFF = (2.0, 4.0, 8.0)


def _is_upstream_transient(exc: BaseException) -> bool:
    """是不是「等一会儿重试大概率能好」的上游瞬时故障。

    认三种：
      · `UPSTREAM_TIMEOUT`    —— 504 / 网关超时（本事故的主角）
      · `UPSTREAM_RATE_LIMIT` —— 被打限流，等一会儿就好
      · `UPSTREAM_ERROR` 且消息里带「超时 / timeout / 502 / 504」
                             —— map_upstream_error 对 unreachable 也归这个码，
                                但那种是连不上，重试也有意义（网络会恢复）

    不认的：参数错、权限错、商品不存在 —— 那些重试多少次都一样。
    """
    if not isinstance(exc, errors.AppError):
        return False
    code = str(getattr(exc, "code", "") or "")
    if code in (errors.UPSTREAM_TIMEOUT, errors.UPSTREAM_RATE_LIMIT):
        return True
    if code == errors.UPSTREAM_ERROR:
        text = str(getattr(exc, "message", "") or exc).casefold()
        return any(word in text for word in
                   ("超时", "timeout", "timed out", "502", "503", "504",
                    "unreachable", "连不上", "响应超时",
                    # 2026-12-24：妙手开放平台在认领请求中途把连接断了，
                    # httpx 抛 RemoteProtocolError，消息是
                    # 「请求妙手接口失败：RemoteProtocolError」。
                    # 原来这里不认它 → 不重试 → 整块记「结果未知」→ 整批停下
                    # （负责人截图：郝君君 GHJ&shop 400/784，成功 399 失败 1）。
                    # claim_to_shop 是幂等的（已绑定的载体再调一次返回 data=null），
                    # 退避重试同一块是安全的。
                    "remoteprotocol", "readerror", "connecterror", "connection",
                    "断开", "连接被重置", "协议错误"))
    return False

COPY_BATCH_SIZE = 100


def create(db: Session, body: dict[str, Any], account_id: int, operator_id: int | None) -> Batch:
    if body.get("confirm") is not True:
        raise errors.validation("请确认认领", field="confirm")
    if not str(body.get("shopId") or "").strip():
        raise errors.validation("请选择目标店铺", field="shopId")
    # ## 只做本地校验，不联网（2026-12-11）
    #
    # 负责人：「怎么可能多一秒，这种东西明明是可以别的处理显示出来就可以，
    # 为什么还要加一秒」。
    #
    # 对。认领本身已经够慢（7 秒/件），再在提交路径上同步拉一次店铺列表
    # 是纯浪费 —— 而且**用户看到店铺下拉框的那一刻**才是需要最新的时刻，
    # 提交时才发现列表变了已经没有意义。
    #
    # 所以刷新放在展示路径（前端打开店铺选择器时异步回源，见
    # `web/src/features/stores.ts` 的 refreshShops），这里只做本地校验：
    # 用已经同步好的缓存判断 shopId 是否属于该账号，不产生任何上游请求。
    from services import account_service as _accounts

    account = db.get(Account, account_id)
    if account is not None:
        # 缓存为空（新账号/测试环境）时放行，避免把正常认领拦死
        known_shops = _accounts.cached_shops(account)
        if known_shops and not any(
                str(row.get("shopId")) == str(body["shopId"]) for row in known_shops):
            raise errors.validation(
                f"店铺 {body['shopId']} 不在账号「{account.name}」下，"
                "请重新选择店铺", field="shopId")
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


def _mark_item_carrier(item: "BatchItem", detail_id: int) -> None:
    """把上游刚建出来的载体 ID 记到这行上（2026-12-11）。

    ## 为什么必须落库（负责人原话）

    「批次里面如果成功覆盖的就会打上标记，而失败和没有开始覆盖的都没有，
    下次继续恢复任务的时候就会把前面失败的和没有做完的全部弄完，
    其次没有建出来的载体还是接着弄懂吗，我要的以后也没问题懂吗」

    现场事故：607 件跑成 397 成功，采集箱却有 500 条。差额 103 条是
    「建出来了但没覆盖成功」的空壳载体 —— 之前批次表不存载体 ID，
    续跑时无从得知哪些已经建好，只能全部重建，越跑采集箱越脏。

    空壳载体本身是可以覆盖的（它天生就是拿来覆盖的），
    所以记下来之后续跑直接复用，不再重复建。
    """
    if item is None:
        return
    item.carrier_id = int(detail_id)
    item.carrier_stage = "built"


def _item_carrier_candidates(db: Any, batch_id: str) -> dict[int, list[int]]:
    """续跑时取出「已经有载体」的商品：{成品序号: [载体ID, ...]}。

    返回的 key 是成品在 `source_items` 里的下标，值是那一件可复用的载体 ID
    列表（一般只有 1 个；多出来的历史残留也一并交出去，让覆盖逻辑自己挑）。
    """
    from models.batch import BatchItem as _Item

    rows = (db.query(_Item)
            .filter(_Item.batch_id == batch_id, _Item.carrier_id.isnot(None))
            .all())
    out: dict[int, list[int]] = {}
    for row in rows:
        if row.carrier_id:
            out.setdefault(int(row.carrier_id), [])
    return out


def _mark_items_covered(db: Any, item_ids: list[int], succeeded: set, chunk: list) -> None:
    """把「已覆盖成功」的商品标成 carrier_stage="covered"（2026-12-11）。

    `succeeded` 里装的是成功那几件的标识（warehouseId），与 `item_ids`
    按下标一一对应。标记失败只记日志，不影响主流程 —— 记账不该拖垮认领。

    **不能在这里 commit / rollback**：调用方刚拿到的 `succeeded` 还要用来
    判定 unknown outcome，而 `db.rollback()` 会把同一事务里刚写下的
    BatchItem 状态（matched / stop 标志）一起回滚掉，表现为「上游已经
    报超时了，下一块却还在继续跑」。只 flush，让调用方统一提交。
    """
    from models.batch import BatchItem as _Item

    if not item_ids or not succeeded:
        return
    try:
        for offset, raw in enumerate(chunk):
            if offset >= len(item_ids):
                break
            key = str(raw.get("warehouseId") or raw.get("id") or "")
            if key not in succeeded and offset not in succeeded:
                continue
            row = db.get(_Item, item_ids[offset])
            if row is not None:
                row.carrier_stage = "covered"
        db.flush()
    except Exception:  # noqa: BLE001 - 记账失败不能拖垮主流程
        logger.warning("标记覆盖状态失败 items=%s", item_ids, exc_info=True)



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
    # ## 续跑口径（2026-12-11 按负责人要求重写）
    #
    # 负责人原话：「批次里面如果成功覆盖的就会打上标记，而失败和没有开始
    # 覆盖的都没有，下次继续恢复任务的时候就会把前面失败的和没有做完的
    # 全部弄完，其次没有建出来的载体还是接着弄懂吗，我要的以后也没问题懂吗」
    #
    # 旧口径只捡 `pending`，`failed` 一律不碰 —— 理由是「结果未知可能已建出
    # 草稿，重跑会重复」。但结果是：那 3 件永远卡住，用户得手工去采集箱认。
    #
    # 新口径：`pending` 和 `failed` 都续跑，但要区分「载体建出来了没有」：
    #   · 已建出载体（carrier_id 有值）→ 续跑时**直接复用那个草稿**重新覆盖，
    #     不重建 → 不会多出重复草稿，所以重跑是安全的
    #   · 没建出载体 → 正常建，跟第一次一样
    #
    # 这样「结果未知」不再需要用户去采集箱逐条核对：载体 ID 就是核对结果。
    resumable = [item for item in items
                 if item.status in {"pending", "running", "failed"}]
    pending_ids = [str(item.detail_id) for item in resumable]
    if not pending_ids:
        raise errors.validation(
            "没有可继续的商品：全部都已经成功了", field="batchId")
    # 复用清单交给新批次：{detailId: carrierId}。
    # 用 detail_id 做 key（而不是下标），因为新批次的 items 顺序可能不同。
    reuse = {str(item.detail_id): int(item.carrier_id)
             for item in resumable if item.carrier_id}
    body = {
        "confirm": True,
        "claimOnly": True,
        "shopId": source.shop_id,
        "items": [{"warehouseId": value} for value in pending_ids],
        # 已建好的载体交给发布链路复用（见 carrier_service 的 reuse_carriers）
        "reuseCarriers": reuse,
    }
    created = create(db, body, account_id, source.operator_id)
    if reuse:
        # 新批次的行也要带上载体 ID，否则再中断一次又丢了
        by_detail = {str(item.detail_id): item
                     for item in batch_service.items_of(db, created.id)}
        for detail, carrier in reuse.items():
            row = by_detail.get(detail)
            if row is not None:
                row.carrier_id = carrier
                row.carrier_stage = "built"
        db.commit()
    return created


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
            if not reason:
                return succeeded, messages, False
            if warehouse_id in succeeded:
                return succeeded, messages, False
            # ## 单件「结果未知」不再掐断整批（2026-12-26）
            #
            # 负责人：「每次一认领多的就会错误，能不能不要报错一次认领完」。
            #
            # 旧口径：任何一条 `certain=False`（或 stage=collect_box_verify 之类）
            # 的失败 → 整块判「结果未知」→ `unknown_outcome_stop` → 剩下几百件
            # 停在 pending，界面上就是「部分失败 700/784 · 失败 4」。
            #
            # 现场（clm_7e3eb01f401a，784 件）：妙手抖了 60 秒，恰好 4 件在抖动
            # 窗口里写 → 这 4 件 uncertain → 剩下 84 件没跑。
            #
            # 「未知」的本意是「别把这一件再提交一次，可能已经建出草稿」。
            # 那个顾虑只对**这一件**成立，而且 2026-12-11 起 carrier_id 已经
            # 逐件落库（carrier_service → carrier_created 事件 → BatchItem），
            # 续跑会复用同一个草稿，不会再建一份重复的。所以：
            #   · 能定位到具体商品（warehouseId / sourceIndex）的失败 → 记在
            #     那一件上（文案加「结果未知，请先核对采集箱」前缀），**整批继续跑**；
            #   · 定位不到（多条缺失只给一句聚合错误、身份对不上、claimed 缺失）
            #     → 仍然整块未知、整批停（那才是真的说不清）。
            uncertain = (failure.get("certain") is False
                         or stage in {"collect_box_verify",
                                      "claim_result_unknown", "upstream_unknown"}
                         or any(marker in reason for marker in (
                             "结果未知", "尚未确认", "勿重复操作", "先检查采集箱")))
            if warehouse_id:
                if warehouse_id not in missing:
                    return succeeded, messages, False
                message = reason[:500]
                if uncertain:
                    message = f"结果未知，请先核对采集箱：{message}"[:500]
                if warehouse_id in messages and messages[warehouse_id] != message:
                    return succeeded, messages, False
                messages[warehouse_id] = message
            else:
                has_unmapped_failure = True
        elif not str(failure or "").strip():
            return succeeded, messages, False
        else:
            has_unmapped_failure = True

    if missing == messages.keys():
        return succeeded, messages, not has_unmapped_failure

    if not has_failure_identity and len(missing) == 1 and len(failures) == 1:
        # Older responses omitted per-item identity. A single missing product
        # and a single explicit failure still have an unambiguous mapping.
        only = failures[0]
        legacy_reasons = [
            str(value.get("reason") or value.get("message") or value.get("error") or "").strip()
            if isinstance(value, dict) else str(value or "").strip()
            for value in failures
        ]
        legacy_reasons = [reason for reason in legacy_reasons if reason]
        if legacy_reasons:
            message = legacy_reasons[0][:500]
            # 唯一缺失 + 唯一失败 = 明确映射到那一件（2026-12-26）：即便这条是
            # 「不确定」的（collect_box_verify / certain=False），也只算这一件
            # 失败，整批继续跑 —— 同 `_claim_chunk_outcome` 上面那段说明。
            uncertain = isinstance(only, dict) and (
                only.get("certain") is False
                or str(only.get("stage") or "").strip().lower() in {
                    "collect_box_verify", "claim_result_unknown", "upstream_unknown"}
                or any(marker in message for marker in (
                    "结果未知", "尚未确认", "勿重复操作", "先检查采集箱")))
            if uncertain:
                message = f"结果未知，请先核对采集箱：{message}"[:500]
            return succeeded, {next(iter(missing)): message}, True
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
    from core.constants import SITE_NAMES
    from models.account import Account
    from models.shop import Shop

    accounts = {str(row.id): (row.name or "") for row in db.query(Account).all()}
    # (account_id, 妙手shop_id) → 店铺名。同一个妙手店铺 id 可能挂在
    # 不同账号下（不同代理商），所以必须带 account_id 一起做键。
    #
    # 2026-12-26：顺手把国家也带上。负责人：「从成品仓库认领到采集箱上面
    # 批次上面的店铺名字后面加上对应的国家」—— 同一账号下往往挂好几个站点
    # 的店铺（C xyj shop 是马来西亚、另一个是泰国），只写店铺名分不清发到哪。
    #
    # 国家名统一用 `SITE_NAMES`（马来西亚 / 越南 …）：妙手 `siteName` 字段
    # 给的是简称「马来」，和下拉框里显示的「马来西亚」对不上。
    shops = {(str(row.account_id), str(row.shop_id)):
             (row.name or "",
              SITE_NAMES.get(str(row.site or "").upper(), "") or (row.site_name or ""))
             for row in db.query(Shop).all()}
    for item in items:
        account_id = str(item.get("accountId") or "")
        item["accountName"] = accounts.get(account_id, "")
        names: list[str] = []
        sites: dict[str, str] = {}
        for raw in str(item.get("shopId") or "").split(","):
            shop_id = raw.strip()
            if not shop_id:
                continue
            name, country = shops.get((account_id, shop_id), ("", ""))
            names.append(name or shop_id)
            if country and shop_id:
                sites[shop_id] = country
        item["shopNames"] = names
        item["shopSiteNames"] = sites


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
    # 暂停标志必须和 request_pause() 拿到同一个对象：先注册再往下跑。
    pause_flag = pause_event(batch_id)
    try:
        batch = batch_service.get(db, batch_id)
        if (batch.settings or {}).get("kind") != KIND:
            return
        # ## 同一个 key 同一时刻只跑一个任务（2026-12-07）
        #
        # 负责人：「只要 key 正在进行任务，后面同一个 key 的任务就只能等
        # 前一个任务结束才能进行」「后面的同一个 key 的任务要显示排队中」。
        #
        # 现场事故：账号 21（任秀俊）在 15:17:27 和 15:17:43 前后脚起了
        # 两个批次（50 件 + 200 件），两条线程同时打同一个 app_key。
        # 妙手对单个 key 有 QPS 配额，自己跟自己抢 → 触发
        # 「下游服务响应超时」（504）→ 两个批次共 250 件全部失败。
        #
        # 同一 key 串行是唯一正确的做法：妙手的限流是按 app_key 算的，
        # 同一 key 内部再怎么并行也不会更快，只会互相打死。
        #
        # 实现：拿一个按账号维度的会话级排他锁。拿不到就**等在队列里**
        # （不是失败），并把阶段写成 queued_wait 让界面显示「排队中」。
        # 前一个任务结束（事务提交/回滚）时锁自动释放，后一个立刻进。
        account_lock = f"claim-job-account:{batch.account_id}"
        wait_started = time.monotonic()
        queued_notified = False
        while True:
            if pause_flag.is_set():
                # 还在排队（status 还是 pending）就被暂停：直接收尾，不拿账号锁。
                db.rollback()
                db.expire_all()
                waiting = batch_service.get(db, batch_id)
                if waiting.status in {"pending", "running"}:
                    waiting.status = "paused"
                    waiting.finished_at = now_ts()
                    waiting.updated_at = now_ts()
                    waiting.settings = {**(waiting.settings or {}), "progress": {
                        **((waiting.settings or {}).get("progress") or {}),
                        "stage": "paused"}}
                    db.commit()
                logger.info("Claim job %s 在排队阶段被暂停", batch_id)
                return
            try:
                # ## `blocking=False` 是必需的，不是可选优化（2026-12-07 事故）
                #
                # `hold_for_session` 默认 `blocking=True`，底层是
                # `threading.Lock.acquire(blocking=True)` —— 它会**无限期阻塞**
                # 在拿锁那一步，**不会抛 CONFLICT_BUSY**。
                #
                # 第一版这里漏传了 `blocking=False`，后果：
                #   1. 下面 `except ... CONFLICT_BUSY` 那段是死代码，永远不执行；
                #   2. 第二个任务线程卡在 acquire() 里，而它**已经开着数据库事务**
                #      （`db` 会话已签出连接）→ 连接被这条线程一直占住；
                #   3. 一个 200 件的认领要跑 20 分钟，这 20 分钟里那条连接
                #      一直是 `idle in transaction`；
                #   4. 排队的批次一多，连接池（20+30=50）被占干 →
                #      所有 API 都在等连接、30 秒后超时 → **整站看起来卡死**。
                #
                # 这与今天下午那次「settings 行锁 1179 秒」是同一类故障：
                # 锁的存活时间不该由上游响应时间决定，更不能把连接一起钉住。
                #
                # 传 `blocking=False` 后：抢不到立刻抛 CONFLICT_BUSY →
                # 走下面的 rollback + sleep 重试，睡眠期间**不占连接**。
                hold_for_session(db, [account_lock], blocking=False)
                break
            except errors.AppError as exc:
                if str(getattr(exc, "code", "") or "") != errors.CONFLICT_BUSY:
                    raise
                waited = time.monotonic() - wait_started
                if waited > ACCOUNT_QUEUE_MAX_SECONDS:
                    raise errors.busy(
                        f"同一妙手账号已有任务在运行超过 {int(waited)} 秒，"
                        f"本任务排队超时，请稍后重试",
                        batchId=batch_id) from None
                if not queued_notified:
                    logger.info("Claim job %s 排在账号 %s 已有任务之后（排队中）",
                                batch_id, batch.account_id)
                    queued_notified = True
                db.rollback()
                db.expire_all()
                batch = batch_service.get(db, batch_id)
                batch.settings = {**(batch.settings or {}), "progress": {
                    **((batch.settings or {}).get("progress") or {}),
                    "stage": "queued_wait",
                    "waitSeconds": int(waited),
                    "reason": "同一妙手账号已有任务在运行，排队等待"}}
                batch.updated_at = now_ts()
                db.commit()
                time.sleep(ACCOUNT_QUEUE_STEP_SECONDS)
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
        # 续跑复用清单：{warehouseId: 载体ID}（2026-12-11）
        reuse_map: dict[str, int] = {
            str(k): int(v)
            for k, v in (body.get("reuseCarriers") or {}).items() if v}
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
        # 用户点了「暂停」（2026-12-15）：这一轮收手，批次标成 paused。
        paused_stop = False
        # 上游瞬时故障的重试计数（2026-12-07）。每块独立计数：
        # 一块成功后归零，下一块重新拥有完整的 3 次重试机会。
        upstream_retries = 0
        while start < len(source_items):
            if pause_flag.is_set():
                # 还没开下一块就被暂停：直接收手，后面的件留在 pending
                paused_stop = True
                break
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
                # ## 载体 ID 落库（2026-12-11）
                #
                # `carrier_created` 事件带着「这一件的载体建出来了」这个事实。
                # 以前只把它记进 progress（给界面看的临时状态），批次表里
                # 什么都不留 —— 于是覆盖失败/中断之后，谁都不知道那件商品
                # 其实已经有草稿了，续跑只能重建，采集箱越堆越多（500 条）。
                #
                # 现在把载体 ID 直接写到对应的 BatchItem 上：
                #   · carrier_id    = 上游草稿 ID
                #   · carrier_stage = "built"（已建出，还没覆盖）
                # 覆盖成功后再改成 "covered"（见下面的 succeeded 处理）。
                # 续跑时 `continue_job` 读它 → `publish` → `collect_and_fill_carriers`
                # 直接复用，不再复制。
                if event.get("stage") == "carrier_created":
                    try:
                        index = int(event.get("sourceIndex") or 0)
                        carrier = int(event.get("detailId") or 0)
                        # ## 下标必须换算成「整批」口径（2026-12-26 修）
                        #
                        # `sourceIndex` 是**本组**的下标（0..99），而 `item_ids`
                        # 是整批的行 ID 列表。原来直接 `item_ids[index]`：
                        #   · 第 0 组（start=0）碰巧对得上 → 一切正常；
                        #   · 第 1 组往后（start=100/200/…）全部写到**前一组**的
                        #     行上，后 90% 的商品 carrier_id 永远是空的。
                        #
                        # 线上证据（clm_7e3eb01f401a，784 件）：第 0–99 行
                        # carrier_id 齐全，第 100 行往后全是 `stage=covered`
                        # 但 `carrier_id=None`。后果是续跑复用清单（continue_job
                        # 读 carrier_id）漏掉 90% 的商品 → 重建草稿、采集箱越跑越脏。
                        #
                        # 改成本组切片后再按下标取：`chunk_ids` 与 `chunk` 一一对应。
                        item_id = chunk_ids[index] if 0 <= index < len(chunk_ids) else None
                        if item_id and carrier:
                            row = db.get(BatchItem, item_id)
                            if row is not None:
                                _mark_item_carrier(row, carrier)
                                # 只 flush 不 commit：commit 会放掉发布锁，
                                # 而且会把调用方正在用的会话状态打断。
                                db.flush()
                    except Exception:  # noqa: BLE001 - 记账失败不能拖垮主流程
                        logger.warning("记录载体 ID 失败 batch=%s event=%s",
                                       batch_id, event, exc_info=True)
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
                                             "copies", "sourceIndex", "deferred",
                                             # 2026-12-08：永久错误（未授权采集源）要能
                                             # 在进度里被前端读到，否则「没绑1688」只在
                                             # 日志里出现，界面上什么都没有。
                                             "permanent", "needAuth", "action",
                                             "channel", "shopIndex", "shopTotal"}})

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
            # 本块跑着跑着被用户暂停了（2026-12-15）：没写完的件留在 pending
            paused_chunk = False
            # 上游明确回「结果未知」才需要真正停下（与「这块失败」不同）。
            unknown_outcome_stop = False
            # 命中永久错误（账号未授权采集源 / 应用被禁用）：整批停止并单独记账。
            permanent_error = False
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
                    _category_trees=category_trees,
                    _reuse_carriers=reuse_map,
                    _should_pause=pause_flag.is_set)
                paused_chunk = bool(isinstance(result, dict) and result.get("paused"))
                succeeded, failure_messages, known_outcome = _claim_chunk_outcome(
                    result, chunk)
                if paused_chunk:
                    # 暂停：没写到的那部分不是「结果未知」，别按失败记账
                    known_outcome = True
                # 覆盖成功的标成 covered（2026-12-11）：与 carrier_stage="built"
                # 一起构成「这件走到哪一步了」的完整状态。
                #   built   = 载体建出来了，还没覆盖成功 → 续跑复用它的载体
                #   covered = 已覆盖成功 → 续跑完全跳过
                _mark_items_covered(db, item_ids[start:start + len(chunk)], succeeded, chunk)
                if not known_outcome:
                    stop_after_chunk = True
                    unknown_outcome_stop = True
                    logger.warning(
                        "Claim job %s batch at %s returned an unknown outcome",
                        batch_id, start)
                db.commit()
                upstream_retries = 0   # 本块成功，退避计数归零
            except Exception as exc:  # upstream outcome can be unknown; never retry automatically
                db.rollback()
                succeeded = set()
                failure_messages = {}
                paused_chunk = False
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
                # ## 上游瞬时故障：退避重试同一块（2026-12-07）
                #
                # 负责人：「超时应该是暂停啊怎么可能是失败」「1 件超时那就等啊，
                # 不超时继续啊，报错是为什么」。
                #
                # 原实现：任何非 BUSY 异常都走下面 → 整块全标 failed + break。
                # 现场代价：12-07 那天妙手「下游服务响应超时」总共只出现 2 次，
                # 却让 250 件商品（50 + 200）全部失败，全部要人工重跑。
                #
                # 现在：504 / 限流 / 连不上 这类**瞬时**错误退避重试同一块，
                # 退避 2 / 4 / 8 秒。三次都失败才真的判失败。
                # 不推进 start，`continue` 回到同一个 start 重跑。
                if _is_upstream_transient(exc) and upstream_retries < len(UPSTREAM_RETRY_BACKOFF):
                    delay = UPSTREAM_RETRY_BACKOFF[upstream_retries]
                    upstream_retries += 1
                    logger.warning(
                        "Claim job %s 上游瞬时故障（第 %d/%d 次重试，%.0f 秒后）：%s",
                        batch_id, upstream_retries, len(UPSTREAM_RETRY_BACKOFF),
                        delay, exc)
                    db.expire_all()
                    batch = batch_service.get(db, batch_id)
                    batch.settings = {**(batch.settings or {}), "progress": {
                        **((batch.settings or {}).get("progress") or {}),
                        "stage": "retrying_upstream",
                        "retry": upstream_retries,
                        "retryDelay": delay,
                        "reason": str(getattr(exc, "message", "") or exc)[:160]}}
                    batch.updated_at = now_ts()
                    db.commit()
                    time.sleep(delay)
                    continue
                stop_after_chunk = True
                # ## 永久错误要**停下整条流水线**，不是只废这一块（2026-12-08）
                #
                # 现场：妙手账号 34（liuhaihua）没有授权「阿里1688」采集源，
                # `fetch_items` 每次都回「未授权【阿里1688】，请先授权」。
                # 原来这里只是 `stop_after_chunk = True` 然后继续下一块 ——
                # 后面每一块的每一件都会以同样的方式失败，白跑几百次上游调用，
                # 结果表里塞满一模一样的错误行。
                #
                # 这类错误的修复动作在**妙手后台**，跟商品数据无关：停下、把话
                # 说清楚（carrier_service 给的文案已经写明「去哪个后台授权哪个
                # 采集源」），让用户去授权，比继续跑有用。
                if _is_permanent_error(exc):
                    stop_after_chunk = True
                    unknown_outcome_stop = True
                    permanent_error = True
                    unknown_message = str(getattr(exc, "message", "") or exc)[:500]
                    # ★ 写进批次级 errors 和进度：这是**整个账号**的问题，
                    # 不属于任何一件商品，只在 BatchItem.message 里说等于没人看得见
                    # （2026-12-08 负责人：「这种各种各样的报错都要显示出来，
                    # 这种没绑1688的也显示出来啊」）。
                    permanent_detail = _permanent_error_record(exc)
                    batch = batch_service.get(db, batch_id)
                    errors_log = list(batch.errors or [])
                    if not any(isinstance(row, dict) and row.get("kind") == "permanent"
                               for row in errors_log):
                        errors_log.append(permanent_detail)
                    batch.errors = errors_log
                    batch.settings = {**(batch.settings or {}), "progress": {
                        **((batch.settings or {}).get("progress") or {}),
                        "stage": "blocked",
                        "permanent": True,
                        "needAuth": bool(permanent_detail.get("needAuth")),
                        "reason": permanent_detail["message"],
                        "action": permanent_detail.get("action", ""),
                        "fixedAt": ""}}
                    batch.updated_at = now_ts()
                    db.commit()
                    logger.warning("Claim job %s 命中永久错误，整批停止：%s",
                                   batch_id, unknown_message)
                else:
                    unknown_message = f"处理失败或结果未知，请先在采集箱核对：{exc}"[:500]

                logger.warning("Claim job %s batch at %s failed", batch_id, start, exc_info=True)
            db.expire_all()
            batch = batch_service.get(db, batch_id)
            rows = list(batch.results or [])
            settled = 0
            for item_id in chunk_ids:
                item = db.get(BatchItem, item_id)
                if paused_chunk and item.detail_id not in succeeded:
                    # 暂停（2026-12-15）：这一块里还没轮到的商品退回 pending ——
                    # 「继续未完成」会捡它，且它的 carrier_id 已经有值（续跑复用）。
                    item.status = "pending"
                    item.message = "已暂停，尚未处理"
                    item.attempt = max(0, int(item.attempt or 0) - 1)
                    continue
                item.status = "ok" if item.detail_id in succeeded else "failed"
                if item.status == "ok":
                    item.message = "认领成功"
                else:
                    item.message = (failure_messages.get(item.detail_id)
                                    or (unknown_message if stop_after_chunk
                                        else "认领失败，旧版回执未提供单件原因"))
                rows.append({"detailId": item.detail_id, "status": item.status,
                             "message": item.message, "at": now_ts()})
                settled += 1
            batch.current_index = start + (settled if paused_chunk else len(chunk))
            batch.results = rows
            batch.updated_at = now_ts()
            db.commit()
            # ## 一块失败不再中断整批（2026-12-07）
            #
            # 原来这里是：
            #     if stop_after_chunk:
            #         break
            # 于是一次上游超时 → 整块废 → **后面几百件一件都不跑**。
            # 现场：200 件的批次在第 0 块遇到一次 504，进度停在 100/200 就
            # 以 failed 收尾，剩下 100 件从未被处理。
            #
            # 「停止」的原意是防止在未知状态下重复提交造成重复草稿 ——
            # 那个顾虑只对**当前这块**成立（这块的上游结果确实未知）。
            # 后面的块完全没碰过上游，没有任何理由不跑。
            #
            # 现在：本块如实记失败（让用户知道要核对哪些），然后继续下一块。
            # 只有 `stop_after_chunk_unknown`（上游明确回「结果未知」）才真正
            # 停下 —— 那种情况继续跑也不会让结果更清楚。
            # 每块都要重置重试计数（2026-12-07）。
            #
            # 原来只在「本块成功」时归零。若某块 3 次重试后仍然失败，
            # 计数停在 3，后面每一块都会**一次重试都不做**直接判失败 ——
            # 一次持续的 504 会让整批后的所有块失去重试机会。
            upstream_retries = 0
            if paused_chunk:
                # 用户暂停（2026-12-15）：剩下的件留在 pending，不再往下跑
                paused_stop = True
                break
            if unknown_outcome_stop:
                break
            # 只有真正处理完一块才推进；BUSY 等待和上游重试走的是上面的
            # `continue`，不会执行到这里，所以同一块会被重跑。
            start += COPY_BATCH_SIZE
        if paused_stop:
            batch.status = "paused"
        else:
            batch.status = (
                "failed"
                if any(row.status == "failed" for row in batch_service.items_of(db, batch_id))
                else "done"
            )
        batch.finished_at = now_ts()
        batch.settings = {**(batch.settings or {}), "progress": {
            **(batch.settings or {}).get("progress", {}), "stage": batch.status}}
        if not paused_stop:
            # 失败件没有可读原因时补一条兜底，保证「有失败就一定有话可说」。
            # 负责人（2026-12-08）：「这种各种各样的报错都要显示出来」——
            # 界面上不能出现「失败 3 件」但一个字原因都没有的卡片。
            _ensure_failure_reason(db, batch, batch_id)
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
                # 结构化记录（2026-12-08）：原来写的是纯字符串，
                # 前端拿不到 kind / action，只能原样打印。
                batch.errors = [*(batch.errors or []), {
                    "kind": "interrupted", "code": "claim_interrupted",
                    "message": "任务中断，入箱结果未知，请先到采集箱核对",
                    "action": "到妙手采集箱核对已入箱的商品，再对没有入箱的重新认领。",
                    "needAuth": False, "at": now_ts()}]

                batch.finished_at = now_ts()
                batch.updated_at = now_ts()
                db.commit()
        except Exception:
            db.rollback()
            logger.exception("Could not finalize interrupted claim job %s", batch_id)
    finally:
        db.close()
        # 线程结束就把暂停标志丢掉：这个批次不会再有人检查它了
        clear_pause(batch_id)
