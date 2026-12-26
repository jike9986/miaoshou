"""认领/发布写入阶段：单件瞬时失败原地重试（2026-12-26）。

## 事故背景（负责人原话）

「第一个软件采集认领的时候我看到 200 或者其他 300 或者几百的时候会卡住为什么，
其次每次一认领多的就会错误，能不能不要报错一次认领完」

线上证据（clm_7e3eb01f401a，784 件，账号 52）：

    15:26:34  起跑
    16:05:46  妙手连续传输失败 → 熔断 60 秒（约 2 分钟无进展）
    16:09:52  4 件在抖动窗口里写入失败（RemoteProtocolError / 连不上）
              → 这 4 件 certain=False → 整块判「结果未知」→ 整批停
    结果      700/784 · 成功 696 · 失败 4 · 剩下 84 件 pending

修复：`collect_and_fill_carriers` 的消费端对**单件**的瞬时失败原地重试
（最多 `CARRIER_ITEM_RETRY_ROUNDS` 轮，停顿跟着熔断器走）。

安全前提：载体草稿已经建出来了（carrier_created 已上报并落库），重试只是
往**同一个草稿**再写一次；`save_shop_collect_item_info` 是覆盖写、
`claim_to_shop` 绑店幂等 —— 不会多出草稿，不会脏数据。
业务错误（字段超长 / 类目不存在 / 价格盖不住成本）重试一万次也一样，立刻放弃。
"""

from __future__ import annotations

import inspect

from services import carrier_service


def _patch_pipeline(monkeypatch, fill, events):
    """把复制/写入两段都换成假的，只测消费端的重试逻辑。"""

    def collect(_db, _client, *, count, progress, on_carrier, **_kwargs):
        for detail_id in range(100, 100 + count):
            on_carrier(detail_id)

    monkeypatch.setattr(carrier_service, "target_warehouse_id", lambda *_: "w1")
    monkeypatch.setattr(carrier_service, "collect_carriers", collect)
    monkeypatch.setattr(carrier_service, "fill_carriers", fill)
    # 停顿别真睡
    monkeypatch.setattr(carrier_service, "_retry_pause_seconds", lambda *_: 0.0)
    monkeypatch.setattr(carrier_service, "_sleep_unless_paused", lambda *a: False)


def test_item_transient_failure_is_retried_in_place(monkeypatch):
    """单件写入遇到 RemoteProtocolError：重试一次就成功了，整批不报错。"""
    attempts = []

    def fill(_client, carriers, _payloads, *, progress, **_kwargs):
        detail_id = carriers[0]
        attempts.append(detail_id)
        if len(attempts) == 1:
            return {"saved": [], "savedSources": [],
                    "failures": [f"{detail_id}: 请求妙手接口失败：RemoteProtocolError"],
                    "failureDetails": [{
                        "detailId": str(detail_id), "certain": False,
                        "reason": "请求妙手接口失败：RemoteProtocolError"}],
                    "priceAdjustments": []}
        return {"saved": [detail_id], "savedSources": [0], "failures": [],
                "failureDetails": [], "priceAdjustments": []}

    events: list[dict] = []
    _patch_pipeline(monkeypatch, fill, events)
    result = carrier_service.collect_and_fill_carriers(
        None, object(), payloads=[{}], shop_id=9, progress=events.append)

    assert attempts == [100, 100], "瞬时失败必须原地重试同一件"
    assert result["saved"] == [100]
    assert result["failureDetails"] == []
    assert any(event.get("stage") == "fill_retry" for event in events)


def test_item_business_failure_is_not_retried(monkeypatch):
    """业务错误（字段超长）不重试：重试一万次也一样，白等没意义。"""
    attempts = []

    def fill(_client, carriers, _payloads, *, progress, **_kwargs):
        detail_id = carriers[0]
        attempts.append(detail_id)
        return {"saved": [], "savedSources": [],
                "failures": [f"{detail_id}: 尺寸缺失"],
                "failureDetails": [{
                    "detailId": str(detail_id), "certain": True,
                    "reason": "尺寸缺失"}],
                "priceAdjustments": []}

    events: list[dict] = []
    _patch_pipeline(monkeypatch, fill, events)
    result = carrier_service.collect_and_fill_carriers(
        None, object(), payloads=[{}], shop_id=9, progress=events.append)

    assert attempts == [100]
    assert result["saved"] == []
    assert result["failureDetails"][0]["certain"] is True
    assert not any(event.get("stage") == "fill_retry" for event in events)


def test_item_retry_gives_up_after_bounded_rounds(monkeypatch):
    """一直失败就放弃，不能无限重试把批次挂死。"""
    attempts = []

    def fill(_client, carriers, _payloads, *, progress, **_kwargs):
        detail_id = carriers[0]
        attempts.append(detail_id)
        return {"saved": [], "savedSources": [],
                "failures": [f"{detail_id}: 妙手接口超时"],
                "failureDetails": [{
                    "detailId": str(detail_id), "certain": False,
                    "reason": "妙手接口超时"}],
                "priceAdjustments": []}

    events: list[dict] = []
    _patch_pipeline(monkeypatch, fill, events)
    result = carrier_service.collect_and_fill_carriers(
        None, object(), payloads=[{}], shop_id=9, progress=events.append)

    assert len(attempts) == carrier_service.CARRIER_ITEM_RETRY_ROUNDS + 1
    assert result["saved"] == []
    assert result["failureDetails"][0]["certain"] is False


def test_retry_helpers_exist():
    """源码级：重试判定与「暂停能打断等待」两个帮手必须在。"""
    src = inspect.getsource(carrier_service.collect_and_fill_carriers)
    assert "_fill_attempt_retryable(" in src
    assert "_sleep_unless_paused(" in src
    assert '"stage": "fill_retry"' in src
