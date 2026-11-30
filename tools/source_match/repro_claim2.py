"""用成品仓库里的一件商品，真实认领到 19758309，抓完整错误链。

负责人要求：「拿仓库随便认领一个」——那就是走 publish_service 的
`collect_and_fill_carriers` 路径（不是采集箱认领路径）。
"""
import json
import os
import sys
import traceback
import warnings

warnings.filterwarnings("ignore")

sys.path.insert(0, "/opt/miaoshou-listing-v2/server")

from db.session import SessionLocal  # noqa: E402
from models import Account, Product  # noqa: E402
from services import account_service, carrier_service  # noqa: E402

SHOP = "19758309"
ACC = 18

db = SessionLocal()
try:
    account = db.get(Account, ACC)
    print(f"账号 {ACC} {account.name} → 店铺 {SHOP}\n")

    # 找一件已入库、有 payload 的商品（成品仓库）
    product = (db.query(Product)
               .filter(Product.deleted_at.is_(None),
                       Product.automation_result.is_(False),
                       Product.account_id == ACC)
               .order_by(Product.id.desc())
               .first())
    if product is None:
        # 换任意账号的
        product = (db.query(Product)
                   .filter(Product.deleted_at.is_(None),
                           Product.automation_result.is_(False))
                   .order_by(Product.id.desc()).first())
    if product is None:
        print("成品仓库里没有商品")
        sys.exit()

    print(f"取商品 id={product.id} detailId={product.detail_id} "
          f"account={product.account_id} shop={product.shop_id}")
    print(f"  title: {str(product.title)[:60]}")
    payload = product.payload or {}
    print(f"  payload 图片: {len(payload.get('imgUrls') or [])} 主图")
    print()

    print("=== 1. 读载体（按 detailId 从妙手取） ===")
    client = account_service.account_client(account)
    try:
        for model in ("shop", "site"):
            try:
                if model == "shop":
                    block = client.get_shop_collect_item_info(
                        int(product.detail_id), int(SHOP))
                else:
                    block = client.get_site_collect_item_info(
                        int(product.detail_id), "MY")
                info = (block.get("shopCollectItemInfo")
                        or block.get("collectItemInfo") or block)
                print(f"  [{model}] OK ossMd5={str(info.get('ossMd5'))[:16]}")
            except Exception as exc:  # noqa: BLE001
                print(f"  [{model}] {type(exc).__name__}: {str(exc)[:110]}")

        print()
        print(f"=== 2. claim_to_shop([{product.detail_id}], [{SHOP}]) ===")
        try:
            client.claim_to_shop([int(product.detail_id)], [int(SHOP)])
            print("  成功")
        except Exception as exc:  # noqa: BLE001
            print(f"  {type(exc).__name__}: {exc}")

        print()
        print("=== 3. 仓库 ID ===")
        try:
            wid = carrier_service.target_warehouse_id(client, int(SHOP))
            print(f"  {wid}")
        except Exception as exc:  # noqa: BLE001
            print(f"  {type(exc).__name__}: {str(exc)[:110]}")

        print()
        print("=== 4. 类目树 ===")
        try:
            tree = client.category_tree("MY")
            print(f"  OK，{len(tree or [])} 个一级类目")
        except Exception as exc:  # noqa: BLE001
            print(f"  {type(exc).__name__}: {str(exc)[:110]}")
    finally:
        client.close()
finally:
    db.close()