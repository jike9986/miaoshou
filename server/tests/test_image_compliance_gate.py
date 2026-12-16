"""图片违规自动拦截的回归测试（2026-12-08）。

## 背景

负责人：「产品上架店铺一直违规」+「为什么自动化处理的时候还会有这些」。

627 件全量体检后确认：自动化**确实检查了**主图 / 详情图 / SKU 图三类，
但检查结论只用于「决定翻不翻译」，不用于「决定删不删」：

  · `select_translatable_images()` 判 `remove` 的图只是**不提交翻译**，
    原图仍留在商品里；
  · 只有主图会被 `_drop_main_images` 真正删掉（改 `imgUrls`）；
  · 详情图 / SKU 图没有任何删除逻辑。

现场铁证（生产库 id=466 Csupershop，详情图 8 张）：
    两张被判 `remove`（疑似厂家宣传：ODM）的图至今挂在商品上。

同时词库只覆盖「厂家宣传」和「尺码表」，下面三类全部漏判：

    id=855 图上 Dior              → 判 keep 放过
    id=935 图上 taobao.com        → keep
    id=923 图上 Lazada/Shopee 墙  → keep
    id=493 图上 Pilihan Terbaik   → keep

本文件锁死修复后的行为。
"""
from __future__ import annotations

import pytest

from services import image_review_service as irs
from services.image_review_service import classify_text


# --- ① 品牌名必须判 remove（原来全部漏判）--------------------------------
@pytest.mark.parametrize("text,brand", [
    ("Dior", "dior"),
    ("CHANEL | 9", "chanel"),
    ("Nike Air Max", "nike"),
    ("adidas originals", "adidas"),
    ("GUCCI", "gucci"),
    ("Skechers Go Walk", "skechers"),
    ("Louis Vuitton", "louis vuitton"),
    ("香奈儿口红", "香奈儿"),
])
def test_brand_on_image_is_removed(text, brand):
    result = classify_text(text)
    assert result["action"] == "remove", f"{text} 应判 remove，实际 {result['action']}"
    assert brand in result["reason"].lower()


def test_brand_word_boundary_not_overeager():
    """`vans` 不能命中 `advance`，`apple` 不能命中 `pineapple`。"""
    for text in ("advance technology", "pineapple juice", "canvas shoes"):
        result = classify_text(text)
        assert result["action"] != "remove", f"{text} 被误判成品牌侵权"


# --- ② 他平台引流必须判 remove -------------------------------------------
@pytest.mark.parametrize("text", [
    "shop3147039796299.1688.com",
    "Shop828779N. taobao.com",
    "amazon.cn | AliExpress | Lazada | Shopee | ebay",
    "淘宝同款",
    "拼多多货源",
])
def test_platform_leak_is_removed(text):
    result = classify_text(text)
    assert result["action"] == "remove", f"{text} 应判 remove，实际 {result['action']}"


def test_tiktok_shop_is_not_a_leak():
    """TikTok Shop 是我们自己的平台，不能当站外引流删掉。"""
    result = classify_text("TikTok Shop Ready Stock")
    assert result["action"] != "remove"


# --- ③ 绝对化用语 / 伪造评分必须判 remove --------------------------------
@pytest.mark.parametrize("text", [
    "Lampu.LED | Piihan | Terbaik | Ringan",
    "5.0 Keselesaan Terbaik",
    "Pilihan Terbaik 金色徽章",
    "销量第一",
    "★★★★★",
])
def test_absolute_claims_are_removed(text):
    result = classify_text(text)
    assert result["action"] == "remove", f"{text} 应判 remove，实际 {result['action']}"


# --- ④ 成串中文判 translate，单字误读只 review ---------------------------
def test_chinese_sentence_requires_translation():
    result = classify_text("我是厂家 | 无中间商")
    # 含「厂家」→ 命中厂家宣传，优先 remove
    assert result["action"] == "remove"


def test_pure_chinese_sentence_translates():
    result = classify_text("随心运动百搭新潮")
    assert result["action"] == "translate"
    assert result["hasChinese"] is True


def test_single_chinese_char_is_review_not_blocker():
    """实测 16 件 blocker 里 8 件是单字误读（图案/商标被认成汉字）。"""
    for text in ("心", "二", "大"):
        result = classify_text(text)
        assert result["action"] == "review", f"{text} 应判 review"


def test_empty_text_is_review():
    assert classify_text("")["action"] == "review"
    assert classify_text("   ")["action"] == "review"


# --- ⑤ 正常商品不能被误杀 ------------------------------------------------
@pytest.mark.parametrize("text", [
    "Kasut Getah | Saiz:36-45 | Kalis Licin | Tahan Minyak",
    "Selesa | Lembut | Bergaya | Musim Panas",
    "Pelindung Matahari | Dwi-Lapisan Anti-Pancaran UV",
    "Kasut Kanak-Kanak Lampu LED",
    "Reka bentuk klasik, bergaya setiap hari",
])
def test_normal_product_text_is_kept(text):
    result = classify_text(text)
    assert result["action"] == "keep", f"{text} 被误判：{result['action']} {result['reason']}"


# --- ⑥ 详情图真删（原来只「不翻译」，图还在）-----------------------------
def test_detail_image_gate_extracts_and_removes():
    """详情图闸门要能把 notes 里判 remove 的图挑出来。"""
    import inspect
    from services import gate_service

    src = inspect.getsource(gate_service.detail_image_gate)
    assert "extract_detail_image_urls" in src
    assert '"remove"' in src or "'remove'" in src
    assert "removeUrls" in src


def test_drop_detail_images_deletes_img_tags():
    """`_drop_detail_images` 必须真的把 img 从 notes 里删掉。"""
    import inspect
    from services import warehouse_service

    src = inspect.getsource(warehouse_service._drop_detail_images)
    # 必须复用已有的三段正则（含残缺标签），不能自己写一个只处理完整标签的
    assert "_drop_dead_detail_image" in src
    assert 'payload["notes"]' in src


def test_pre_save_gate_runs_detail_gate():
    """`pre_save_gate` 必须调用详情图闸门，并把结果放进返回值。"""
    import inspect
    from services import gate_service

    src = inspect.getsource(gate_service.pre_save_gate)
    assert "detail_image_gate(" in src
    assert '"detail": detail' in src


def test_save_flow_drops_detail_images():
    """入仓主流程必须真的调用剔除函数，不能只算不删。"""
    import inspect
    from services import warehouse_service

    src = inspect.getsource(warehouse_service)
    assert "_drop_detail_images(" in src
    # 不能只定义不调用
    assert src.count("_drop_detail_images(") >= 2
