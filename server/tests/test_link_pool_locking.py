"""货源池写库不得阻塞主业务事务（2026-12-05 现场事故）。

## 事故

负责人截图：三个认领任务同时跑，两个卡在 0% 四十多分钟不动。

py-spy + pg_stat_activity 现场取证：

    pid=1668014  idle in transaction  1179s
                 UPDATE settings SET updated_at=$1 WHERE settings.id = $2
    pid=1670973  active wait=transactionid 177s
                 UPDATE settings SET updated_at=$1 WHERE settings.id = $2

调用栈：

    claim_job_service.run              ← 主事务，横跨上游 HTTP
      publish_service.publish
        carrier_service.harvest_from_payloads
          carrier_service.add_links
            setting_service.put(db, LINK_POOL_KEY, pool)   ← flush 拿 settings 行锁

`settings` 是单行 id=1 的全局键值表。主事务里任何一次 flush 都会锁住这一行，
直到**整个主事务提交**才释放；而主事务要等妙手接口返回。上游慢多久，
这把锁就捏多久。别的任务连进度都写不进去（进度也是 UPDATE），界面永远 0%。

## 测试为什么分方言

真正要证明的是 **PostgreSQL 的行锁语义**：主事务持锁期间隔离写排队、
主事务结束后立刻完成。SQLite 没有行锁（只有库级写锁），而且开第二个
连接写会直接 `database is locked` —— 它证明不了行锁，也不该被拿来证明。

所以：

* `test_link_pool_locking_pg.py` 那几条只在 PostgreSQL 上跑（用
  `AOHUANG_DATABASE_URL` 指向真库时生效），这里用 skip 明确标注；
* 源码级回归防线（不许再出现 `put(db, LINK_POOL_KEY`）在任何方言下都跑，
  它是防止事故复发的主要手段。
"""

from __future__ import annotations

import threading
import time

import pytest

from db.session import SessionLocal, engine, init_db
from models.setting import Setting
from services import setting_service


KEY = "test.isolated.write"
IS_POSTGRES = engine.dialect.name == "postgresql"
requires_postgres = pytest.mark.skipif(
    not IS_POSTGRES,
    reason="行锁语义只有 PostgreSQL 有；SQLite 是库级写锁，无法证明也无法证伪",
)


@pytest.fixture(autouse=True, scope="module")
def _schema() -> None:
    """建表 —— 测试库是临时空 SQLite，不建表连 settings 都没有。"""
    init_db()


@pytest.fixture(autouse=True)
def _clean() -> None:
    _cleanup()
    yield
    _cleanup()


def _cleanup() -> None:
    db = SessionLocal()
    try:
        db.query(Setting).filter(Setting.key == KEY).delete()
        db.commit()
    finally:
        db.close()


# --- 任何方言都成立的：写法本身 -------------------------------------------

def test_put_isolated_with_session_works_on_any_dialect() -> None:
    """传了 `db` 时能正常写入。

    PostgreSQL 走独立连接，SQLite 走调用方会话（单写者），
    两条路都必须是可用的 —— 否则本地单机模式会 `database is locked`。
    """
    db = SessionLocal()
    try:
        assert setting_service.put_isolated(KEY, {"links": [{"url": "a"}]}, db=db) is True
        db.commit()
    finally:
        db.close()

    check = SessionLocal()
    try:
        row = check.query(Setting).filter(Setting.key == KEY).one_or_none()
        assert row is not None
        assert row.value == {"links": [{"url": "a"}]}
    finally:
        check.close()


def test_mutate_isolated_skips_write_when_mutator_returns_none() -> None:
    """mutator 返回 None 表示不改，省一次写，且返回当前值。"""
    db = SessionLocal()
    try:
        setting_service.put_isolated(KEY, {"keep": True}, db=db)
        db.commit()
        result = setting_service.mutate_isolated(KEY, lambda _v: None, db=db)
        db.commit()
        assert result == {"keep": True}
    finally:
        db.close()


def test_carrier_pool_never_uses_shared_session_put() -> None:
    """回归防线：池子写入不许再走「主会话 put」。

    这条是源码级断言，专门防止以后有人顺手把 `put_isolated` 改回
    `put(db, LINK_POOL_KEY, ...)` —— 那一改回去，锁又绑到主事务的 HTTP
    时长上，事故原地复发。它比任何运行时测试都更能防住回归。
    """
    import inspect

    from services import carrier_service

    source = inspect.getsource(carrier_service)
    assert "setting_service.put(db, LINK_POOL_KEY" not in source, (
        "货源池不能再用主会话 put：settings 是单行全局表，"
        "主会话横跨上游 HTTP，会把行锁捏住几十秒到几分钟，"
        "堵死所有任务的进度写入（2026-12-05 现场事故）"
    )
    assert ("mutate_isolated(LINK_POOL_KEY" in source
            or "put_isolated(LINK_POOL_KEY" in source)


# --- 只有 PostgreSQL 能证明的行锁语义 -------------------------------------

@requires_postgres
def test_put_isolated_survives_caller_rollback() -> None:
    """调用方回滚不影响它 —— 用的是自己的连接。

    这条正是「主事务横跨 HTTP 也不该拖住池子写入」的基础：
    写入一旦完成就已经 commit，不等主事务。
    """
    db = SessionLocal()
    try:
        db.add(Setting(key="test.caller.marker", value=1, updated_at=time.time()))
        db.flush()
        assert setting_service.put_isolated(KEY, {"links": [{"url": "a"}]}) is True
        db.rollback()  # 主事务回滚（模拟上游失败）
    finally:
        db.close()

    check = SessionLocal()
    try:
        row = check.query(Setting).filter(Setting.key == KEY).one_or_none()
        assert row is not None, "独立事务写进去的值不该被主事务回滚带走"
        assert row.value == {"links": [{"url": "a"}]}
    finally:
        check.close()


@requires_postgres
def test_mutate_isolated_waits_for_lock_then_completes() -> None:
    """主事务持锁 → 隔离写排队；主事务一结束 → 立刻完成。

    事故现场是反过来：隔离写被主事务的 HTTP 时长堵死几十秒到几分钟。
    改成独立事务后，等待只剩「主事务真正写完」那一刻。
    """
    from sqlalchemy import text

    setting_service.put_isolated(KEY, {"n": 0})

    holder = SessionLocal()
    try:
        holder.execute(
            text("select id from settings where key = :k for update"), {"k": KEY}
        ).fetchall()

        done: list[object] = []

        def worker() -> None:
            done.append(setting_service.mutate_isolated(
                KEY, lambda v: {"n": (v or {}).get("n", 0) + 1}))

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        thread.join(timeout=0.4)
        still_waiting = thread.is_alive()

        holder.rollback()  # 主事务结束
        thread.join(timeout=5.0)

        assert still_waiting, "主事务持锁期间隔离写应当排队等待（行锁语义）"
        assert not thread.is_alive(), "主事务结束后隔离写必须能完成"
        assert done and done[0] == {"n": 1}
    finally:
        holder.close()


@requires_postgres
def test_take_link_never_hands_out_same_link_twice() -> None:
    """并发取链接不能取到同一条 —— 读-改-写必须是原子的。

    这正是把「主会话读 → 主会话写」换成 `mutate_isolated`（SELECT FOR UPDATE）
    的原因：不加锁的话两个线程会读到同一份池子，各自取走第一条，
    后写的那个把前一个的 usedAt 覆盖掉，同一个货源被重复使用。
    """
    from services import carrier_service

    links = [{"url": f"https://detail.1688.com/offer/{i}.html", "failed": 0}
             for i in range(8)]
    setting_service.put_isolated(carrier_service.LINK_POOL_KEY, {"links": links})

    taken: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        db = SessionLocal()
        try:
            item = carrier_service.take_link(db)
            if item:
                with lock:
                    taken.append(str(item.get("url")))
        finally:
            db.close()

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert len(taken) == len(set(taken)), f"取到了重复链接：{taken}"

    cleanup = SessionLocal()
    try:
        cleanup.query(Setting).filter(
            Setting.key == carrier_service.LINK_POOL_KEY).delete()
        cleanup.commit()
    finally:
        cleanup.close()
