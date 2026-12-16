"""季节属性 valueId（2026-12-16）。

现场：3611904969「运动鞋女2026冬季新款…」处理失败：

    文字处理失败：妙手接口失败 [fail]：产品属性【季节】不支持自定义输入

妙手草稿里 season 属性是 {"valueName": "Musim Luluh", "valueId": null} ——
翻译把正确的「Musim Luruh」（秋季）翻成了 Musim Luluh，旧映射表只认精确的
musim luruh → valueId 留空 → 妙手当「自定义输入」拒掉。

修法：season_option_id 除了精确名还认中文原文 + difflib 最近邻。
认领路径（carrier_service.adapt_payload）本来就有这条映射，
文字处理路径（warehouse_service._save_processed_draft）2026-12-16 补上。
"""
from __future__ import annotations

from services.carrier_service import (
    SEASON_VALUE_IDS,
    normalize_season_attributes,
    season_option_id,
)


def test_exact_malay_names_still_work():
    assert season_option_id("Musim Bunga") == SEASON_VALUE_IDS["musim bunga"]
    assert season_option_id("musim luruh") == SEASON_VALUE_IDS["musim luruh"]
    assert season_option_id("Semua Musim") == SEASON_VALUE_IDS["semua musim"]


def test_typo_from_translation_still_matches():
    # 现场值（翻译写错）：Musim Luluh ≠ Musim Luruh
    assert season_option_id("Musim Luluh") == SEASON_VALUE_IDS["musim luruh"]


def test_chinese_original_names_work():
    assert season_option_id("秋季") == SEASON_VALUE_IDS["musim luruh"]
    assert season_option_id("冬季") == SEASON_VALUE_IDS["musim sejuk"]
    assert season_option_id("四季") == SEASON_VALUE_IDS["semua musim"]


def test_unknown_season_is_not_guessed():
    assert season_option_id("某个不存在的东西") == ""
    assert season_option_id("") == ""
    assert season_option_id(None) == ""


def test_normalize_fills_value_id_in_place():
    payload = {"productAttributes": [
        {"attributeId": "100397", "attributeValues": [
            {"valueName": "Musim Luluh", "valueId": None}]},
        {"attributeId": "100445", "attributeValues": [
            {"valueName": "Uniseks", "valueId": "1001452"}]},
    ]}
    assert normalize_season_attributes(payload) == 1
    assert payload["productAttributes"][0]["attributeValues"][0]["valueId"] == "1003131"
    # 别的属性不动
    assert payload["productAttributes"][1]["attributeValues"][0]["valueId"] == "1001452"


def test_existing_value_id_is_untouched():
    payload = {"productAttributes": [
        {"attributeId": "100397", "attributeValues": [
            {"valueName": "Musim Luluh", "valueId": "999"}]}]}
    assert normalize_season_attributes(payload) == 0
    assert payload["productAttributes"][0]["attributeValues"][0]["valueId"] == "999"


def test_non_dict_payload_is_safe():
    assert normalize_season_attributes(None) == 0
    assert normalize_season_attributes("x") == 0
