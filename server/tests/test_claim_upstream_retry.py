"""认领任务：上游超时重试 / 整块失败不中断 / 同账号排队（2026-12-07）。

## 事故背景

负责人：「超时应该是暂停啊怎么可能是失败」「只要 key 正在进行任务，
后面同一个 key 的任务就只能等前一个任务结束才能进行」
「1 件超时那就等啊，不超时继续啊报错是为什么」。

现场（12-07，账号 21 任秀俊）：

    15:17:27  批次 A 50 件 起
    15:17:43  批次 B 200 件 起     ← 同一账号，晚 16 秒，同时跑
    15:28:56  A 报「妙手接口失败：下游服务响应超时」→ 50 件全 failed
    15:41:00  B 同样原因 → 200 件全 failed

而当天「下游服务响应超时」在日志里**总共只出现 2 次**。
2 次瞬时 504 报废 250 件商品。

三个根因：
  1. 上游瞬时超时不重试，直接判死；
  2. 一块失败 → 整块每件都标 failed（succeeded 被清空）；
  3. 一块失败 → break 退出，后面几百件一件不跑。
另加：同 account 没有排队，两个任务同时抢同一个 app_key 的 QPS 配额。
"""

from __future__ import annotations

import inspect

import pytest

from core import errors
from db.session import SessionLocal, init_db


@pytest.fixture(autouse=True, scope="module")
def _schema() -> None:
    init_db()


# ---------------------------------------------------------------- 重试识别

def test_transient_upstream_errors_are_retried() -> None:
    """504 / 限流 / 连不上 必须被认成「可重试」。"""
    from services import claim_job_service as cjs

    cases = [
        errors.upstream_timeout("妙手接口超时，请检查网络后重试"),
        errors.upstream_rate_limit("妙手接口限流，请稍后重试"),
        errors.AppError(errors.UPSTREAM_ERROR, "妙手接口失败：下游服务响应超时"),
        errors.AppError(errors.UPSTREAM_ERROR, "upstream timeout while calling api"),
        errors.AppError(errors.UPSTREAM_ERROR, "502 Bad Gateway"),
    ]
    for exc in cases:
        assert cjs._is_upstream_transient(exc), f"应判为可重试: {exc}"


def test_permanent_errors_are_not_retried() -> None:
    """参数错 / 权限错 / 类目为空 不许重试 —— 重试多少次都一样。"""
    from services import claim_job_service as cjs

    cases = [
        errors.validation("类目不能为空", field="cid"),
        errors.AppError(errors.FORBIDDEN, "无权操作", status=403),
        errors.AppError(errors.UPSTREAM_ERROR, "商品必要字段诊断未通过：类目为空"),
        RuntimeError("随便一个非 AppError"),
    ]
    for exc in cases:
        assert not cjs._is_upstream_transient(exc), f"不应重试: {exc}"


def test_busy_conflict_is_not_upstream_transient() -> None:
    """BUSY 走排队分支，不能混进上游重试（两者的等待语义不同）。"""
    from services import claim_job_service as cjs

    busy = errors.busy("这件正在发布中，请等上一轮结束")
    assert cjs._is_busy_conflict(busy)
    assert not cjs._is_upstream_transient(busy)


def test_retry_backoff_is_defined_and_bounded() -> None:
    """退避必须是有限次、递增，且总时长在用户能接受的范围内。"""
    from services import claim_job_service as cjs

    backoff = cjs.UPSTREAM_RETRY_BACKOFF
    assert len(backoff) == 3
    assert list(backoff) == sorted(backoff), "退避必须递增"
    assert sum(backoff) <= 30, "总退避不宜超过 30 秒"


# ------------------------------------------------- 一块失败不再中断整批

def test_failed_chunk_does_not_break_the_loop() -> None:
    """源码级防线：`if stop_after_chunk: break` 不许回来。

    原来的写法让一次超时把整个任务腰斩 —— 200 件的批次在第 0 块挂掉后，
    剩下 100 件从未被处理。停止只对「上游明确回结果未知」成立。
    """
    from services import claim_job_service as cjs

    source = inspect.getsource(cjs.run)
    assert "if stop_after_chunk:\n                break" not in source, (
        "又出现「一块失败就跳出整个任务」的写法。"
        "只有 unknown_outcome_stop 才允许停止；普通失败应继续下一块"
    )
    assert "unknown_outcome_stop" in source
    # 必须仍然推进 start，否则死循环
    assert "start += COPY_BATCH_SIZE" in source


# ------------------------------------------------------ 同账号排队

def test_same_account_serialization_is_wired() -> None:
    """同一个 account 必须排队：源码里要有按账号的排他锁。"""
    from services import claim_job_service as cjs

    source = inspect.getsource(cjs.run)
    assert "claim-job-account:" in source, "缺少按账号的排他锁键"
    assert "queued_wait" in source, "排队时进度阶段应写成 queued_wait（界面显示排队中）"
    assert cjs.ACCOUNT_QUEUE_MAX_SECONDS > 0
    assert cjs.ACCOUNT_QUEUE_STEP_SECONDS > 0


def _is_postgres() -> bool:
    """按实际方言判断，不看环境变量（未设置时会误判成 PostgreSQL）。"""
    db = SessionLocal()
    try:
        return db.get_bind().dialect.name == "postgresql"
    finally:
        db.close()


@pytest.mark.skipif(not _is_postgres(),
                    reason="会话级 advisory lock 只在 PostgreSQL 下生效")
def test_account_lock_really_blocks_second_session() -> None:
    """真跑：同一账号的第二个会话拿不到锁（PostgreSQL）。"""
    from core.locks import hold_for_session

    db1 = SessionLocal()
    db2 = SessionLocal()
    try:
        # db1 持有锁（blocking=True 立即拿到）
        hold_for_session(db1, ["claim-job-account:9999"])
        db1.commit()
        # db2 用 blocking=False 探一下：必须被拒，证明锁真的互斥
        with pytest.raises(errors.AppError) as caught:
            hold_for_session(db2, ["claim-job-account:9999"], blocking=False)
        assert str(getattr(caught.value, "code", "")) == errors.CONFLICT_BUSY
        # db1 释放后 db2 应能拿到
        db1.rollback()
        db1.commit()
        hold_for_session(db2, ["claim-job-account:9999"], blocking=False)
        db2.rollback()
    finally:
        db1.rollback()
        db2.rollback()
        db1.close()
        db2.close()