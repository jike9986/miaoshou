"""自动化任务永远卡在 running 的修复（2026-12-01）。

## 负责人反馈

截图：处理状态「等待开始」、批次 0/0、`正在读取上次任务记录…`、
执行历史 `11-28 15:14  6/20 · 挂 14  · 运行中`、
右下角「正在恢复上次任务，请稍后再开始」。

> 为什么这个任务会一直卡住之前都出现几次了

## 根因：两份图片状态数据不同步

`_recompute` 判定 run 死活时读 `row.process_result["images"]["queued"]`，
而 `recover()` 清理的是 `product.automation_images["queued"]` —— **两份数据**。

现场（`arun_22251fd67cd44becb023d6ca`，2026-11-28 15:14 创建，卡 70 小时）：

    row.process_result["images"] = {"queued": true, "completed": false,
                                    "requested": 0, "submitted": 0,
                                    "failed": 0, "jobs": []}
    product.automation_images    = {"queued": false, "completed": true}

图片任务**从来没提交过**（requested/submitted/jobs 全 0），只是 queued 标记
没被清掉。于是：

    recover()    → product 那份已经是 queued=False，if 不成立，跳过
    _recompute() → row 那份 queued=True，判定 images_queued → run.status="running"

前端看到 `status === "running"` 就一直等 recover API，永远不 hydrate，
界面卡在「正在读取上次任务记录…」。每次刷新重走一遍，永远出不来。
"""
from __future__ import annotations

import pytest

from models.automation_run import AutomationRun, AutomationRunItem
from core.utils import now_ts
from services.automation_run_service import (
    STALE_IMAGE_MARKER_SECONDS,
    _recompute,
    _row_has_only_stale_image_marker,
    _row_images_pending,
)


def make_row(images, *, process_status="succeeded", updated_at=None):
    row = AutomationRunItem()
    row.process_status = process_status
    row.publish_status = "not_requested"
    row.process_result = {"images": images} if images is not None else {}
    row.updated_at = updated_at
    return row


def make_run():
    run = AutomationRun()
    run.status = "running"
    run.settings = {}
    return run


def hours_ago(hours: float) -> float:
    return now_ts() - hours * 3600


class TestStaleImageMarker:
    def test_field_case_is_stale(self):
        """现场那条：queued=true，requested/submitted/jobs 全 0，挂了 70 小时。"""
        row = make_row({"queued": True, "completed": False, "requested": 0,
                        "submitted": 0, "failed": 0, "jobs": []},
                       updated_at=hours_ago(70))
        assert _row_has_only_stale_image_marker(row) is True
        assert _row_images_pending(row) is False

    def test_fresh_queued_is_still_pending(self):
        """★ 刚开始的那几秒不能当残骸 —— 否则会放行发脏图。"""
        row = make_row({"queued": True, "requested": 0, "submitted": 0, "jobs": []},
                       updated_at=now_ts())
        assert _row_images_pending(row) is True
        assert _row_has_only_stale_image_marker(row) is False

    def test_boundary_uses_constant(self):
        """刚好超过阈值才算残骸。"""
        just_over = make_row({"queued": True, "jobs": []},
                             updated_at=now_ts() - STALE_IMAGE_MARKER_SECONDS - 5)
        just_under = make_row({"queued": True, "jobs": []},
                              updated_at=now_ts() - STALE_IMAGE_MARKER_SECONDS + 30)
        assert _row_has_only_stale_image_marker(just_over) is True
        assert _row_has_only_stale_image_marker(just_under) is False

    @pytest.mark.parametrize("images", [
        {"queued": True, "jobs": [{"id": 1}]},
        {"queued": True, "submitted": 3, "jobs": []},
        {"queued": True, "requested": 2, "jobs": []},
    ])
    def test_real_work_is_pending_forever(self, images):
        """真有提交痕迹的，挂多久都不当残骸 —— 可能真的还在跑。"""
        row = make_row(images, updated_at=hours_ago(70))
        assert _row_has_only_stale_image_marker(row) is False
        assert _row_images_pending(row) is True

    @pytest.mark.parametrize("images", [
        {"queued": False, "completed": True},
        None,
    ])
    def test_finished_is_neither(self, images):
        row = make_row(images, updated_at=hours_ago(70))
        assert _row_has_only_stale_image_marker(row) is False
        assert _row_images_pending(row) is False

    def test_non_succeeded_row_never_pending(self):
        """process_status 不是 succeeded 的件不该靠 images 判 pending。"""
        row = make_row({"queued": True, "jobs": [{"id": 1}]},
                       process_status="needs_review")
        assert _row_images_pending(row) is False


class TestRecomputeReleasesRun:
    def test_stale_marker_no_longer_pins_run_to_running(self):
        """★ 核心回归：挂了 70 小时的僵尸标记不能让 run 永远 running。"""
        run = make_run()
        rows = [
            make_row({"queued": True, "requested": 0, "submitted": 0, "jobs": []},
                     updated_at=hours_ago(70)),
            make_row({"queued": False, "completed": True},
                     process_status="succeeded", updated_at=hours_ago(70)),
            make_row(None, process_status="needs_review", updated_at=hours_ago(70)),
        ]
        _recompute(run, rows)
        assert run.status == "needs_review", (
            f"有 needs_review 的件时应进 needs_review，实际 {run.status}")
        assert run.finished_at is not None, "终态必须写 finished_at"

    def test_fresh_queued_still_pins_running(self):
        """★ 侧面约束：刚进队列（几秒内）必须保持 running，不许提前收尾。"""
        run = make_run()
        rows = [make_row({"queued": True, "requested": 0, "submitted": 0, "jobs": []},
                         updated_at=now_ts())]
        _recompute(run, rows)
        assert run.status == "running"
        assert run.finished_at is None

    def test_real_pending_images_still_pins_running(self):
        """真有图片在跑时，run 必须保持 running（别修过头）。"""
        run = make_run()
        rows = [make_row({"queued": True, "jobs": [{"id": 9}]},
                         updated_at=hours_ago(70))]
        _recompute(run, rows)
        assert run.status == "running"
        assert run.finished_at is None

    def test_all_succeeded_completes(self):
        run = make_run()
        rows = [make_row({"queued": False, "completed": True}, updated_at=hours_ago(70))]
        _recompute(run, rows)
        assert run.status == "completed"

    def test_running_item_still_pins_running(self):
        run = make_run()
        rows = [make_row(None, process_status="running", updated_at=hours_ago(70))]
        _recompute(run, rows)
        assert run.status == "running"
