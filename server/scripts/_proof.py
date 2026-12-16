"""1) 查 69 件未入库商品的核验状态；2) 用 nginx 日志证明妙手能成功抓我们的图。"""
import sys
import os
import re
import glob
from collections import Counter
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product
from services import warehouse_service

print("=== 1. 69 件未入库商品的核验状态 ===")
db = SessionLocal()
try:
    rows = (warehouse_service.active_query(db)
            .filter(Product.status == "ready",
                    Product.automation_result.is_(True),
                    Product.claimed.is_(False))
            .order_by(Product.id.desc()).all())
    print(f"  总数 {len(rows)}")
    verified = 0
    for p in rows:
        ok = (p.draft_verified_revision is not None
              and int(p.draft_verified_revision) == int(p.revision or 0))
        imgs = p.images if isinstance(p.images, list) else []
        if ok:
            verified += 1
            print(f"  ✓ pid={p.id} rev={p.revision} verified={p.draft_verified_revision} 图{len(imgs)}")
        else:
            print(f"  ✗ pid={p.id} rev={p.revision} verified={p.draft_verified_revision} 图{len(imgs)}")
    print(f"\n  核验通过（可入库 → 可认领）: {verified} 件")
finally:
    db.close()

print("")
print("=== 2. nginx 日志：妙手抓我们的图，成功多少 / 失败多少 ===")
pat = re.compile(
    r'(\d+\.\d+\.\d+\.\d+) .*"(?:GET|HEAD) (/tk-product-automation/[^"]+) HTTP[^"]*" (\d{3})')
ok_by_zone = Counter()
fail_by_zone = Counter()
ok_by_ip = Counter()
for f in ["/var/log/nginx/access.log"] + glob.glob("/var/log/nginx/*access*.log"):
    if not os.path.exists(f):
        continue
    with open(f, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = pat.search(line)
            if not m:
                continue
            ip, path, code = m.group(1), m.group(2), m.group(3)
            if path.endswith((".jpg", ".jpeg", ".png", ".webp")):
                zone = "products" if "/products/" in path else (
                    "auto-temp" if "/auto-temp/" in path else "other")
                if code == "200":
                    ok_by_zone[zone] += 1
                    ok_by_ip[ip] += 1
                else:
                    fail_by_zone[(zone, code)] += 1

print("  成功抓取（HTTP 200）:")
for z, n in ok_by_zone.most_common():
    print(f"    {z}: {n} 次")
print("  失败:")
for (z, c), n in fail_by_zone.most_common():
    print(f"    {z} HTTP {c}: {n} 次")
print("")
print("  成功抓图的请求方 IP 前 8（妙手服务器）:")
for ip, n in ok_by_ip.most_common(8):
    print(f"    {ip}: {n} 次")
