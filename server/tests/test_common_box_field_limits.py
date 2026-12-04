"""公共箱回写字段收敛：三类上游校验错误必须一次修掉（2026-12-03）。

## 现场

负责人：「为什么会报错，这些报错的全部修好」。

一天内的上游校验错误统计：

    3703 次  editCommonCollectBoxDetail.imgUrls 数组元素个数不能超过15个
     102 次  editCommonCollectBoxDetail.sourceAttrs[21].value 长度不能超过255个字符
     100 次  editCommonCollectBoxDetail.weight 小数位数不能超过2位

它们都**不是**我们生成的脏数据 —— 载体是以前采集进来的。但我们改货源
链接是「整份回写」，上游整份校验，老数据把新写入一起拦死，每件商品
重试十几轮，认领慢到像卡死（负责人：「三分钟了还是显示0进度」）。

扫 50 个公共箱载体：27 个（54%）图片超 15 张，8 个 weight 小数超 2 位，
1 个规格值超 255 字符。

## 关键坑

`imgUrls` 和 `notes` 里的图**共享同一个 15 张上限**。实测载体
4137753973：imgUrls 只有 10 张（没超），但 notes 里 29 张图 → 照样报错。
所以两个位置必须一起收敛。
"""
from __future__ import annotations

import re

from services import source_link


def _edit(**overrides):
    base = {
        "imgUrls": [f"https://x/{i}.jpg" for i in range(5)],
        "notes": "<p>描述</p><img src=\"https://x/a.jpg\">",
        "weight": 0.2,
        "sourceAttrs": [{"attrName": "颜色", "value": "红"}],
    }
    base.update(overrides)
    return base


def test_img_urls_clamped_to_15():
    edit = _edit(imgUrls=[f"u{i}.jpg" for i in range(27)])
    stats = source_link.sanitize_common_box_edit(edit)
    assert len(edit["imgUrls"]) == 15
    assert stats["imgUrls"] == 12


def test_notes_images_clamped_to_15_keeping_text():
    """notes 里的图也要砍，但标签外的文案必须原样保留。"""
    notes = ("<p>开头文案</p>"
             + "".join(f'<img src="n{i}.jpg">' for i in range(29))
             + "<p>结尾文案</p>")
    edit = _edit(notes=notes)
    stats = source_link.sanitize_common_box_edit(edit)
    assert stats["notes"] == 14
    assert len(re.findall(r"<img\b", edit["notes"])) == 15
    assert "开头文案" in edit["notes"]
    assert "结尾文案" in edit["notes"]


def test_img_urls_and_notes_share_the_limit():
    """关键回归：imgUrls=10 + notes=29 张，上游照样报「不能超过15个」。

    实测载体 4137753973 就是这个形态。只夹 imgUrls 修不好。
    """
    edit = _edit(
        imgUrls=[f"u{i}.jpg" for i in range(10)],
        notes="".join(f'<img src="n{i}.jpg">' for i in range(29)),
    )
    source_link.sanitize_common_box_edit(edit)
    # imgUrls 本身没超，不该动
    assert len(edit["imgUrls"]) == 10
    # 但 notes 必须被压到 15
    assert len(re.findall(r"<img\b", edit["notes"])) == 15


def test_weight_rounds_half_up_not_truncate():
    """0.185 → 0.19，不能变成 0.18（float 表示误差会系统性偏轻）。"""
    edit = _edit(weight=0.185)
    stats = source_link.sanitize_common_box_edit(edit)
    assert edit["weight"] == 0.19
    assert stats["weight"] == 1


def test_weight_already_valid_is_untouched():
    edit = _edit(weight=0.2)
    stats = source_link.sanitize_common_box_edit(edit)
    assert edit["weight"] == 0.2
    assert stats["weight"] == 0


def test_long_attr_value_truncated():
    edit = _edit(sourceAttrs=[{"attrName": "拼色", "value": "x" * 300}])
    stats = source_link.sanitize_common_box_edit(edit)
    assert len(edit["sourceAttrs"][0]["value"]) == 255
    assert stats["attrs"] == 1


def test_clean_edit_is_noop():
    """本来就合规的数据一个字都不能改。"""
    edit = _edit()
    before = dict(edit)
    stats = source_link.sanitize_common_box_edit(edit)
    assert all(v == 0 for v in stats.values())
    assert edit["imgUrls"] == before["imgUrls"]
    assert edit["notes"] == before["notes"]
    assert edit["weight"] == before["weight"]


def test_backfill_path_uses_sanitize():
    """回写路径必须走统一收敛，不能只夹规格值。"""
    import inspect
    src = inspect.getsource(source_link.override_common_box_source)
    assert src.count("sanitize_common_box_edit") >= 2, (
        "模板与 body 两处都要收敛")
    assert "_clamp_attr_values(body_edit)" not in src, (
        "只夹规格值的旧写法应已替换")