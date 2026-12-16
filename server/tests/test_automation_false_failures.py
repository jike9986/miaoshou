"""自动化批次的两个「假失败 / 卡死」修复（2026-12-05）。

## 事故背景

负责人：截图 100 件批次显示 `本批失败 38 件`，问「为什么这么多失败的」。

实测拆分（以 17:44:37 部署 0.1.86 为界）：

    部署前  failed 37 + needs_review 26 = 63 条
    部署后  failed  0 + needs_review  3 =  3 条

那 3 条里有 2 条是**判据有问题**，不是真的失败：

    requested=24  submitted=24  failed=1
    → 24 张里成了 23 张，只因 1 张失败，整件报「图片翻译没有返回可核对的任务」

代码里两处判据互相矛盾：下面 2026-11-26 写着「单张失败不再作废整件」，
上面却还有一句 `if state["failed"]: raise` 在写回之前就把整件枪毙。

## 还发现一个没人管的死角

`recover_interrupted_runs_on_startup` 只收拾 `running`，`queued` 没人管。
queued 的执行者是浏览器，页面一刷新/超时停止，剩下的项永远停在 queued，
批次状态卡在 queued 永不结束 —— 界面却显示 100/100 完成。
"""

from __future__ import annotations

import inspect

import pytest

from db.session import SessionLocal, init_db
from models.automation_run import AutomationRun, AutomationRunItem
from core.utils import now_ts


@pytest.fixture(autouse=True, scope="module")
def _schema() -> None:
    init_db()


@pytest.fixture
def seed_refs():
    """建最小的 operator / account，满足 automation_runs 的外键。"""
    import uuid

    from models.account import Account
    from models.operator import Operator

    tag = uuid.uuid4().hex[:8]
    db = SessionLocal()
    try:
        op = Operator(name=f"t-{tag}", username=f"u-{tag}", password_hash="x",
                      token=f"tok-{tag}")
        db.add(op)
        db.flush()
        acc = Account(name=f"a-{tag}", app_key=f"k-{tag}", app_secret_enc="x")
        db.add(acc)
        db.commit()
        return op.id, acc.id
    finally:
        db.close()


def test_single_image_failure_does_not_void_whole_product() -> None:
    """单张图失败不许作废整件 —— 源码级防线。

    现场代价：24 张成了 23 张，整件判待复核，已经翻好的 23 张白花钱、
    白等待，用户还得人工重跑整件。

    这条用源码断言，防止有人把 `if state["failed"]: raise` 加回去 ——
    那种改法在代码上最省事，但会直接把「部分成功」变成「全废」。
    """
    from api import collect_box

    source = inspect.getsource(collect_box)
    assert 'if state["failed"]:\n                raise errors.AppError(' not in source, (
        "又出现了「任意一张图失败就作废整件」的写法。"
        "正确口径：只有一张都没提交成功（submitted==0）时才拦，"
        "部分成功应记进 reason 继续写回（见 2026-11-26 的口径）"
    )
    # 必须保留「全失败才拦」的判据
    assert "state[\"failed\"] and not state[\"submitted\"]" in source


def test_abandoned_queued_items_are_closed(seed_refs) -> None:
    """批次已结束但项还挂 queued → 必须收尾，否则批次永远不结束。"""
    from services import automation_run_service as ars

    db = SessionLocal()
    try:
        run = AutomationRun(id="arun_test_queued", status="done",
                            account_id=seed_refs[1], owner_operator_id=seed_refs[0], shop_id="1",
                            created_at=now_ts(), updated_at=now_ts())
        db.add(run)
        db.flush()
        db.add_all([
            AutomationRunItem(id=9001, run_id=run.id, key="a:1",
                              detail_id="1", source_shop_id="1", process_status="queued",
                              created_at=now_ts(), updated_at=now_ts()),
            AutomationRunItem(id=9002, run_id=run.id, key="a:2",
                              detail_id="2", source_shop_id="1", process_status="succeeded",
                              created_at=now_ts(), updated_at=now_ts()),
        ])
        db.commit()
    finally:
        db.close()

    db = SessionLocal()
    try:
        closed = ars.recover_abandoned_queued_items(db)
        assert closed >= 1
        item = db.get(AutomationRunItem, 9001)
        assert item.process_status == "needs_review"
        assert "未开始处理" in str(item.process_reason)
        # 已成功的绝不能动
        assert db.get(AutomationRunItem, 9002).process_status == "succeeded"
    finally:
        db.close()


def test_running_run_keeps_queued_items(seed_refs) -> None:
    """批次还在跑时，queued 是正常等待队列，绝不能动。

    这是上面那条的边界：判错了会把正在跑的任务腰斩。
    """
    from services import automation_run_service as ars

    db = SessionLocal()
    try:
        run = AutomationRun(id="arun_test_running", status="running",
                            account_id=seed_refs[1], owner_operator_id=seed_refs[0], shop_id="1",
                            created_at=now_ts(), updated_at=now_ts())
        db.add(run)
        db.flush()
        db.add(AutomationRunItem(id=9003, run_id=run.id, key="b:1",
                                 detail_id="3", source_shop_id="1", process_status="queued",
                                 created_at=now_ts(), updated_at=now_ts()))
        db.commit()
    finally:
        db.close()

    db = SessionLocal()
    try:
        ars.recover_abandoned_queued_items(db)
        # 还挂着 queued —— 说明它被正确忽略了
        assert db.get(AutomationRunItem, 9003).process_status == "queued"
    finally:
        db.close()
