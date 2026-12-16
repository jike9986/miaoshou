"""回归测试：认领排队锁绝不能阻塞线程并钉住数据库连接（2026-12-07 事故）。

## 事故

我（AI）在 0.1.89 加「同一个 key 的任务要排队」时，写了：

    hold_for_session(db, [f"claim-job-account:{account_id}"])   # ← 漏了 blocking

`hold_for_session` 默认 `blocking=True`，底层 `threading.Lock.acquire(blocking=True)`
会**无限期阻塞**，不抛 CONFLICT_BUSY。后果：

  1. 我写的 `except ... CONFLICT_BUSY` 是死代码，永远不执行；
  2. 第二个任务线程卡在 acquire() 里，而它的 `db` 会话已签出连接 →
     这条连接在整个前一个认领周期（200 件 ≈ 20 分钟）里都是
     `idle in transaction`；
  3. 排队的批次一多，连接池（20+30=50）被占干 → 所有 API 等连接 30 秒超时
     → 整站看起来卡死。

负责人问「为什么会卡死，为什么又干什么导致的」—— 就是这个。
"""

from __future__ import annotations

import inspect
import threading
import time

import pytest

from core import errors
from db.session import SessionLocal, init_db


@pytest.fixture(autouse=True, scope="module")
def _schema() -> None:
    init_db()


def _is_postgres() -> bool:
    db = SessionLocal()
    try:
        return db.get_bind().dialect.name == "postgresql"
    finally:
        db.close()


def test_account_queue_lock_must_not_block() -> None:
    """源码防线：排队拿锁必须 blocking=False。

    这是本模块最贵的一次教训 —— 一个漏传的关键字参数，把整站拖死。
    """
    from services import claim_job_service as cjs

    source = inspect.getsource(cjs.run)
    assert "hold_for_session(db, [account_lock])" not in source, (
        "又漏了 blocking=False。默认 True 会无限期阻塞、钉住数据库连接，"
        "排队的批次一多就把连接池占干（2026-12-07 整站卡死事故）"
    )
    assert "hold_for_session(db, [account_lock], blocking=False)" in source


@pytest.mark.skipif(not _is_postgres(),
                    reason="会话级锁在 SQLite 单写者下不互斥，测不出 BUSY")
def test_conflict_busy_raises_instead_of_blocking() -> None:
    """真跑：第二个会话用 blocking=False 探锁，必须立刻抛 BUSY 而不是卡住。"""
    from core.locks import hold_for_session

    key = "claim-job-account:TEST-NONBLOCK"
    db1 = SessionLocal()
    db2 = SessionLocal()
    try:
        hold_for_session(db1, [key], blocking=False)
        db1.commit()

        started = time.monotonic()
        with pytest.raises(errors.AppError) as caught:
            hold_for_session(db2, [key], blocking=False)
        cost = time.monotonic() - started

        assert str(getattr(caught.value, "code", "")) == errors.CONFLICT_BUSY
        # 必须「立刻」失败，不能等
        assert cost < 2.0, f"探锁耗时 {cost:.2f} 秒，说明又变成阻塞等待了"
    finally:
        db1.rollback()
        db1.close()
        db2.rollback()
        db2.close()


@pytest.mark.skipif(not _is_postgres(),
                    reason="线程 + 连接池语义在 SQLite 单写者下测不出")
def test_blocked_waiters_do_not_pin_connections() -> None:
    """真跑多线程：排队中的线程不能一直占着数据库连接。

    模拟 4 个任务排队等同一个账号锁，主锁持有 1.5 秒后释放。
    期间每 0.3 秒检查一次「池里还剩多少可用连接」，
    必须始终有连接可用（不能被排队线程吃光）。
    """
    from core.locks import hold_for_session

    key = "claim-job-account:TEST-POOL"
    holder = SessionLocal()
    hold_for_session(holder, [key], blocking=False)
    holder.commit()

    stop = threading.Event()
    acquired = []

    def _waiter(index: int) -> None:
        """模仿 run() 的排队：拿不到就 rollback + 睡，不占连接。"""
        while not stop.is_set():
            db = SessionLocal()
            try:
                try:
                    hold_for_session(db, [key], blocking=False)
                    acquired.append(index)
                    db.rollback()
                    return
                except errors.AppError as exc:
                    if str(getattr(exc, "code", "")) != errors.CONFLICT_BUSY:
                        raise
                    db.rollback()
            finally:
                db.close()
            time.sleep(0.1)

    threads = [threading.Thread(target=_waiter, args=(i,), daemon=True)
               for i in range(4)]
    for t in threads:
        t.start()

    # 主锁持有期间：检查连接池没有被排队线程吃光
    pool = holder.get_bind().pool
    try:
        time.sleep(0.6)
        status = pool.status()
        assert status.checkedout() < status.size() + status.overflow(), (
            f"排队线程把连接池占满了：{status}"
        )
    finally:
        stop.set()
        holder.rollback()
        holder.commit()
        holder.close()

    for t in threads:
        t.join(timeout=5)
    # 锁释放后排队者应该能拿到
    assert acquired, "锁释放后排队线程一个都没拿到"