"""认领超时必须先核对草稿，不能盲目重试（2026-12-04）。

## 负责人原话

「我需要的是底层源码修复而不是补丁打补丁，我需要你给我保证下次不会
报错了才行」。

## 结构性缺陷（不是偶发 bug）

`claim_common_to_platform`（认领）是**非幂等**操作：调一次就多一份草稿。
但原来的流程在它超时后，直接 `deferred += 1` 排到队尾重试 ——
**拿非幂等操作赌运气**：

  · 真没建成 → 重试正好
  · 建成了但响应没回来 → 重试多出一份重复草稿

两种情况分辨不了，于是只能告诉用户「结果未知，请先核对采集箱」。
用户看到的就是截图里那种：

    部分失败 · 68/68 件 · 成功 66 · 失败 2
    结果未知，请先核对采集箱：妙手接口失败：下游服务响应超时

反复出现、每次都要求人去做机器本该做的判断。

## 修法

`_reconcile_claimed_draft()`：超时后先去采集箱核对（草稿异步落库，
等几秒就能看到）。结论只有两种，都是确定的：

  · 找到新草稿 → 认领其实成功了，采用它，不再重试
  · 等待多轮仍没有 → 确实没生效，重试是安全的

「结果未知」这个状态从此不出现在流程里。
"""
from __future__ import annotations

import inspect

from services import carrier_service


def test_reconcile_runs_before_any_retry_on_timeout():
    """超时分支里必须先核对，核对不到才允许 deferred 重试。"""
    src = inspect.getsource(carrier_service.collect_carriers)
    timeout_block = src.split("if claimed_error is not None:")[1].split("continue")[0]
    assert "_reconcile_claimed_draft" in timeout_block, (
        "超时后必须先核对草稿，不能直接重试")
    assert "deferred += 1" in timeout_block, "核对不到才允许排尾重试"


def test_reconcile_recovers_success_without_retry():
    """核对到草稿时要按成功处理，且不进 deferred。"""
    src = inspect.getsource(carrier_service.collect_carriers)
    assert "returned_ids = [recovered]" in src
    assert "copy_reconciled" in src, "要上报核对成功的事件，界面能看出来"


def test_invalid_receipt_also_reconciled():
    """回执不完整同样先核对，不能盲目重试。"""
    src = inspect.getsource(carrier_service.collect_carriers)
    receipt_block = src.split("if invalid_receipt:")[1].split("continue")[0]
    assert "_reconcile_claimed_draft" in receipt_block


def test_no_more_ask_user_to_check_collect_box():
    """核对过的结论是确定的，不该再让用户「先核对采集箱」。"""
    src = inspect.getsource(carrier_service.collect_carriers)
    assert "请先到采集箱核对是否已经建出草稿" not in src, (
        "已经由机器核对过，不该把判断推回给用户")
    assert "可安全重试" in src


def test_reconcile_returns_none_without_baseline():
    """没有基线快照时不能瞎猜，返回 None 交给调用方按未知处理。"""
    class _NoClient:
        def collect_box_list(self, **_kw):
            return {"data": {"detailList": []}}

    assert carrier_service._reconcile_claimed_draft(
        _NoClient(), 1, None) is None


def test_reconcile_polls_until_draft_appears():
    """草稿晚几秒出现也要能等到（异步落库）。"""
    calls = {"n": 0}

    class _Client:
        def collect_box_list(self, **_kw):
            calls["n"] += 1
            if calls["n"] < 3:
                return {"data": {"detailList": []}}
            return {"data": {"detailList": [
                {"collectBoxDetailId": "999", "commonCollectBoxDetailId": "555"},
            ]}}

    # delay=0 让测试不真的睡
    got = carrier_service._reconcile_claimed_draft(
        _Client(), 555, {1, 2}, rounds=5, delay=0)
    assert got == 999, "第 3 轮才出现的草稿也应该被核出来"