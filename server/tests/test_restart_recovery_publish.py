"""重启后残留的发布任务必须被收尾（2026-12-04）。

## 现场

负责人截图：

    进行中 · 店铺 19897907 · 2026-12-04 17:26
    0 / 68 件 · 待处理 68
    正在发布第 1/1 个店铺，单店约 30~60 秒

而实际数据：

    pub_e3a6cd553e0b  running
    已建 24 分钟    上次更新 23.9 分钟前
    progress: {"stage":"publishing","succeeded":0,"failed":0,"attempted":68}

「约 30~60 秒」挂了 24 分钟。

## 根因

`recover_interrupted_on_startup()` 原来只处理 `kind == warehouse_claim`：

    if (batch.settings or {}).get("kind") != KIND:
        continue

而发布任务是 `kind == publish_job`，**从来没有代码接手过**。
`publish_job_service.run()` 又只从 `pending` 起跑（抢不到 pending→running
就直接 return）。于是：

  1. 重启服务（当天发了 3 次版：0.1.75/76/77）把后台线程杀了
  2. 批次永远停在 `running`
  3. 界面永远显示「进行中」，进度停在原地
  4. 更糟：它还一直占着那 68 件商品的锁，
     后续认领全被「这件正在发布中」挡回来

## 修法

收尾范围扩到 `VISIBLE_KINDS`（认领 + 发布），并且：

  · 发布任务被中断时，提示「发布结果未知，请先到妙手核对后再重试」
    （不能只说「请稍后重试」—— 可能已经发出去了，重复发会出双份）
  · `settings.progress.stage` 必须一起改成 failed，
    否则界面读 progress 仍显示「进行中」
"""
from __future__ import annotations

import inspect
import uuid

from db.session import SessionLocal, init_db
from models.account import Account
from models.batch import Batch
from services import claim_job_service


def _account(db) -> Account:
    unique = uuid.uuid4().hex[:12]
    account = Account(name=f"recover-{unique}", app_key=f"recover-{unique}")
    db.add(account)
    db.commit()
    return account


def _stuck_batch(db, account: Account, kind: str) -> Batch:
    batch = Batch(
        id=f"recover-{uuid.uuid4().hex[:10]}",
        operator_id=None,
        account_id=account.id,
        shop_id="19897907",
        status="running",
        detail_ids=[],
        current_index=0,
        settings={"kind": kind,
                  "progress": {"stage": "publishing", "attempted": 68,
                               "succeeded": 0, "failed": 0}},
        results=[],
        errors=[],
    )
    db.add(batch)
    db.commit()
    return batch


def test_publish_job_is_recovered_on_startup():
    """发布任务重启后不能被永远挂着。"""
    init_db()
    db = SessionLocal()
    try:
        account = _account(db)
        batch = _stuck_batch(db, account, "publish_job")
    finally:
        db.close()

    claim_job_service.recover_interrupted_on_startup()

    db = SessionLocal()
    try:
        row = db.get(Batch, batch.id)
        assert row.status == "failed", "中断的发布任务必须收尾，不能一直 running"
        assert row.errors, "要留下说明，否则用户不知道发生了什么"
        assert "发布" in str(row.errors), "发布任务的说明里要写明是发布中断"
        # 进度也要落 failed，否则界面读 settings.progress 仍显示进行中
        assert (row.settings or {}).get("progress", {}).get("stage") == "failed"
        assert (row.settings or {}).get("progress", {}).get("interrupted") is True
    finally:
        db.close()


def test_claim_job_still_recovered():
    """原有的认领任务收尾不能被这次改动破坏。"""
    init_db()
    db = SessionLocal()
    try:
        account = _account(db)
        batch = _stuck_batch(db, account, "warehouse_claim")
    finally:
        db.close()

    claim_job_service.recover_interrupted_on_startup()

    db = SessionLocal()
    try:
        row = db.get(Batch, batch.id)
        assert row.status == "failed"
        assert "认领" in str(row.errors)
    finally:
        db.close()


def test_other_kinds_are_not_touched():
    """不是这两种任务的数据不能乱改。"""
    init_db()
    db = SessionLocal()
    try:
        account = _account(db)
        batch = _stuck_batch(db, account, "automation_run")
    finally:
        db.close()

    claim_job_service.recover_interrupted_on_startup()

    db = SessionLocal()
    try:
        row = db.get(Batch, batch.id)
        assert row.status == "running", "无关任务不该被收尾逻辑改动"
    finally:
        db.close()


def test_publish_interruption_message_warns_about_duplicates():
    """发布中断不能只说「请稍后重试」——可能已经发出去了。"""
    src = inspect.getsource(claim_job_service.recover_interrupted_on_startup)
    assert "发布结果未知" in src
    assert "核对" in src, "要提醒先核对，避免重复发布出双份"
    assert "VISIBLE_KINDS" in src