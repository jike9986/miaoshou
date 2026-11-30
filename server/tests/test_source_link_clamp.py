"""公共箱写入前的字段夹取（2026-11-30）。

`clm_051734c20ebd` 480 件跑 77 分钟后全失败，日志：

    editCommonCollectBoxDetail.sourceAttrs[21].value 长度不能超过255个字符

旧载体是历史上采集的，某条规格值超长。`override_common_box_source` 是
整份回写，上游对**所有**字段一起校验，于是「只想改 sourceList」也会
被这条脏数据拦死 —— 一件能拖 25 分钟。
"""
from __future__ import annotations

from services.source_link import (
    COMMON_BOX_ATTR_VALUE_MAX,
    _clamp_attr_values,
)


class TestClampAttrValues:
    def test_long_source_attr_is_truncated(self):
        edit = {"sourceAttrs": [
            {"name": "颜色", "value": "短值"},
            {"name": "描述", "value": "长" * 400},
        ]}
        clamped = _clamp_attr_values(edit)
        assert clamped == 1
        assert edit["sourceAttrs"][0]["value"] == "短值"
        assert len(edit["sourceAttrs"][1]["value"]) == COMMON_BOX_ATTR_VALUE_MAX

    def test_exactly_at_limit_is_untouched(self):
        value = "a" * COMMON_BOX_ATTR_VALUE_MAX
        edit = {"sourceAttrs": [{"name": "x", "value": value}]}
        assert _clamp_attr_values(edit) == 0
        assert edit["sourceAttrs"][0]["value"] == value

    def test_sku_map_values_are_clamped(self):
        edit = {"skuMap": {"k1": {"title": "长" * 300, "stock": 10}}}
        clamped = _clamp_attr_values(edit)
        assert clamped == 1
        assert len(edit["skuMap"]["k1"]["title"]) == COMMON_BOX_ATTR_VALUE_MAX
        # 非字符串字段不受影响
        assert edit["skuMap"]["k1"]["stock"] == 10

    def test_sku_attrs_are_clamped(self):
        edit = {"skuMap": {"k1": {"attrs": [{"name": "颜色", "value": "长" * 500}]}}}
        clamped = _clamp_attr_values(edit)
        assert clamped == 1
        assert len(edit["skuMap"]["k1"]["attrs"][0]["value"]) == COMMON_BOX_ATTR_VALUE_MAX

    def test_missing_fields_are_safe(self):
        assert _clamp_attr_values({}) == 0
        assert _clamp_attr_values({"sourceAttrs": None}) == 0
        assert _clamp_attr_values({"sourceAttrs": [None, "x", 1]}) == 0
        assert _clamp_attr_values({"skuMap": {"k": "not-a-dict"}}) == 0

    def test_source_list_is_not_touched(self):
        """只夹规格值，货源链接本身不许动（否则改链接就白改了）。"""
        url = "https://detail.1688.com/offer/844879486343.html"
        edit = {"sourceList": [{"sourceItemUrl": url}]}
        _clamp_attr_values(edit)
        assert edit["sourceList"][0]["sourceItemUrl"] == url
