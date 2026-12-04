"""中断的认领任务要能「继续」（2026-12-04）。

## 负责人原话

「这种中断的怎么继续没有继续按键吗」

现场截图：失败 · 店铺 18776500 · 100/500 件 · 20%，只有「查看明细」「删除」，
剩下 400 件没有任何入口继续，只能回仓库重新选一遍。

## 关键设计：只继续 pending，绝不碰 failed

两类子项风险完全不同：

  · `pending`（从来没跑过）→ 重跑安全，继续的就是它们
  · `failed` + 「结果未知」→ 上游可能**已经建出草稿**，
    再认领会多出一份重复草稿 → 必须人工先去采集箱核对

所以「继续」不带上 failed 的，并且在返回值里把 `skipped` 报给用户，
弹窗明说「另有 N 件结果未知，未自动重跑」。
"""
from __future__ import annotations

import uuid

import pytest

from core import errors
from db.session import SessionLocal, init_db
from models.account import Account
from models.batch import Batch, BatchItem
from services import batch_service, claim_job_service


def _setup(count: int, statuses: list[str]):
    """造一个认领批次，子项按 statuses 顺序设置状态。"""
    init_db()
    db = SessionLocal()
    try:
        unique = uuid.uuid4().hex[:10]
        account = Account(name=f"cont-{unique}", app_key=f"cont-{unique}")
        db.add(account)
        db.commit()
        ids = [str(i) for i in range(1, count + 1)]
        batch = Batch(
            id=f"clm_{unique}",
            account_id=account.id,
            shop_id="18776500",
            status="failed",
            detail_ids=ids,
            current_index=0,
            settings={"kind": "warehouse_claim", "progress": {"stage": "failed"}},
            results=[],
            errors=["服务中断"],
        )
        db.add(batch)
        db.flush()
        for detail_id, status in zip(ids, statuses, strict=False):
            db.add(BatchItem(batch_id=batch.id, detail_id=detail_id, status=status))
        db.commit()
        return account.id, batch.id
    finally:
        db.close()


def test_continue_only_requeues_pending():
    """100 件失败 + 400 件待处理 → 继续只排那 400 件。"""
    account_id, batch_id = _setup(5, ["failed", "failed", "pending", "pending", "ok"])

    db = SessionLocal()
    try:
        new_batch = claim_job_service.continue_job(db, batch_id, account_id)
        db.commit()
        assert new_batch.id != batch_id
        assert new_batch.status == "pending"
        # 只有 2 件 pending 会被带上（failed 和 ok 都不带）
        assert sorted(new_batch.detail_ids) == ["3", "4"]
        items = batch_service.items_of(db, new_batch.id)
        assert len(items) == 2
        assert {item.status for item in items} == {"pending"}
    finally:
        db.close()


def test_continue_rejects_when_nothing_pending():
    """全部已成功/结果未知时，不能建一个空任务。"""
    account_id, batch_id = _setup(3, ["ok", "failed", "failed"])

    db = SessionLocal()
    try:
        with pytest.raises(errors.AppError) as exc:
            claim_job_service.continue_job(db, batch_id, account_id)
        assert "没有可继续的商品" in str(exc.value)
    finally:
        db.close()


def test_continue_rejects_running_job():
    """还在跑的任务不能继续（会并发复制同一批商品）。"""
    account_id, batch_id = _setup(2, ["pending", "pending"])

    db = SessionLocal()
    try:
        batch = db.get(Batch, batch_id)
        batch.status = "running"
        db.commit()
        with pytest.raises(errors.AppError) as exc:
            claim_job_service.continue_job(db, batch_id, account_id)
        assert "还在跑" in str(exc.value)
    finally:
        db.close()


def test_continue_rejects_publish_job():
    """发布任务有自己的「重试失败店铺」，不能走认领的继续。"""
    account_id, batch_id = _setup(2, ["pending", "pending"])

    db = SessionLocal()
    try:
        batch = db.get(Batch, batch_id)
        batch.settings = {**(batch.settings or {}), "kind": "publish_job"}
        db.commit()
        with pytest.raises(errors.AppError) as exc:
            claim_job_service.continue_job(db, batch_id, account_id)
        assert "只有认领任务可以继续" in str(exc.value)
    finally:
        db.close()


def test_continue_keeps_same_shop():
    """继续出来的任务必须发到同一个店铺，不能串店。"""
    account_id, batch_id = _setup(2, ["pending", "pending"])

    db = SessionLocal()
    try:
        new_batch = claim_job_service.continue_job(db, batch_id, account_id)
        assert new_batch.shop_id == "18776500"
        assert (new_batch.settings or {}).get("kind") == "warehouse_claim"
    finally:
        db.close()