"""任务台账不能被「当前选中的商品账号」过滤掉（2026-12-04）。

## 现场

负责人截图：成品仓库 → 批次，弹窗写着

    已创建 2 个发布任务（共 4 个店铺）
    任务在后台执行，可到「批次」查看每个店铺的进度

而批次列表里一条都没有。数据库里明明有：

    pub_9fd2b95f3c99  acc=9（梁静）    shop=19956376,20080061  17:52:59
    pub_8d44f6a33464  acc=12（奚佳玥）  shop=19977183,20193320  17:52:59

界面当时选的是「吴丽玲 / c wll shop」（acc=7）。

## 根因

一个发布动作会把**多个账号**下的商品按账号拆成多个任务
（`publish_job_service.create` 按商品所属账号分组），
而列表接口是 `filter(Batch.account_id == account_id)` ——
只查当前选中的那一个账号，于是刚建的任务**一条都不显示**。

批次是**任务台账**，不是商品列表的下级视图，不该跟着「商品当前选中
哪个账号」一起过滤。

## 修法

`list_jobs(account_id=None)` 表示「该操作者的全部任务」，
权限边界仍由 operator_id 过滤保证（学员只看得到自己建的）。
"""
from __future__ import annotations

import uuid

from db.session import SessionLocal, init_db
from models.account import Account
from models.batch import Batch
from services import claim_job_service


def _account(db, tag: str) -> Account:
    unique = uuid.uuid4().hex[:10]
    account = Account(name=f"ledger-{tag}-{unique}", app_key=f"ledger-{tag}-{unique}")
    db.add(account)
    db.commit()
    return account


def _job(db, account: Account, kind: str, op_id: int | None = None) -> Batch:
    batch = Batch(
        id=f"pub_{uuid.uuid4().hex[:10]}",
        operator_id=op_id,
        account_id=account.id,
        shop_id="19956376",
        status="done",
        detail_ids=[],
        current_index=0,
        settings={"kind": kind, "progress": {"stage": "done"}},
        results=[],
        errors=[],
    )
    db.add(batch)
    db.commit()
    return batch


def test_all_accounts_shows_jobs_from_other_accounts():
    """不传 accountId 时，别的账号下的任务也要能看到。"""
    init_db()
    db = SessionLocal()
    try:
        acc_a = _account(db, "a")
        acc_b = _account(db, "b")
        job_a = _job(db, acc_a, "publish_job")
        job_b = _job(db, acc_b, "publish_job")
    finally:
        db.close()

    db = SessionLocal()
    try:
        result = claim_job_service.list_jobs(db, None, 200)
        ids = {item["id"] for item in result["items"]}
        assert job_a.id in ids, "本账号的任务要在"
        assert job_b.id in ids, "别的账号的任务也要在（发布动作会跨账号拆任务）"
    finally:
        db.close()


def test_single_account_still_filters():
    """传了 accountId 时维持原有过滤，不能变成全量。"""
    init_db()
    db = SessionLocal()
    try:
        acc_a = _account(db, "single-a")
        acc_b = _account(db, "single-b")
        job_a = _job(db, acc_a, "publish_job")
        job_b = _job(db, acc_b, "publish_job")
        acc_a_id = acc_a.id
    finally:
        db.close()

    db = SessionLocal()
    try:
        result = claim_job_service.list_jobs(db, acc_a_id, 200)
        ids = {item["id"] for item in result["items"]}
        assert job_a.id in ids
        assert job_b.id not in ids, "指定账号时不能串到别的账号"
    finally:
        db.close()


def test_publish_jobs_are_visible_at_all():
    """publish_job 类型的任务必须在列表里（VISIBLE_KINDS 包含它）。"""
    init_db()
    db = SessionLocal()
    try:
        account = _account(db, "visible")
        job = _job(db, account, "publish_job")
    finally:
        db.close()

    db = SessionLocal()
    try:
        result = claim_job_service.list_jobs(db, None, 200)
        assert job.id in {item["id"] for item in result["items"]}
    finally:
        db.close()


def test_unrelated_kinds_are_not_listed():
    """不是任务台账的批次不能混进来。"""
    init_db()
    db = SessionLocal()
    try:
        account = _account(db, "other")
        job = _job(db, account, "automation_run")
    finally:
        db.close()

    db = SessionLocal()
    try:
        result = claim_job_service.list_jobs(db, None, 200)
        assert job.id not in {item["id"] for item in result["items"]}
    finally:
        db.close()