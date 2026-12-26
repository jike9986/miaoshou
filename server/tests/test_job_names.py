"""任务卡片要显示账号名和店铺名，不能只有数字（2026-12-04）。

## 负责人原话

「这种都不知道是发到哪个账号的哪个店铺不能显示吗，只显示店铺的数字看不出来」

截图：`失败 · 店铺 18776500 · 2026-12-04 17:53` ——
`18776500` 是妙手内部 shopId，人和店铺对不上号。

## 做法

`_decorate_names()` 一次性查 `accounts` / `shops` 两张小表，给任务补：

  · `accountName` —— 妙手账号名（吴丽玲 / 梁静 …）
  · `shopNames`   —— 该账号下的店铺名列表

注意两个坑：

1. `Batch.shop_id` 可能是**逗号分隔的多个店铺**（发布任务跨店），
   必须拆开逐个解析，否则会拿 "19956376,20080061" 当成一个 id 去查；
2. 店铺名必须**带 account_id 一起做键** —— 同一个妙手店铺 id 可能挂在
   不同账号下，只按 shop_id 查会串到别人的店名。

查不到就退回原始数字：宁可用 id 也不能空着。
"""
from __future__ import annotations

import uuid

from db.session import SessionLocal, init_db
from models.account import Account
from models.batch import Batch
from models.shop import Shop
from services import claim_job_service


def _setup(shops: list[str]):
    init_db()
    db = SessionLocal()
    try:
        unique = uuid.uuid4().hex[:10]
        account = Account(name=f"吴丽玲-{unique}", app_key=f"named-{unique}")
        db.add(account)
        db.commit()
        for shop_id in shops:
            db.add(Shop(account_id=account.id, shop_id=shop_id,
                        name=f"店-{shop_id}", site="MY"))
        db.commit()
        batch = Batch(
            id=f"clm_{unique}",
            account_id=account.id,
            shop_id=",".join(shops),
            status="failed",
            detail_ids=[],
            current_index=0,
            settings={"kind": "warehouse_claim", "progress": {"stage": "failed"}},
            results=[],
            errors=[],
        )
        db.add(batch)
        db.commit()
        return account.id, account.name, batch.id
    finally:
        db.close()


def test_list_has_account_and_shop_names():
    account_id, account_name, batch_id = _setup(["18776500"])

    db = SessionLocal()
    try:
        result = claim_job_service.list_jobs(db, account_id, 50)
        row = next(item for item in result["items"] if item["id"] == batch_id)
        assert row["accountName"] == account_name, "要带账号名"
        assert row["shopNames"] == ["店-18776500"], "要带店铺名而不是数字"
    finally:
        db.close()


def test_multiple_shops_are_split():
    """发布任务的 shopId 是逗号分隔的多个店铺，必须逐个解析。"""
    account_id, _name, batch_id = _setup(["19956376", "20080061"])

    db = SessionLocal()
    try:
        result = claim_job_service.list_jobs(db, account_id, 50)
        row = next(item for item in result["items"] if item["id"] == batch_id)
        assert row["shopNames"] == ["店-19956376", "店-20080061"], (
            "不能把 '19956376,20080061' 当成一个 id 去查")
    finally:
        db.close()


def test_unknown_shop_falls_back_to_id():
    """查不到店铺名时退回原始数字，不能空着。"""
    account_id, _name, batch_id = _setup(["18776500"])

    db = SessionLocal()
    try:
        batch = db.get(Batch, batch_id)
        batch.shop_id = "99999999"      # 不存在的店铺
        db.commit()
        result = claim_job_service.list_jobs(db, account_id, 50)
        row = next(item for item in result["items"] if item["id"] == batch_id)
        assert row["shopNames"] == ["99999999"]
    finally:
        db.close()


def test_shop_name_is_scoped_by_account():
    """同一个妙手店铺 id 挂在两个账号下时，不能串店名。"""
    init_db()
    db = SessionLocal()
    try:
        unique = uuid.uuid4().hex[:10]
        acc_a = Account(name=f"A-{unique}", app_key=f"a-{unique}")
        acc_b = Account(name=f"B-{unique}", app_key=f"b-{unique}")
        db.add_all([acc_a, acc_b])
        db.commit()
        # 两个账号下都有 shop_id=18776500，但名字不同
        db.add_all([
            Shop(account_id=acc_a.id, shop_id="18776500", name="A的店", site="MY"),
            Shop(account_id=acc_b.id, shop_id="18776500", name="B的店", site="MY"),
        ])
        db.commit()
        batch = Batch(id=f"clm_{unique}", account_id=acc_a.id, shop_id="18776500",
                      status="failed", detail_ids=[], current_index=0,
                      settings={"kind": "warehouse_claim"}, results=[], errors=[])
        db.add(batch)
        db.commit()
        batch_id = batch.id
    finally:
        db.close()

    db = SessionLocal()
    try:
        result = claim_job_service.list_jobs(db, acc_a.id, 50)
        row = next(item for item in result["items"] if item["id"] == batch_id)
        assert row["shopNames"] == ["A的店"], "必须按 account_id 限定，不能查到 B 的店名"
    finally:
        db.close()

def test_shop_country_is_attached_for_batch_card():
    """批次卡片店铺名后面要带国家（2026-12-26 负责人：「批次上面的店铺名字
    后面加上对应的国家」）。`site` 用全称 SITE_NAMES，不用妙手的简称「马来」。"""
    init_db()
    db = SessionLocal()
    try:
        unique = uuid.uuid4().hex[:10]
        account = Account(name=f"奚佳玥-{unique}", app_key=f"site-{unique}")
        db.add(account)
        db.commit()
        db.add_all([
            Shop(account_id=account.id, shop_id="19974446",
                 name="C xyj shop", site="MY", site_name="马来"),
            Shop(account_id=account.id, shop_id="20994141",
                 name="Liaojuan&shop", site="VN", site_name="越南"),
        ])
        db.commit()
        batch = Batch(id=f"clm_{unique}", account_id=account.id,
                      shop_id="19974446,20994141", status="failed",
                      detail_ids=[], current_index=0,
                      settings={"kind": "warehouse_claim"}, results=[], errors=[])
        db.add(batch)
        db.commit()
        batch_id = batch.id
    finally:
        db.close()

    db = SessionLocal()
    try:
        result = claim_job_service.list_jobs(db, account.id, 50)
        row = next(item for item in result["items"] if item["id"] == batch_id)
        assert row["shopSiteNames"] == {
            "19974446": "马来西亚", "20994141": "越南"}, (
            "国家要用全称（马来西亚 / 越南），不能用妙手的简称「马来」")
    finally:
        db.close()
