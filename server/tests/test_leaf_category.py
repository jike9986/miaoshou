"""父级类目下沉成叶子：不许再「取第一个孩子」——2026-12-15 舞鞋事故回归。

## 背景

负责人反馈「类目很多是舞鞋」。库里对了一遍：

  · 41 件商品 `products.cid = 834696`（运动鞋，**父级**）
    而 `payload.cid = 603171`（舞鞋）—— 写进妙手的就是舞鞋；
  · 真实类目树上 834696「运动鞋」是父级，它的**第一个**孩子正是
    603171「舞鞋」，其余 19 个孩子才是高尔夫/篮球/跑步/… ；
  · `resolve_leaf_cid("834696")` 用 `first_leaf()` 取第一个叶子 → 603171。

「第一个叶子」只是 API 返回顺序的副产品，没有业务含义。现在：
只有一个叶子后代、或类目名与 hint **完全相同** 才自动换；其余保持原 cid。
"""
from __future__ import annotations

import logging

import pytest

from services.carrier_service import resolve_leaf_cid


def _leaf(cid, name, cn):
    return {"cid": str(cid), "name": name, "nameChinese": cn, "isLastLevel": "1"}


def _node(cid, name, cn, children):
    return {"cid": str(cid), "name": name, "nameChinese": cn,
            "isLastLevel": "0", "children": children}


def _tree():
    """照 MY 站真实结构摘出来的一小块（顺序就是 API 返回顺序）。"""
    return {"data": {"cateTree": {
        "603014": _node(603014, "Sports & Outdoor", "运动与户外", {
            "834696": _node(834696, "Kasut Sukan", "运动鞋", {
                "603171": _leaf(603171, "Kasut Menari", "舞鞋"),          # ← 第一个孩子
                "603579": _leaf(603579, "Kasut Golf", "高尔夫球鞋"),
                "603751": _leaf(603751, "Kasut Lari", "跑步鞋"),
                "836616": _leaf(836616, "Kasut Sukan Kanak-kanak", "儿童运动鞋"),
            }),
            "834568": _node(834568, "Pakaian Sukan", "运动与户外服装", {
                "900001": _leaf(900001, "Set Sukan", "运动套装"),
            }),
        }),
    }}}


class _Client:
    """只记录有没有被要求查树；本函数按传入的 tree 工作。"""

    def __init__(self):
        self.calls = 0

    def category_tree(self, site):
        self.calls += 1
        return _tree()


def test_real_leaf_is_returned_as_is():
    assert resolve_leaf_cid(_Client(), "603751", tree=_tree()) == "603751"


def test_parent_must_not_pick_first_child_dance_shoes():
    """2026-12-15 事故原样回归：834696 + 类目名「运动鞋」绝不能变成舞鞋。"""
    out = resolve_leaf_cid(_Client(), "834696", name_hint="运动鞋", tree=_tree())
    assert out == "834696", f"父级不该被猜成任何叶子，实际={out}"
    assert out != "603171"


def test_parent_with_exact_name_hint_picks_that_leaf():
    out = resolve_leaf_cid(_Client(), "834696", name_hint="跑步鞋", tree=_tree())
    assert out == "603751"


def test_parent_with_malay_leaf_name_also_matches():
    out = resolve_leaf_cid(_Client(), "834696", name_hint="Kasut Lari", tree=_tree())
    assert out == "603751"


def test_parent_with_single_leaf_descendant_is_unambiguous():
    out = resolve_leaf_cid(_Client(), "834568", name_hint="运动与户外服装", tree=_tree())
    assert out == "900001"


def test_unknown_cid_matches_only_on_exact_leaf_name():
    out = resolve_leaf_cid(_Client(), "999999999", name_hint="舞鞋", tree=_tree())
    assert out == "603171"


def test_unknown_cid_with_partial_hint_is_not_guessed():
    """旧版 hint in names 的子串匹配：hint「鞋」会命中第一个含「鞋」的叶子。"""
    out = resolve_leaf_cid(_Client(), "999999999", name_hint="鞋", tree=_tree())
    assert out == "999999999"


def test_disabled_leaf_is_never_chosen():
    tree = {"data": {"cateTree": {"1": _node(1, "P", "父", {
        "2": {**_leaf(2, "B", "禁用叶"), "disabled": "1"},
        "3": _leaf(3, "C", "正常叶"),
    })}}}
    out = resolve_leaf_cid(_Client(), "1", name_hint="禁用叶", tree=tree)
    # 唯一可用叶子是 3（2 被停用不算），hint 又对不上停用叶 → 走「唯一叶子」
    assert out == "3"


def test_tree_unavailable_keeps_original():
    assert resolve_leaf_cid(_Client(), "834696", name_hint="运动鞋", tree=False) == "834696"


def test_warns_with_candidates_when_it_cannot_decide(caplog):
    with caplog.at_level(logging.WARNING, logger="services.carrier_service"):
        resolve_leaf_cid(_Client(), "834696", name_hint="运动鞋", tree=_tree())
    joined = " ".join(record.getMessage() for record in caplog.records)
    assert "834696" in joined
    assert "603171:舞鞋" in joined  # 候选清单让排查的人一眼看出问题


def test_fetches_tree_when_not_provided():
    client = _Client()
    assert resolve_leaf_cid(client, "603751") == "603751"
    assert client.calls == 1


def test_parent_with_title_keyword_picks_matching_leaf():
    """负责人 2026-12-15：「正常不是都标好了什么跑步鞋什么的吗」——
    标题里写着 lari（跑步）就该落跑步鞋，而不是父级或舞鞋。"""
    out = resolve_leaf_cid(_Client(), "834696", name_hint="运动鞋",
                           title="Kasut Lari Lelaki Baharu Musim Panas 2026",
                           tree=_tree())
    assert out == "603751"


def test_parent_with_generic_title_falls_back_to_pao_bu_xie():
    """泛指运动鞋的兜底规则（CASES 最后一条）同样适用。"""
    out = resolve_leaf_cid(_Client(), "834696", name_hint="运动鞋",
                           title="Kasut sukan baru untuk musim bunga", tree=_tree())
    assert out == "603751"


def test_parent_title_rule_only_considers_its_own_leaves():
    """标题写了篮球，但这一父级的叶子里没有篮球鞋 → 不许越级到树里别的类目。"""
    out = resolve_leaf_cid(_Client(), "834696", name_hint="运动鞋",
                           title="bola keranjang lelaki", tree=_tree())
    assert out == "834696"


def test_parent_title_rule_keeps_category_rule_priority():
    """标题含 kasut roda（轮滑）→ 轮滑规则优先于泛指兜底。"""
    tree = _tree()
    tree["data"]["cateTree"]["603014"]["children"]["834696"]["children"]["836488"] = \
        _leaf(836488, "Kasut Roda & Ais", "轮滑鞋与溜冰鞋")
    out = resolve_leaf_cid(_Client(), "834696", name_hint="运动鞋",
                           title="Kasut roda empat kanak-kanak", tree=tree)
    assert out == "836488"
