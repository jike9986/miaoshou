import glob
import os
import re
import json
import sys
from collections import Counter

sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

# 1. 从 nginx 日志抓所有 404 的图片路径
pat = re.compile(r'"(?:GET|HEAD) (/tk-product-automation/[^"]+) HTTP[^"]*" 404')
missing = Counter()
for f in glob.glob("/var/log/nginx/*access*.log") + ["/var/log/nginx/access.log"]:
    if not os.path.exists(f):
        continue
    with open(f, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = pat.search(line)
            if m:
                missing[m.group(1)] += 1

print(f"=== nginx 已记录 404 的图片: {len(missing)} 个不同路径 ===")
for path, n in missing.most_common(10):
    print(f"  {n} 次  {path}")

# 2. 统计各分区 404
zone = Counter()
for p in missing:
    if "/products/" in p:
        zone["products（永久区）"] += 1
    elif "/auto-temp/" in p:
        zone["auto-temp（临时区）"] += 1
    else:
        zone["其他"] += 1
print("")
for z, n in zone.items():
    print(f"  {z}: {n} 个")

# 3. 与数据库对照：这些路径被哪些商品引用
print("")
print("=== 这些缺失路径被哪些商品引用 ===")
db = SessionLocal()
try:
    prods = db.query(Product).all()
    hits = {}
    for p in prods:
        pl = p.payload if isinstance(p.payload, dict) else {}
        urls = set()
        for u in (pl.get("imgUrls") or []):
            urls.add(str(u))
        for u in (p.images or []) if isinstance(p.images, list) else []:
            urls.add(str(u))
        for u in urls:
            for mp in missing:
                if u.endswith(mp.split("/")[-1]):
                    hits.setdefault(p.id, []).append((mp, p))
    print(f"  引用缺失文件的商品: {len(hits)} 个")
    for pid, lst in list(hits.items())[:8]:
        p = lst[0][1]
        print(f"    pid={pid} acc={p.account_id} status={p.status} claimed={p.claimed} "
              f"缺失 {len(lst)} 张")
finally:
    db.close()
