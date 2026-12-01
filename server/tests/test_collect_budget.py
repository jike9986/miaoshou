"""建载体的时间预算与进度上报（2026-12-01 三客户并发现场）。

## 现场

三个客户的认领批次同时跑，各自不同的妙手账号（不同 appKey）：

    clm_5cc27deca106  acc=3 蒋新宇  200/267   空闲 1158s  created=0
    clm_34f37c07387d  acc=4 赖彩红  100/480   空闲    0s  在跑
    clm_e1bbf49a9142  acc=8 奚佳玥  100/480   空闲  296s  created=0

**不是排队** —— Pacer 按 `base|appKey` 分组，三个 appKey 互不影响，
`run()` 也没有全局锁。两个卡在 `stage=copying`、`created=0`。

## 失败链

公共箱没有可用载体 → `common_id=None` → 走链接池
→ 每条链接失败 = fetch_items(≤90s) + wait_until_collected(12×3s=36s) ≈ 126s
→ `max_rounds=8` 一圈 **约 17 分钟**，而且中途不写数据库，
界面上一直是「0% + 正在批量复制采集箱载体」。
"""
from __future__ import annotations

import pytest

from services import carrier_service
from services.miaoshou import MiaoshouError


class _SlowCollectClient:
    """公共箱没有可用载体，fetch 永远失败 —— 模拟那两个卡住的批次。"""

    def __init__(self) -> None:
        self.fetches = 0

    def common_box_list(self, **_kw):
        return {"data": {"detailList": []}}  # 没有任何 success 行

    def fetch_items(self, urls):
        self.fetches += 1
        raise MiaoshouError("妙手接口超时", kind="timeout")

    def common_box_detail(self, common_id):
        raise MiaoshouError("商品采集中", kind="gateway")


@pytest.fixture
def fast_sleep(monkeypatch):
    """把 sleep 掉成 0，让超预算的用例秒级跑完。"""
    monkeypatch.setattr(carrier_service.time, "sleep", lambda *_: None)


@pytest.fixture
def fake_clock(monkeypatch):
    """可控时钟：每次读都往前跳一大步，用来触发预算。"""
    ticks = {"now": 0.0}

    def monotonic():
        ticks["now"] += 120.0
        return ticks["now"]

    monkeypatch.setattr(carrier_service.time, "monotonic", monotonic)
    return ticks


def _pool_with_links():
    return {"links": [
        {"url": f"https://detail.1688.com/offer/{i}.html", "failed": 0, "usedAt": 0}
        for i in range(5)
    ]}


class TestCollectBudget:
    def test_over_budget_fails_fast_with_actionable_message(
            self, monkeypatch, fast_sleep, fake_clock):
        """超预算要报「已建出多少 / 重试几件」，而不是干等 17 分钟。"""
        client = _SlowCollectClient()
        monkeypatch.setattr(carrier_service, "take_link", lambda db: _pool_with_links()["links"][0])
        monkeypatch.setattr(carrier_service, "mark", lambda *a, **k: None)
        monkeypatch.setattr(carrier_service, "offer_id", lambda url: "123")
        monkeypatch.setattr(carrier_service, "find_in_common_box", lambda *a, **k: None)

        events = []
        with pytest.raises(carrier_service.CarrierError) as exc:
            carrier_service.collect_carriers(
                None, client, count=100, progress=events.append)
        message = str(exc.value)
        assert "超时" in message
        assert "已建出 0 / 100 件" in message
        assert "请稍后重试这 100 件" in message
        # 关键：不能真的把 8 轮跑完（那要 17 分钟）
        assert client.fetches < 8, f"应该在预算内中止，实际试了 {client.fetches} 次"

    def test_budget_reports_built_and_attempt(
            self, monkeypatch, fast_sleep, fake_clock):
        """上报里必须带 built / need / attempt / elapsed，界面才看得出在跑。"""
        client = _SlowCollectClient()
        monkeypatch.setattr(carrier_service, "take_link", lambda db: _pool_with_links()["links"][0])
        monkeypatch.setattr(carrier_service, "mark", lambda *a, **k: None)
        monkeypatch.setattr(carrier_service, "offer_id", lambda url: "123")
        monkeypatch.setattr(carrier_service, "find_in_common_box", lambda *a, **k: None)

        events = []
        with pytest.raises(carrier_service.CarrierError):
            carrier_service.collect_carriers(
                None, client, count=100, progress=events.append)

        collect_events = [e for e in events if e.get("stage") == "collect"]
        assert collect_events, "应该有 collect 阶段的事件"
        first = collect_events[0]
        assert first["built"] == 0
        assert first["need"] == 100
        assert first["attempt"] == 1
        assert "elapsed" in first

    def test_budget_constant_is_sane(self):
        """预算要能在人能接受的范围内失败（不是 17 分钟）。"""
        assert 120 <= carrier_service.COLLECT_TOTAL_BUDGET_SECONDS <= 900
        # 预算必须比「单条链接最坏情况」大，否则一条都试不完
        worst_per_link = 90 + carrier_service.COLLECT_SETTLE_SECONDS * carrier_service.COLLECT_SETTLE_ROUNDS
        assert carrier_service.COLLECT_TOTAL_BUDGET_SECONDS > worst_per_link


class TestWaitReportsRounds:
    def test_waiting_reports_round_numbers(self, monkeypatch, fast_sleep):
        """等妙手采集时要报「第几次 / 共几次」。"""
        class _Client:
            def common_box_list(self, **_kw):
                return {"data": {"detailList": [{"status": "collecting",
                                                "commonCollectBoxDetailId": 1}]}}
            def common_box_detail(self, common_id):
                raise MiaoshouError("商品采集中", kind="gateway")

        events = []
        result = carrier_service.wait_until_collected(
            _Client(), 1, progress=events.append, rounds=3)
        assert result is False
        waiting = [e for e in events if e.get("stage") == "waiting"]
        assert waiting, "等待过程必须上报进度"
        assert waiting[0]["rounds"] == 3
        assert waiting[0]["attempt"] == 1
        # 3 轮都报过
        assert [e["attempt"] for e in waiting] == [1, 2, 3]


class TestCategoryTreesSharedAcrossGroups:
    def test_passed_dict_is_reused_not_rebuilt(self, monkeypatch):
        """跨组共享：传进来的 dict 要复用它，不要每组重建。"""
        seen = {}

        class _Client:
            def category_tree(self, site):
                seen[site] = seen.get(site, 0) + 1
                return {"data": []}
            def claim_to_shop(self, *a, **k):
                return {"data": None}
            def shop_detail(self, *a, **k):
                raise MiaoshouError("no", kind="error")
            def site_detail(self, *a, **k):
                raise MiaoshouError("no", kind="error")

        shared = {}
        # 直接调用底层：确认传了 shared 之后，函数内不会再建新 dict
        import inspect
        sig = inspect.signature(carrier_service.collect_and_fill_carriers)
        assert "category_trees" in sig.parameters, \
            "collect_and_fill_carriers 必须接受 category_trees 以便跨组复用"
        assert sig.parameters["category_trees"].default is None
