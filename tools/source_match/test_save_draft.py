"""把 payload 里的图片地址原样保存到妙手，然后立刻读回确认。

用于排查「本地库是 products/，妙手上还是 auto-temp/」这种不一致。
"""
import argparse
import sys
import warnings

warnings.filterwarnings("ignore")

from db.session import SessionLocal  # noqa: E402
from models import Account, Product  # noqa: E402
from services import account_service, product_service, warehouse_service  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("detail_id")
args = ap.parse_args()

db = SessionLocal()
try:
    p = (db.query(Product)
         .filter(Product.detail_id == args.detail_id, Product.deleted_at.is_(None))
         .one_or_none())
    if p is None:
        print("没找到")
        sys.exit()

    print("=== 本地库 notes 前 200 字 ===")
    print(str((p.payload or {}).get("notes") or "")[:200])

    account = db.get(Account, p.account_id)
    client = account_service.account_client(account)
    try:
        fresh = product_service.detail_block(client.shop_detail(p.detail_id, p.shop_id))
        print("\n=== 保存前：妙手 notes 前 200 字 ===")
        before = str(fresh["info"].get("notes") or fresh["info"].get("description") or "")
        print(before[:200])

        warehouse_service._save_processed_draft(
            client, detail_id=p.detail_id, shop_id=p.shop_id,
            oss_md5=fresh["ossMd5"], payload=dict(p.payload or {}),
            original=fresh["info"],
            coverage=((p.payload or {}).get("translation") or {}).get("coverage") or {},
            pricing_enabled=True)

        after_info = product_service.detail_block(
            client.shop_detail(p.detail_id, p.shop_id))["info"]
        after = str(after_info.get("notes") or after_info.get("description") or "")
        print("\n=== 保存后：妙手 notes 前 200 字 ===")
        print(after[:200])
        print("\n一致:", before.strip() == after.strip())
    finally:
        client.close()
finally:
    db.close()