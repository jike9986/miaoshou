"""两个自家任务抢同一批商品时要排队，不是整批判失败（2026-12-04）。

## 现场

负责人截图：68/68 件，失败 68，提示

    处理失败或结果未知，请先在采集箱核对：
    这件正在发布中，请等上一轮结束

查数据库：

    pub_e3a6cd553e0b  running  acc=14 shop=19897907  建于 17:26:35（发布任务）
    clm_e41c214b1948  failed   acc=14 shop=19897907  建于 17:28:09（认领，1 秒全败）

发布任务在跑同样的 68 件商品，认领两分钟后来抢同一批锁，
`core/locks.py` 的会话级互斥立刻返回 CONFLICT_BUSY，于是 68 件一秒全灭。

## 为什么这是结构问题

互斥本身**是对的** —— 同一件商品不能边发布边认领。错的是处置方式：
两个都是我们自己的任务，发布跑完锁自然释放，认领只要**排队等**就行，
不该把「等 3 分钟就会成功」的事报成「失败 68 件」推给人手工重试。

## 修法

识别 CONFLICT_BUSY（errors.busy 专用码，语义就是「等一会儿再试」）：

  · 不判失败、不推进 current_index
  · 写一条 stage=waiting_lock 的进度（界面能看到「正在等发布任务」）
  · 睡 10 秒重跑同一块，上限 10 分钟

上游错误绝不能当 BUSY 等 —— 等多久上游也不会好。
"""
from __future__ import annotations

import inspect

from core import errors
from services import claim_job_service


def test_busy_conflict_detected():
    exc = errors.busy("这件正在发布中，请等上一轮结束")
    assert claim_job_service._is_busy_conflict(exc) is True
    assert str(exc.code) == errors.CONFLICT_BUSY


def test_upstream_errors_are_not_busy():
    """上游/参数错误不能当 BUSY 等，等多久都不会好。"""
    for exc in (
        errors.unprocessable("妙手接口失败：下游服务响应超时"),
        errors.validation("参数错误"),
        ValueError("x"),
        RuntimeError("y"),
    ):
        assert claim_job_service._is_busy_conflict(exc) is False, type(exc).__name__


def test_busy_waits_instead_of_failing():
    """BUSY 分支必须 continue（重跑同一块），且不能落到 stop_after_chunk。"""
    src = inspect.getsource(claim_job_service)
    block = src.split("if _is_busy_conflict(exc):")[1].split("stop_after_chunk = True")[0]
    assert "continue" in block, "等锁后必须重跑同一块"
    assert "waited += BUSY_WAIT_STEP_SECONDS" in block
    assert "waiting_lock" in block, "要写进度让界面看到在等锁"


def test_busy_wait_is_bounded():
    """必须有时限，否则对面卡死会无限等。"""
    assert claim_job_service.BUSY_WAIT_MAX_SECONDS > 0
    assert claim_job_service.BUSY_WAIT_STEP_SECONDS > 0
    assert (claim_job_service.BUSY_WAIT_MAX_SECONDS
            > claim_job_service.BUSY_WAIT_STEP_SECONDS)


def test_busy_wait_does_not_advance_index():
    """等锁时不能推进 current_index，否则那一块被跳过了。"""
    src = inspect.getsource(claim_job_service)
    block = src.split("if _is_busy_conflict(exc):")[1].split("stop_after_chunk = True")[0]
    assert "batch.current_index =" not in block, (
        "等锁分支不该推进 current_index，否则重跑会跳过整块")