"""订单页「未采购 / 已采购」计数必须与列表同源（2026-12-26）。

负责人：「为什么没有订单还会显示数字」。

原来的毛病：那排数字来自 `/purchase/package-tabs`（另一次上游查询 + 独立
60 秒缓存），列表却是前端拿**当前这一页**（pageSize 20）自己按
`purchase.purchased` 过滤 —— 两个来源、两个时刻、两种口径，于是出现
「数字说未采购 19，列表却是『这个筛选项下没有订单』」。

现在 `/purchase/packages` 在服务端对全量行筛，`waitProcessSplit` 也从
同一批已注解的行数出来随列表一起返回。
"""
from __future__ import annotations

from api import purchase


class _Account:
    def __init__(self, id_: int, name: str) -> None:
        self.id = id_
        self.name = name


def _patch(monkeypatch, rows, mapping=None, mapping_error: bool = False):
    accounts = [_Account(1, "吴丽玲")]
    monkeypatch.setattr(purchase, "_accounts", lambda db, op, aid: accounts)
    monkeypatch.setattr(purchase, "_require_key", lambda db, acc: "key-123456789012")
    monkeypatch.setattr(purchase, "_all_packages",
                        lambda key, tab: [dict(row) for row in rows])
    if mapping_error:
        def boom(_key):
            raise RuntimeError("mcp down")
        monkeypatch.setattr(purchase, "_purchase_map", boom)
    else:
        monkeypatch.setattr(purchase, "_purchase_map", lambda key: dict(mapping or {}))
    monkeypatch.setattr(purchase.purchase_stat_service, "tags_for",
                        lambda db, account_id: {})


def _row(pid: int, sn: str, at: str) -> dict:
    return {"opOrderPackageId": pid,
            "orderInfo": {"platformOrderSn": sn, "gmtOrderStart": at}}


ROWS = [
    _row(1, "A1", "2026-12-26 10:00:00"),
    _row(2, "A2", "2026-12-26 09:00:00"),
    _row(3, "A3", "2026-12-26 08:00:00"),
]
MAPPING = {"A1": {"purchaseOrderSn": "P1", "shipped": False, "waybillCode": ""}}


def _call(**kwargs):
    params = dict(page=1, pageSize=20, tab="waitProcess",
                  purchaseFilter="all", accountId=None, refresh=False)
    params.update(kwargs)
    return purchase.order_packages(None, None, **params)


def test_split_counts_and_filtered_list_are_same_source(monkeypatch):
    _patch(monkeypatch, ROWS, MAPPING)

    not_bought = _call(purchaseFilter="notBought")
    assert not_bought["waitProcessSplit"] == {"all": 3, "notBought": 2, "bought": 1}
    assert [row["orderInfo"]["platformOrderSn"] for row in not_bought["list"]] == ["A2", "A3"]
    assert not_bought["total"] == 2

    bought = _call(purchaseFilter="bought")
    assert [row["orderInfo"]["platformOrderSn"] for row in bought["list"]] == ["A1"]
    assert bought["total"] == 1
    # 筛选只影响列表，计数始终是全量
    assert bought["waitProcessSplit"] == {"all": 3, "notBought": 2, "bought": 1}

    everything = _call(purchaseFilter="all")
    assert everything["total"] == 3
    assert len(everything["list"]) == 3


def test_filter_paginates_on_the_whole_filtered_set(monkeypatch):
    _patch(monkeypatch, ROWS, MAPPING)
    page2 = _call(purchaseFilter="notBought", pageSize=10, page=1)
    assert page2["total"] == 2 and len(page2["list"]) == 2
    # 超过一页时第 2 页按筛后的集合切，不会切出空页
    far = _call(purchaseFilter="notBought", pageSize=10, page=2)
    assert far["total"] == 2 and far["list"] == []


def test_annotation_failure_hides_counts_instead_of_lying(monkeypatch):
    """采购记录查不到：不计数、也不筛（宁可没数字，不能数字和列表打架）。"""
    _patch(monkeypatch, ROWS, mapping_error=True)
    out = _call(purchaseFilter="bought")
    assert out["waitProcessSplit"] is None
    assert out["total"] == 3
    assert len(out["list"]) == 3


def test_other_tabs_do_not_return_wait_process_split(monkeypatch):
    _patch(monkeypatch, ROWS, MAPPING)
    out = _call(tab="waitShip", purchaseFilter="all")
    assert out["waitProcessSplit"] is None


def test_unknown_purchase_filter_is_rejected(monkeypatch):
    _patch(monkeypatch, ROWS, MAPPING)
    try:
        _call(purchaseFilter="whatever")
        raise AssertionError("非法筛选值必须被拒")
    except Exception as exc:  # noqa: BLE001
        assert getattr(exc, "code", "") == "VALIDATION_ERROR" or "采购筛选" in str(exc)
