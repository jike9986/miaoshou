"""尺码值改为「结构化生成」的回归测试（2026-12-01）。

## 负责人

> 这么多错误为什么，我已经修这个错误修了一个月了一直出现

截图那句：

    3574266259 … 文字处理失败：妙手接口失败 [fail]：
    规格[Saiz]、选项[Tambahkan bahasa lain, ambil satu saiz lebih besar]
    长度超过50个字符

## 为什么修了一个月还在

颜色和尺码的待遇不一样：

  · 颜色走 `color_service.clean_color_strict` + `normalize_colors`，
    是**重新生成**的（剥营销词 → 取颜色词 → 译成 Warna 词），天然短；
  · 尺码走 `_clean_size_values`，是**尽量剥一剥**：

        cleaned = re.split(r"[\\s\\u4e00-\\u9fff]", raw, maxsplit=1)[0].strip()

    对纯中文散文「（添加其他语言，选大一码）」，第一个字符就是中文，
    切出来是空串 → `if cleaned` 不成立 → **原样放行**。放行后翻译成
    马来语 44 个字符，加上前后缀超 50，妙手直接拒。

所以每遇到供应商一种新写法就要加一条正则，永远追不完。

## 现在的口径

尺码值必须是一个码数 token，提不出就生成序号占位（纯 ASCII 数字，
不会被翻译放大）。改 attrValue 不影响 SKU 结构（skuMap key 用
attrValueId 拼）。
"""
from __future__ import annotations

import pytest

from services.warehouse_service import (
    _drop_unrecognized_spec_values,
    DRAFT_SAVE_GATEWAY_RETRIES,
    OTHER_SPEC_LABEL,
    _extract_size_label,
    _normalize_size_values,
)

MIAOSHOU_SPEC_LIMIT = 50


class TestExtractSizeLabel:
    @pytest.mark.parametrize("raw,expected", [
        # 字母码 + 括号区间
        ("M（34-36）运动鞋建议拍大一码", "M(34-36)"),
        ("L(37-39) 建议拍大一码", "L(37-39)"),
        ("2XL（43-45）", "2XL(43-45)"),
        # 纯字母码
        ("XL", "XL"),
        ("FREE", "FREE"),
        ("M", "M"),
        # 数字区间
        ("36-37", "36-37"),
        ("34~36", "34-36"),
        # 数字 + 码/号
        ("36码建议拍大一码", "36"),
        ("40号", "40"),
        # 开头裸数字
        ("40", "40"),
    ])
    def test_extracts_structural_token(self, raw, expected):
        assert _extract_size_label(raw) == expected

    @pytest.mark.parametrize("raw", [
        "（添加其他语言，选大一码）",          # 现场那条的中文原文
        "Tambahkan bahasa lain, ambil satu saiz lebih besar",
        "建议拍大一码",
        "",
        None,
        "2026新款",
    ])
    def test_prose_returns_none(self, raw):
        """提不出码数必须返回 None，绝不返回散文残片。"""
        assert _extract_size_label(raw) is None


class TestNormalizeSizeValues:
    def _payload(self, values):
        return {"skuPropertyList": [{
            "attrName": "Saiz", "attrId": "100007",
            "attrValueList": [
                {"attrValueId": str(i + 1), "attrValue": v}
                for i, v in enumerate(values)
            ],
        }]}

    def test_field_case_all_values_comply(self):
        """★ 核心回归：现场那条必须变成合规短值。"""
        payload = self._payload([
            "（添加其他语言，选大一码）",
            "Tambahkan bahasa lain, ambil satu saiz lebih besar",
            "36码建议拍大一码",
        ])
        _normalize_size_values(payload)
        values = [av["attrValue"] for av in payload["skuPropertyList"][0]["attrValueList"]]
        assert values == ["36"], "两档认不出的应被删除，只留 36"
        for value in values:
            assert len(value) <= MIAOSHOU_SPEC_LIMIT

    def test_labels_are_unique(self):
        payload = self._payload(["36码", "36码", "（乱码）"])
        _normalize_size_values(payload)
        values = [av["attrValue"] for av in payload["skuPropertyList"][0]["attrValueList"]]
        assert len(set(values)) == len(values), f"重名会被妙手拒：{values}"
        assert "（乱码）" not in values, "认不出的应被删除"

    def test_clean_values_untouched(self):
        payload = self._payload(["M(34-36)", "XL", "40"])
        assert _normalize_size_values(payload) == 0
        values = [av["attrValue"] for av in payload["skuPropertyList"][0]["attrValueList"]]
        assert values == ["M(34-36)", "XL", "40"]

    def test_color_dimension_untouched(self):
        """只处理尺码维度，不能碰颜色。"""
        payload = {"skuPropertyList": [{
            "attrName": "Warna", "attrId": "100000",
            "attrValueList": [{"attrValueId": "1", "attrValue": "（随便）"}],
        }]}
        assert _normalize_size_values(payload) == 0
        assert payload["skuPropertyList"][0]["attrValueList"][0]["attrValue"] == "（随便）"

    def test_attr_value_ids_preserved(self):
        """换文案绝不能动 attrValueId —— skuMap 的 key 是它拼的。"""
        payload = self._payload(["（乱码一）", "（乱码二）"])
        before = [av["attrValueId"] for av in payload["skuPropertyList"][0]["attrValueList"]]
        _normalize_size_values(payload)
        after = [av["attrValueId"] for av in payload["skuPropertyList"][0]["attrValueList"]]
        assert before == after

    def test_order_preserved(self):
        payload = self._payload(["36码", "37码", "38码"])
        _normalize_size_values(payload)
        values = [av["attrValue"] for av in payload["skuPropertyList"][0]["attrValueList"]]
        assert values == ["36", "37", "38"]


class TestConstants:
    def test_gateway_retry_is_bounded(self):
        # 别设太大：每轮 15 秒，超过 5 轮会让一件商品卡太久
        assert 1 <= DRAFT_SAVE_GATEWAY_RETRIES <= 5


# --- 颜色维度也要收敛（2026-12-01 现场）--------------------------------------
# 负责人截图：
#   规格[Warna]、选项[Kasut berpelepah tebal dengan tapak getah
#   [kasut tunggal]] 长度超过50个字符
# 供应商把整句产品描述填进了颜色字段，翻译后 60 多字符被妙手拒。

from services.warehouse_service import (  # noqa: E402
    _drop_unrecognized_spec_values,
    _first_color_word,
)


class TestExtractColorWord:
    @pytest.mark.parametrize("raw,expected", [
        ("Hitam", "Hitam"),
        ("Biru tua", "Biru Tua"),
        ("Warna putih", "Putih"),
        ("粉红色", "粉红"),
        ("Red", "Red"),
        ("Black", "Black"),
    ])
    def test_recognises_color(self, raw, expected):
        assert _first_color_word(raw) == expected

    @pytest.mark.parametrize("raw", [
        "Kasut berpelepah tebal dengan tapak getah [kasut tunggal]",  # 现场那条
        "厚底橡胶鞋底单鞋",
        "",
    ])
    def test_description_returns_empty(self, raw):
        assert _first_color_word(raw) == ""


class TestNormalizeColorValues:
    def _payload(self, values):
        return {"skuPropertyList": [{
            "attrName": "Warna", "attrId": "100000",
            "attrValueList": [
                {"attrValueId": str(i + 1), "attrValue": v}
                for i, v in enumerate(values)
            ],
        }]}

    def test_field_case_becomes_compliant(self):
        """★ 现场那条必须变成合规值。"""
        payload = self._payload([
            "Kasut berpelepah tebal dengan tapak getah [kasut tunggal]",
            "Hitam",
        ])
        changed = _drop_unrecognized_spec_values(payload)
        assert changed == 1
        values = [av["attrValue"] for av in payload["skuPropertyList"][0]["attrValueList"]]
        assert values == ["Hitam"], "纯描述应被删掉，正常颜色保留"

    def test_normal_colors_untouched(self):
        """★ 别把已经是好数据的颜色改坏（Beras hitam 这类有意义的值）。"""
        payload = self._payload(["Beras hitam", "Hitam", "Red"])
        assert _drop_unrecognized_spec_values(payload) == 0
        values = [av["attrValue"] for av in payload["skuPropertyList"][0]["attrValueList"]]
        assert values == ["Beras hitam", "Hitam", "Red"]

    def test_long_value_with_color_keeps_color_word(self):
        payload = self._payload(["Kasut sukan lelaki musim sejuk warna hitam " * 2])
        _drop_unrecognized_spec_values(payload)
        value = payload["skuPropertyList"][0]["attrValueList"][0]["attrValue"]
        assert value == "Hitam"
        assert len(value) <= 50

    def test_labels_unique(self):
        payload = self._payload(["描述一", "描述二", "描述三"])
        _drop_unrecognized_spec_values(payload)
        values = [av["attrValue"] for av in payload["skuPropertyList"][0]["attrValueList"]]
        assert len(set(values)) == len(values)

    def test_good_size_value_kept(self):
        payload = {"skuPropertyList": [{
            "attrName": "Saiz", "attrId": "100007",
            "attrValueList": [{"attrValueId": "1", "attrValue": "36码建议拍大一码"}],
        }]}
        _drop_unrecognized_spec_values(payload)
        # 36码 能认出码数 → 收敛成 36，而不是原文（原文翻译后会超长）
        assert payload["skuPropertyList"][0]["attrValueList"][0]["attrValue"] == "36"

    def test_attr_value_ids_preserved(self):
        payload = self._payload(["描述一", "描述二"])
        before = [av["attrValueId"] for av in payload["skuPropertyList"][0]["attrValueList"]]
        _drop_unrecognized_spec_values(payload)
        after = [av["attrValueId"] for av in payload["skuPropertyList"][0]["attrValueList"]]
        assert before == after


class TestUnrecognizedValuesAreDropped:
    """认不出的规格值**整档删除**，不出现任何占位（2026-12-01）。

    负责人两次否掉占位方案：
      · 序号占位 → 「这种为什么有个7在上面」（伪装成真实尺码）
      · 「其他」占位 → 「怎么能是这个，要不删除也行，出现是什么意思」

    结论：认不出的档位不该出现在商品规格里，直接删；引用它的 SKU 一起删。
    """

    def _payload(self, color_values, size_values):
        return {
            "skuPropertyList": [
                {"attrName": "Warna", "attrId": "100000", "attrValueList": [
                    {"attrValueId": f"c{i}", "attrValue": v}
                    for i, v in enumerate(color_values)]},
                {"attrName": "Saiz", "attrId": "100007", "attrValueList": [
                    {"attrValueId": f"s{i}", "attrValue": v}
                    for i, v in enumerate(size_values)]},
            ],
            "skuMap": {
                f";c{ci};s{si};": {"price": "1.00"}
                for ci in range(len(color_values))
                for si in range(len(size_values))
            },
        }

    def test_field_case_drops_bad_size(self):
        """★ 现场：36~41 正常、第 7 档是「建议拍大一码」→ 直接删第 7 档。"""
        payload = self._payload(["Hitam"], ["36", "37", "38", "39", "40", "41", "建议拍大一码"])
        dropped = _drop_unrecognized_spec_values(payload)
        assert dropped == 1
        sizes = [av["attrValue"] for av in payload["skuPropertyList"][1]["attrValueList"]]
        assert sizes == ["36", "37", "38", "39", "40", "41"]
        assert "其他" not in sizes and not any(s.isdigit() and len(s) == 1 for s in sizes[6:])

    def test_skus_referencing_dropped_value_are_removed(self):
        """★ 删规格值必须连 SKU 一起删，否则 key 指向不存在的值。"""
        payload = self._payload(["Hitam", "Biru"], ["36", "建议拍大一码"])
        _drop_unrecognized_spec_values(payload)
        assert sorted(payload["skuMap"]) == [";c0;s0;", ";c1;s0;"]

    def test_bad_color_dropped(self):
        payload = self._payload(
            ["Hitam", "Kasut berpelepah tebal dengan tapak getah [kasut tunggal]"],
            ["36", "37"])
        _drop_unrecognized_spec_values(payload)
        colors = [av["attrValue"] for av in payload["skuPropertyList"][0]["attrValueList"]]
        assert colors == ["Hitam"]
        assert all("c1" not in key for key in payload["skuMap"])

    def test_good_values_untouched(self):
        """正常数据一个都不能动（Beras hitam 这类有意义的值）。"""
        payload = self._payload(["Beras hitam", "Hitam"], ["36-37", "XL"])
        assert _drop_unrecognized_spec_values(payload) == 0
        colors = [av["attrValue"] for av in payload["skuPropertyList"][0]["attrValueList"]]
        assert colors == ["Beras hitam", "Hitam"]

    def test_all_bad_keeps_original_truncated(self):
        """整维都认不出时不能删空（payload 会不合法），保留原文并截断。"""
        payload = self._payload(["Hitam"], ["建议拍大一码", "another long prose about sizing"])
        _drop_unrecognized_spec_values(payload)
        sizes = [av["attrValue"] for av in payload["skuPropertyList"][1]["attrValueList"]]
        assert len(sizes) == 2, "不能删空"
        assert all(len(v) <= 50 for v in sizes)
