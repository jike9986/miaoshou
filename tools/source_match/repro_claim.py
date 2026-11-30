"""复现「认领到店铺」失败，打印每一层真实错误。

负责人现场：账号 18（liuhaihua）三个店铺，18776500 / 19428664 都正常，
只有 19758309 Linen Haven MY 认领报「载体创建中断」。
"""
import os
import sys
import warnings

warnings.filterwarnings("ignore")

sys.path.insert(0, "/opt/miaoshou-listing-v2/server")

from db.session import SessionLocal  # noqa: E402
from models import Account  # noqa: E402
from services import account_service, carrier_service, collect_box_service  # noqa: E402

SHOP = "19758309"
ACC = 18

db = SessionLocal()
try:
    account = db.get(Account, ACC)
    print(f"账号 {ACC} {account.name}，目标店铺 {SHOP}")
    print()

    print("=== 1. 账号缓存里的店铺 ===")
    for row in account_service.cached_shops(account):
        print("  ", row.get("shopId"), row.get("name"), row.get("site"))

    print()
    print("=== 2. 采集箱里 site 维度（未分店）的商品 ===")
    client = account_service.account_client(account)
    try:
        resp = client.collect_box_list(status="notPublished", keyword="",
                                       page_no=1, page_size=20)
        rows = collect_box_service.listing_rows(resp)
        site_items = [r for r in rows if r.get("editModel") == "site"]
        print(f"  总 {len(rows)} 条，其中 site 维度 {len(site_items)} 条")
        for r in site_items[:5]:
            print("   ", r.get("detailId"), str(r.get("title"))[:50])
        if not site_items:
            print("  （没有未分店的商品，不需要认领）")
            sys.exit()

        target = int(site_items[0]["detailId"])
        print()
        print(f"=== 3. 试着把 {target} 认领到 {SHOP} ===")
        try:
            client.claim_to_shop([target], [int(SHOP)])
            print("  claim_to_shop 成功")
        except Exception as exc:  # noqa: BLE001
            print(f"  claim_to_shop 失败：{type(exc).__name__}: {exc}")

        print()
        print("=== 4. 读回来看看是什么维度 ===")
        for model in ("shop", "site"):
            try:
                if model == "shop":
                    block = client.get_shop_collect_item_info(target, int(SHOP))
                else:
                    block = client.get_site_collect_item_info(target, "MY")
                info = (block.get("shopCollectItemInfo")
                        or block.get("collectItemInfo") or block)
                print(f"  [{model}] ossMd5={str(info.get('ossMd5'))[:20]} "
                      f"shopList={info.get('collectBoxDetailShopList')}")
            except Exception as exc:  # noqa: BLE001
                print(f"  [{model}] 失败：{type(exc).__name__}: {str(exc)[:100]}")
    finally:
        client.close()
finally:
    db.close()