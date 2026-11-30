"""查单个商品 payload 里图片 URL 是原图还是译图。"""
import os
import re
import sys
import warnings

import psycopg

warnings.filterwarnings("ignore")

DID = sys.argv[1]
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

with psycopg.connect(u) as conn:
    row = conn.execute("""
        select payload, automation_images from products
        where detail_id=%s and deleted_at is null
    """, (DID,)).fetchone()
    if not row:
        print("没找到")
        sys.exit()

    payload = row[0] or {}
    mains = payload.get("imgUrls") or []
    notes = str(payload.get("notes") or "")

    def tag(url: str) -> str:
        return "原图!" if "/auto-temp/store-" in url else "译图 "

    print(f"主图 {len(mains)} 张：")
    for i, x in enumerate(mains, 1):
        print("  %2d. %s %s" % (i, tag(str(x)), str(x)[-55:]))

    print()
    urls = re.findall(r"https?://[^\s\"'<>]+", notes)
    print(f"notes 里 {len(urls)} 张图：")
    stale = 0
    for i, x in enumerate(urls, 1):
        if "/auto-temp/store-" in x:
            stale += 1
        print("  %2d. %s %s" % (i, tag(x), x[-55:]))
    print(f"\nnotes 里原图残留 {stale} 张")

    print()
    props = payload.get("skuPropertyList") or []
    sku_stale = 0
    for prop in props:
        for val in (prop.get("attrValueList") or []):
            for field in ("imgUrl", "imageUrl"):
                v = val.get(field)
                if isinstance(v, str) and "/auto-temp/store-" in v:
                    sku_stale += 1
            for v in (val.get("imgUrls") or []):
                if isinstance(v, str) and "/auto-temp/store-" in v:
                    sku_stale += 1
    print(f"SKU 图原图残留 {sku_stale} 处")