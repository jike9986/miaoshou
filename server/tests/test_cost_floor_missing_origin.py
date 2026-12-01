"""缺 originPrice 时抬价必须仍然生效（2026-12-01）。

## 现场

负责人：「我这几个采集到多个店铺的账号里面为什么一直卡住，单店铺就能上」

这跟店铺数**无关**。真因是那批商品的 `skuMap` 里没有 `originPrice`
（人民币拿货价），抬价函数逐个 SKU 走到：

    purchase = sku.get("originPrice")
    if purchase in (None, ""):
        continue          # ← 整件一个 SKU 都没改成功

于是函数返回 None，妙手拿到的一直是原价，每次都报：

    产品设置的本地展示价18.71PHP，无法覆盖产品基础成本
    (跨境物流运费+关税+增值税)：225.50PHP，售卖可能导致亏损

`MAX_COST_FLOOR_RETRIES = 12` 轮全部失败，一批 45 件全卡在这。
线上累计 45 次这个错误（acc=16 李小芳，PHP 菲律宾站）。

## 修法

`originPrice` 缺失时用当前价 × 汇率反推人民币基准，保证「微微上挑」
至少能生效一次；并叠加「抬到妙手报的成本线 + 0.01」的兜底。
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from services.carrier_service import (
    CLAIM_PRICE_BUMP,
    _raise_price_to_reported_floor,
)
from services.miaoshou import MiaoshouError

FIELD_MESSAGE = (
    "妙手接口失败 [fail]：产品设置的本地展示价18.71PHP，"
    "无法覆盖产品基础成本(跨境物流运费+关税+增值税)："
    "225.50PHP，售卖可能导致亏损"
)


def make_exc(message: str = FIELD_MESSAGE) -> MiaoshouError:
    return MiaoshouError(message, kind="error")


def make_payload(price: str = "18.71", origin: str | None = "15.85",
                 site: str = "PH") -> dict:
    sku = {"price": price, "priceIncludeVat": price}
    if origin is not None:
        sku["originPrice"] = origin
    return {"site": site, "priceCurrency": "PHP", "skuMap": {"k1": sku}}


class TestMissingOriginPrice:
    @pytest.mark.parametrize("origin", [None, "", "0"])
    def test_still_raises_without_origin_price(self, origin):
        """★ 核心回归：没有拿货价也必须能抬到成本线以上。"""
        payload = make_payload(origin=origin)
        result = _raise_price_to_reported_floor(payload, make_exc())
        assert result is not None, "缺 originPrice 时不能静默放弃"
        new_price = Decimal(payload["skuMap"]["k1"]["price"])
        assert new_price > Decimal("225.50"), (
            f"必须抬到成本线 225.50 以上，实际 {new_price}")

    def test_with_origin_price_unchanged_behaviour(self):
        """有拿货价时行为不变（回归保护）。"""
        payload = make_payload(origin="15.85")
        result = _raise_price_to_reported_floor(payload, make_exc())
        assert result is not None
        assert Decimal(payload["skuMap"]["k1"]["price"]) > Decimal("225.50")

    def test_bump_only_when_floor_not_needed(self):
        """拿货价够高时只做微微上挑，不抬到成本线。"""
        # 23 CNY × 1.18 = 27.14 CNY ÷ 0.1044 = 259.96 PHP > 225.50
        payload = make_payload(price="18.71", origin="23")
        result = _raise_price_to_reported_floor(payload, make_exc())
        assert result is not None
        assert result["usedFloor"] is False, "够高时不该抬到成本线"
        assert result["bumpRatio"] == str(CLAIM_PRICE_BUMP)
        assert Decimal(result["newPrice"]) > Decimal("225.50")

    def test_no_cost_floor_message_returns_none(self):
        """别的原因导致的失败不该被当成抬价场景。"""
        payload = make_payload(origin=None)
        assert _raise_price_to_reported_floor(
            payload, make_exc("妙手接口失败 [fail]：标题不能为空")) is None

    def test_zero_price_untouched(self):
        """价格为 0 的 SKU 不动（没有意义，且可能掩盖真实数据问题）。"""
        payload = make_payload(price="0", origin=None)
        assert _raise_price_to_reported_floor(payload, make_exc()) is None

    def test_other_sites_also_work(self):
        """菲律宾只是现场暴露的那个站，别的站同样要能抬。"""
        for site in ("MY", "TH", "VN", "SG"):
            payload = make_payload(origin=None, site=site)
            result = _raise_price_to_reported_floor(payload, make_exc())
            assert result is not None, f"{site} 站缺 originPrice 时抬价失效"
