"""认领任务断点续跑：载体复用（2026-12-11）

## 负责人要求（原话）

「批次里面如果成功覆盖的就会打上标记，而失败和没有开始覆盖的都没有，
下次继续恢复任务的时候就会把前面失败的和没有做完的全部弄完，
其次没有建出来的载体还是接着弄懂吗，我要的以后也没问题懂吗」

## 现场事故

607 件认领跑成 397 成功，采集箱里却有 **500 条**。

差额 103 条 = 「载体建出来了，但覆盖失败/中断」留下的空壳草稿。
之前 `batch_items` 不存载体 ID，续跑无从得知哪些已经建好，
只能全部重建 → 采集箱 500 → 700 → …，越跑越脏。

## 修复后的口径

每件商品在批次里都有明确状态：

    carrier_stage = ""        还没建载体
    carrier_stage = "built"   载体建出来了，但没覆盖成功  ← 续跑复用它的载体
    carrier_stage = "covered" 已覆盖成功                  ← 续跑完全跳过

续跑（`continue_job`）捡 `pending` + `failed`，并且把 `carrier_id`
带进新批次，`collect_and_fill_carriers` 直接把旧空壳塞进队列，
生产者只补缺失的。空壳载体天生就是拿来覆盖的，重建纯属浪费。
"""
from __future__ import annotations

import inspect

import pytest

from models.batch import BatchItem
from services import carrier_service, claim_job_service, publish_service


# --- ① 载体 ID 必须落库 ---------------------------------------------------
def test_mark_item_carrier_records_id_and_stage():
    item = BatchItem(batch_id="b1", detail_id="931")
    claim_job_service._mark_item_carrier(item, 3600115237)
    assert item.carrier_id == 3600115237
    assert item.carrier_stage == "built"


def test_mark_item_carrier_tolerates_none():
    """行不存在时不能炸（记账失败不该拖垮认领）。"""
    claim_job_service._mark_item_carrier(None, 123)


def test_batch_item_has_carrier_columns():
    """模型必须有这两列，否则 Alembic 之外的老库补列也补不到。"""
    columns = set(BatchItem.__table__.columns.keys())
    assert "carrier_id" in columns
    assert "carrier_stage" in columns


# --- ② 续跑口径：pending + failed 都捡，成功的不碰 ------------------------
def test_continue_job_picks_pending_and_failed():
    src = inspect.getsource(claim_job_service.continue_job)
    # 必须把 failed 也纳入续跑（旧口径只捡 pending，那 3 件永远卡住）
    assert '"failed"' in src, "续跑必须包含 failed 状态"
    assert '"pending"' in src
    assert '"running"' in src


def test_continue_job_carries_reuse_map():
    src = inspect.getsource(claim_job_service.continue_job)
    assert "reuseCarriers" in src, "复用清单必须写进新批次的 request"
    assert "row.carrier_id = carrier" in src, "新批次的行也要带上载体 ID"


def test_continue_job_does_not_rerun_ok_items():
    """成功件绝不重跑：发布不可撤销，重跑等于多建商品。"""
    src = inspect.getsource(claim_job_service.continue_job)
    # resumable 的筛选条件里不能出现 "ok"
    assert 'if item.status in {"pending", "running", "failed"}' in src


# --- ③ 载体服务支持复用 ---------------------------------------------------
def test_collect_and_fill_accepts_reuse():
    sig = inspect.signature(carrier_service.collect_and_fill_carriers)
    assert "reuse_carriers" in sig.parameters


def test_reuse_carriers_are_queued_before_producer():
    """复用载体必须先入队，且生产者只补缺失数。"""
    src = inspect.getsource(carrier_service.collect_and_fill_carriers)
    assert 'stage": "carrier_reused"' in src
    assert "missing = len(payload_list) - len(reuse_indexes)" in src
    # 缺失为 0 时不能再调复制
    assert "if missing <= 0:" in src


def test_reuse_indexes_are_validated():
    """越界的复用下标要丢掉，否则会写错商品。"""
    src = inspect.getsource(carrier_service.collect_and_fill_carriers)
    assert "int(k) < len(payload_list)" in src


# --- ④ 发布链路传递复用清单 ----------------------------------------------
def test_publish_accepts_reuse_carriers():
    sig = inspect.signature(publish_service.publish)
    assert "_reuse_carriers" in sig.parameters


def test_publish_remaps_to_local_indexes():
    """调用方的 key 是 warehouseId，分组后必须换成本组下标。"""
    src = inspect.getsource(publish_service.publish)
    assert "local_reuse" in src
    assert 'entry.get("warehouseId")' in src


# --- ⑤ 覆盖成功要标 covered ----------------------------------------------
def test_covered_marking_exists():
    src = inspect.getsource(claim_job_service)
    assert "_mark_items_covered(" in src
    assert 'row.carrier_stage = "covered"' in src


def test_carrier_created_event_persists_id():
    """report 回调必须把 carrier_created 事件落库。"""
    src = inspect.getsource(claim_job_service.run)
    assert 'event.get("stage") == "carrier_created"' in src
    assert "_mark_item_carrier(" in src


def test_carrier_id_is_written_to_the_right_chunk_rows():
    """载体 ID 必须落到**本组**对应的那几行上（2026-12-26 修）。

    事故：`sourceIndex` 是组内下标（0..99），`item_ids` 是整批列表。
    旧代码 `item_ids[index]` 只在第 0 组碰巧对得上 —— 第 1 组往后全部写到
    前一组那 100 行上，导致 clm_7e3eb01f401a（784 件）里第 100 行往后
    `carrier_id` 全是 NULL（`carrier_stage` 却是 covered）。
    续跑复用清单读 carrier_id → 90% 的商品被当成「没建过载体」重建。
    """
    src = inspect.getsource(claim_job_service.run)
    assert "item_ids[index] if 0 <= index < len(item_ids)" not in src, (
        "载体 ID 又按整批下标写了：sourceIndex 是组内下标，必须用本组切片"
    )
    assert "chunk_ids[index]" in src
