"""认领到采集箱的「暂停」（2026-12-15）。

负责人：「成品仓库认领到采集箱加入一个暂停功能」。

暂停是协作式的：接口（`claim_job_service.pause_job`）只置一个进程内的
Event，后台线程在块循环 / 发布链路里看到就写完当前这件收手。
本文件真的调用 `claim_job_service.run()` 验证状态落库：

  · 已写完的记 ok，没轮到的退回 pending（不记失败）
  · 批次状态 paused，current_index 只算已结束的件数
  · 「继续未完成」还能把 pending 的捡回来
"""
from __future__ import annotations

import uuid

import pytest

from core import errors
from db.session import SessionLocal, init_db
from models.account import Account
from services import batch_service, claim_job_service


def _make_batch(db, count: int):
    unique = uuid.uuid4().hex[:12]
    account = Account(name=f"pause-test-{unique}", app_key=f"claim-pause-{unique}")
    db.add(account)
    db.commit()
    body = {"confirm": True, "claimOnly": True, "shopId": "1",
            "accountId": str(account.id),
            "items": [{"warehouseId": str(i)} for i in range(1, count + 1)]}
    batch = claim_job_service.create(db, body, account.id, None)
    db.commit()
    return account, batch


def test_paused_chunk_keeps_rest_pending(monkeypatch):
    init_db()
    db = SessionLocal()
    try:
        account, batch = _make_batch(db, 3)

        def publish(_db, payload, **_kwargs):
            # 模拟「写到第 1 件时用户点了暂停」
            claim_job_service.request_pause(batch.id)
            first = payload["items"][0]["warehouseId"]
            return {"claimedWarehouseIds": [first], "failures": [], "paused": True}

        monkeypatch.setattr(claim_job_service.publish_service, "publish", publish)
        claim_job_service.run(batch.id)

        db.expire_all()
        batch = claim_job_service.get(db, batch.id, account.id)
        items = batch_service.items_of(db, batch.id)
        statuses = {item.detail_id: item.status for item in items}
        assert batch.status == "paused"
        assert statuses == {"1": "ok", "2": "pending", "3": "pending"}
        assert batch.current_index == 1
        # 没处理的那两件不写进结果行（否则界面上成功/失败计数会乱）
        assert [row["detailId"] for row in (batch.results or [])] == ["1"]

        # 「继续未完成」能把它们捡回来
        new_batch = claim_job_service.continue_job(db, batch.id, account.id)
        db.commit()
        assert sorted(new_batch.detail_ids) == ["2", "3"]
    finally:
        db.close()


def test_pause_only_accepts_running_or_pending(monkeypatch):
    init_db()
    db = SessionLocal()
    try:
        account, batch = _make_batch(db, 1)
        claim_job_service.request_pause(batch.id)
        claim_job_service.run(batch.id)   # 暂停在排队阶段就被看到
        claim_job_service.clear_pause(batch.id)
        db.expire_all()
        batch = claim_job_service.get(db, batch.id, account.id)
        assert batch.status == "paused"
        with pytest.raises(errors.AppError):
            claim_job_service.pause_job(db, batch.id, account.id)
    finally:
        db.close()


def test_pause_not_allowed_for_publish_job(monkeypatch):
    init_db()
    db = SessionLocal()
    try:
        unique = uuid.uuid4().hex[:12]
        account = Account(name=f"pause-pub-{unique}", app_key=f"pause-pub-{unique}")
        db.add(account)
        db.commit()
        batch = batch_service.create(db, account_id=account.id, shop_id="1",
                                     detail_ids=["1"], settings={"kind": "publish_job"})
        db.commit()
        with pytest.raises(errors.AppError):
            claim_job_service.pause_job(db, batch.id, account.id)
    finally:
        db.close()
