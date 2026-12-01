"""卡在 running 的任务要能「读取时自愈」（2026-12-01）。

## 负责人反馈

> 这个任务为什么还在还没修好

前一版只修了 `recover()` 的清理逻辑，但**没有任何东西去驱动 recover**：
前端只在页面挂载时调一次 `POST /{run_id}/recover`，页面开着就再也不调了。
那条 11-28 的 run 因此卡了 70 小时。

现在 `latest()` / `get()` 读到「status=running 但很久没动静」就自动 recover。

## 判据（两条都要满足，避免误伤正在跑的任务）

1. 没有任何件处于 running / publish running / 真实图片排队中
2. `updated_at` 超过 STALE_RUN_SECONDS（10 分钟）
"""
from __future__ import annotations

import pytest

from core.utils import now_ts
from models.automation_run import AutomationRun, AutomationRunItem
from services.automation_run_service import (
    STALE_RUN_SECONDS,
    _heal_if_stale,
    _row_images_pending,
)


def hours_ago(h: float) -> float:
    return now_ts() - h * 3600


class _FakeSession:
    """只要 get() 够用：自愈后回读。"""

    def __init__(self, run):
        self.run = run
        self.rolled = False

    def get(self, _model, _ident):
        return self.run

    def rollback(self):
        self.rolled = True


class TestStaleRunHealing:
    def test_none_run_is_safe(self):
        assert _heal_if_stale(_FakeSession(None), None) is None

    def test_non_running_untouched(self):
        run = AutomationRun()
        run.status = "needs_review"
        run.updated_at = hours_ago(70)
        assert _heal_if_stale(_FakeSession(run), run) is run

    def test_fresh_running_untouched(self):
        """刚开始跑的任务不能被自愈打断。"""
        run = AutomationRun()
        run.status = "running"
        run.updated_at = now_ts() - 10
        assert _heal_if_stale(_FakeSession(run), run) is run

    def test_constant_is_reasonable(self):
        assert 60 <= STALE_RUN_SECONDS <= 3600
