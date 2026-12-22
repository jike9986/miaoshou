"""「产品含有违禁词(taobao,Taobao)」：词库缺 淘宝/taobao + 译后没再清一次。

现场 2026-12-16：pid 930（detail 3574254857）/ pid 1074（detail 3606986357）
源标题是中文「…淘宝爆款」/「…爆款淘宝」。词库里只有「淘宝同款」没有「淘宝」，
标题清洗在翻译**之前**跑 → 中文没删掉 → 翻译成 "produk popular di Taobao."
→ 妙手发布校验拒：「产品含有违禁词(taobao,Taobao)」。

修法：
  1. SEED_WORDS 补「淘宝 / 淘宝网 / 天猫 / taobao / tmall」（中英两种写法都列）；
  2. 翻译合并后再按词库清一次标题（译文里的外语写法也能删掉）。
"""
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from models.violation_word import ViolationWord
from services import word_service


def test_seed_words_cover_taobao_in_both_languages() -> None:
    normalized = {word_service.normalize(word) for word in word_service.SEED_WORDS}
    for word in ("淘宝", "淘宝网", "天猫", "taobao", "tmall"):
        assert word_service.normalize(word) in normalized, f"SEED_WORDS 缺 {word}"


def test_chinese_title_drops_taobao_before_translation() -> None:
    words = [(word_service.normalize(word), "remove")
             for word in ("淘宝", "淘宝网", "天猫", "taobao", "tmall")]
    cleaned, removed = word_service.clean_title("劳保高筒雨鞋迷彩男士牛筋底防水耐磨水鞋加绒保暖鞋爆款淘宝", words)
    assert "淘宝" not in cleaned
    assert removed == ["淘宝"]


def test_translated_title_drops_taobao_residue() -> None:
    words = [(word_service.normalize(word), "remove")
             for word in ("淘宝", "淘宝网", "天猫", "taobao", "tmall")]
    cleaned, removed = word_service.clean_title(
        "Kasut hujan dewasa untuk wanita, kalis air, produk popular di Taobao.", words)
    assert "taobao" not in cleaned.lower()
    assert removed == ["taobao"]
    # 删掉 Taobao 后落单的 `di` 也一并清掉（clean_title 的悬空虚词规则）
    assert cleaned == "Kasut hujan dewasa untuk wanita, kalis air, produk popular."


def test_seed_writes_taobao_rows(tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'words.db'}")
    ViolationWord.__table__.create(engine)
    with Session(engine) as db:
        word_service.seed(db)
        db.commit()
        rows = {row.normalized for row in db.query(ViolationWord).all()}
        assert word_service.normalize("淘宝") in rows
        assert word_service.normalize("taobao") in rows
        assert ("taobao", "remove") in word_service.matcher(db)
    engine.dispose()
