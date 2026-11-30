"""验证商品在妙手草稿里的图片地址是不是译图（不是只看本地库）。"""
import sys
import warnings

import psycopg

warnings.filterwarnings("ignore")

from db.session import SessionLocal  # noqa: E402
from models import Account, Product  # noqa: E402
from services import account_service, product_service  # noqa: E402

did = sys.argv[1]
db = SessionLocal()
try:
    p = db.query(Product).filter(Product.detail_id == did,
                                 Product.deleted_at.is_(None)).one_or_none()
    if p is None:
        print("没找到")
        sys.exit()
    account = db.get(Account, p.account_id)
    client = account_service.account_client(account)
    try:
        fresh = product_service.detail_block(client.shop_detail(p.detail_id, p.shop_id))
        info = fresh["info"]
        notes = str(info.get("notes") or info.get("description") or "")
        import re
        urls = re.findall(r"https?://[^\s\"'<>]+", notes)
        print(f"=== 妙手草稿 {did} ===")
        print(f"详情图 {len(urls)} 张：")
        stale = 0
        for i, u in enumerate(urls, 1):
            tag = "原图!" if "/auto-temp/store-" in u else "译图"
            if tag.startswith("原图"):
                stale += 1
            print("  %2d. [%s] %s" % (i, tag, u[-62:]))
        mains = info.get("imgUrls") or []
        print(f"\n主图 {len(mains)} 张：")
        for i, u in enumerate(mains, 1):
            tag = "原图!" if "/auto-temp/store-" in str(u) else "译图"
            if tag.startswith("原图"):
                stale += 1
            print("  %2d. [%s] %s" % (i, tag, str(u)[-62:]))
        print(f"\n>>> 原图残留 {stale} 处")
    finally:
        client.close()
finally:
    db.close()