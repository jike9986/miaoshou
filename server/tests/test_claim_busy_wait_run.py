"""真跑：商品被别的任务占着时，认领排队等待而不是整批判失败（2026-12-04）。

这个文件**真的调用 `claim_job_service.run()`**，用 monkeypatch 让
`publish_service.publish` 第一次抛 CONFLICT_BUSY、第二次正常返回，
验证：

  · 第一块撞到 BUSY 时不判失败，而是重跑同一块
  · 重跑时**不会跳过**那一块商品（current_index 没被推进）
  · 最终全部成功，批次状态是 done 而不是 failed
  · 等锁期间写进 progress 的是 `waiting_lock`，界面能看到「在等」

## 为什么要有这个测试

负责人问「你自己测试过了吗」。之前的测试只检查源码里有没有某行字，
证明不了跑得通。这个文件走真实代码路径。

现场（截图）：发布任务在跑 68 件，两分钟后认领同一批 → 68 件一秒全失败，
提示「这件正在发布中，请等上一轮结束」。
"""
from __future__ import annotations

import uuid

from core import errors
from db.session import SessionLocal, init_db
from models.account import Account
from services import batch_service, claim_job_service


def _make_batch(db, count: int):
    # app_key 有唯一约束，每个用例必须用不同的值，否则同一进程里跑多个
    # 用例会因为残留数据撞 UNIQUE constraint（不是业务问题）。
    unique = uuid.uuid4().hex[:12]
    account = Account(name=f"busy-test-{unique}", app_key=f"claim-busy-{unique}")
    db.add(account)
    db.commit()
    body = {"confirm": True, "claimOnly": True, "shopId": "1",
            "accountId": str(account.id),
            "items": [{"warehouseId": str(i)} for i in range(1, count + 1)]}
    batch = claim_job_service.create(db, body, account.id, None)
    db.commit()
    return account, batch


def test_busy_lock_is_waited_out_not_failed(monkeypatch):
    """撞到 BUSY 时重跑同一块，最终成功。"""
    init_db()
    db = SessionLocal()
    try:
        account, batch = _make_batch(db, 3)
        calls: list[list[str]] = []

        def publish(_db, payload, **_kwargs):
            ids = [item["warehouseId"] for item in payload["items"]]
            calls.append(ids)
            if len(calls) == 1:
                # 模拟「发布任务正占着这批商品的锁」
                raise errors.busy("这件正在发布中，请等上一轮结束")
            return {"claimedWarehouseIds": ids, "failures": []}

        monkeypatch.setattr(claim_job_service.publish_service, "publish", publish)
        # 别真的睡 10 秒
        monkeypatch.setattr(claim_job_service, "BUSY_WAIT_STEP_SECONDS", 0)
        claim_job_service.run(batch.id)

        db.expire_all()
        batch = claim_job_service.get(db, batch.id, account.id)
        items = batch_service.items_of(db, batch.id)

        assert len(calls) == 2, "第一次 BUSY 后必须重跑同一块"
        assert calls[0] == calls[1], "重跑的必须是同一批商品，不能跳块"
        assert batch.status == "done", "等待后成功，批次应完成而不是失败"
        assert [item.status for item in items] == ["ok"] * 3
        assert batch.current_index == 3
    finally:
        db.close()


def test_busy_waiting_writes_progress_stage(monkeypatch):
    """等锁期间要写 waiting_lock，让界面能显示「正在等其他任务」。

    探针必须放在 `time.sleep` 那一刻 —— 等锁结束后重跑会立刻把
    stage 改回 `copying`（新一块开始了），事后再查就看不到 waiting_lock。
    """
    init_db()
    db = SessionLocal()
    try:
        account, batch = _make_batch(db, 1)
        seen: list[str] = []
        calls = {"n": 0}

        def publish(_db, payload, **_kwargs):
            calls["n"] += 1
            ids = [item["warehouseId"] for item in payload["items"]]
            if calls["n"] == 1:
                raise errors.busy("这件正在发布中，请等上一轮结束")
            return {"claimedWarehouseIds": ids, "failures": []}

        def fake_sleep(_seconds):
            """等锁睡下的那一刻去查库，此时 stage 应该是 waiting_lock。"""
            probe = SessionLocal()
            try:
                row = claim_job_service.get(probe, batch.id, account.id)
                seen.append(str((row.settings or {}).get("progress", {}).get("stage")))
            finally:
                probe.close()

        monkeypatch.setattr(claim_job_service.publish_service, "publish", publish)
        monkeypatch.setattr(claim_job_service, "BUSY_WAIT_STEP_SECONDS", 0)
        monkeypatch.setattr(claim_job_service.time, "sleep", fake_sleep)
        claim_job_service.run(batch.id)

        assert "waiting_lock" in seen, f"等锁时应写 waiting_lock，实际 {seen}"
    finally:
        db.close()


def test_busy_wait_gives_up_after_limit(monkeypatch):
    """一直 BUSY 时要在上限后收手，不能无限等。"""
    init_db()
    db = SessionLocal()
    try:
        account, batch = _make_batch(db, 1)
        calls = {"n": 0}

        def publish(_db, payload, **_kwargs):
            calls["n"] += 1
            raise errors.busy("这件正在发布中，请等上一轮结束")

        monkeypatch.setattr(claim_job_service.publish_service, "publish", publish)
        monkeypatch.setattr(claim_job_service, "BUSY_WAIT_STEP_SECONDS", 0)
        monkeypatch.setattr(claim_job_service, "BUSY_WAIT_MAX_SECONDS", 0)
        claim_job_service.run(batch.id)

        db.expire_all()
        batch = claim_job_service.get(db, batch.id, account.id)
        assert batch.status == "failed", "超过等待上限应判失败"
        assert calls["n"] == 1, "上限为 0 时不该再有重跑"
    finally:
        db.close()


def test_upstream_error_still_fails_fast(monkeypatch):
    """上游错误不能被当成 BUSY 去等 —— 等多久上游也不会好。"""
    init_db()
    db = SessionLocal()
    try:
        account, batch = _make_batch(db, 1)
        calls = {"n": 0}

        def publish(_db, payload, **_kwargs):
            calls["n"] += 1
            raise errors.unprocessable("妙手接口失败：下游服务响应超时")

        monkeypatch.setattr(claim_job_service.publish_service, "publish", publish)
        monkeypatch.setattr(claim_job_service, "BUSY_WAIT_STEP_SECONDS", 0)
        claim_job_service.run(batch.id)

        db.expire_all()
        batch = claim_job_service.get(db, batch.id, account.id)
        assert batch.status == "failed"
        assert calls["n"] == 1, "上游错误不该重跑（非幂等，盲目重试有风险）"
    finally:
        db.close()