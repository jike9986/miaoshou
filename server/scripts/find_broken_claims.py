"""找出「已在妙手采集箱里、但当初提交的图片地址是坏的」商品（2026-12-07）。

判据：nginx 日志里 404 过的图片文件名，被哪些已认领商品引用。
这些件的图片在妙手侧已经抓不到了，需要重新认领（重新推一遍正确地址）。
"""
import sys
import os
import re
import glob
from collections import defaultdict
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

PROD_BASE = os.environ.get("AOHUANG_IMAGE_PRODUCT_BASE", "").strip().rstrip("/") + "/"
URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)

# 1. nginx 记录过的 404 图片文件名（去扩展名，因为搬移会改扩展）
pat = re.compile(r'"(?:GET|HEAD) /tk-product-automation/(?:auto-temp|products)/([^"?]+) HTTP[^"]*" 404')
missing_stems = set()
for f in ["/var/log/nginx/access.log"] + glob.glob("/var/log/nginx/*access*.log"):
    if not os.path.exists(f):
        continue
    with open(f, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = pat.search(line)
            if m:
                name = m.group(1).split("/")[-1]
                missing_stems.add(os.path.splitext(name)[0])

print(f"=== nginx 记录过 404 的图片: {len(missing_stems)} 个 ===")

db = SessionLocal()
try:
    hit = []
    for p in db.query(Product).all():
        urls = set()
        for field in ("payload", "images", "detail_images", "sku_properties", "cover"):
            v = getattr(p, field, None)
            if v is None:
                continue
            urls.update(URL_RE.findall(str(v)))
        matched = [u for u in urls
                   if os.path.splitext(u.split("?")[0])[0].rsplit("/", 1)[-1] in missing_stems]
        if matched:
            hit.append((p, len(matched)))

    print(f"=== 引用过这些 404 图片的商品: {len(hit)} 件 ===")
    by_status = defaultdict(int)
    claimed = []
    for p, n in hit:
        by_status[p.status] += 1
        if p.claimed:
            claimed.append((p, n))
    for s, n in by_status.items():
        print(f"  {s}: {n} 件")
    print("")
    print(f"=== 其中已认领（妙手采集箱里图片是坏的，需重认领）: {len(claimed)} 件 ===")
    for p, n in claimed[:20]:
        print(f"  pid={p.id} acc={p.account_id} detail={p.detail_id} "
              f"shop={p.claimed_shop_id} 坏图 {n} 张")
    if claimed:
        ids = ",".join(str(p.id) for p, _ in claimed)
        print("")
        print(f"  这些商品的 warehouseId（可批量重新认领）:")
        print(f"  {ids}")
finally:
    db.close()