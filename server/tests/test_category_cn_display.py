"""类目展示中文（2026-12-15）。

妙手类目树里有一批叶子的 `nameChinese` 本身就是英文（`name_cn == name`），
实测 111 个。负责人：「你这个都要显示中文啊」。
展示前过 `product_service.CATEGORY_CN_DISPLAY` 翻译；库里的真值不动
（类目树同步时妙手会把 name_cn 写回英文）。
"""
from __future__ import annotations

from services.product_service import CATEGORY_CN_DISPLAY, category_cn_display


def test_inline_roller_skating_is_chinese_now():
    assert category_cn_display("Inline & Roller Skating") == "直排轮滑鞋"


def test_chinese_names_pass_through_unchanged():
    assert category_cn_display("跑步鞋") == "跑步鞋"
    assert category_cn_display("轮滑鞋与溜冰鞋") == "轮滑鞋与溜冰鞋"


def test_unknown_english_name_is_left_as_is():
    assert category_cn_display("Some Unknown Category") == "Some Unknown Category"


def test_blank_is_blank():
    assert category_cn_display("") == ""
    assert category_cn_display(None) == ""


def test_translation_table_covers_the_full_english_set():
    # 2026-12-15 生产库实测：非中文 name_cn 的叶子 111 个
    assert len(CATEGORY_CN_DISPLAY) >= 111


def test_every_translation_is_chinese():
    import re

    for key, value in CATEGORY_CN_DISPLAY.items():
        assert re.search(r"[\u4e00-\u9fff]", value), f"{key} 的中文名里没有中文: {value}"
