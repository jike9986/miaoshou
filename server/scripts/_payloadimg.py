import sys
import json
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

db = SessionLocal()
try:
    # 96 件批次的 warehouseId 命中的商品（属 account 12）
    ids = [949, 953, 948, 950, 951, 954]
    print("=== 这些成品仓商品的 images vs payload.imgUrls ===")
    for pid in ids:
        p = db.get(Product, pid)
        if not p:
            continue
        imgs = p.images if isinstance(p.images, list) else []
        pl = p.payload if isinstance(p.payload, dict) else {}
        img_urls = pl.get("imgUrls") or []
        print(f"\n  pid={pid} acc={p.account_id} detail={p.detail_id} claimed={p.claimed}")
        print(f"    images[{len(imgs)}]: {str(imgs[0])[:80] if imgs else '(空)'}")
        print(f"    payload.imgUrls[{len(img_urls)}]: {str(img_urls[0])[:80] if img_urls else '(空)'}")
        # 统计 host 分布
        hosts = {}
        for u in img_urls:
            h = str(u).split("/")[2] if "://" in str(u) else "?"
            hosts[h] = hosts.get(h, 0) + 1
        print(f"    imgUrls host 分布: {hosts}")
finally:
    db.close()