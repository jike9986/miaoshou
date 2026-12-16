import sys
import glob
import os
import re
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

# 从 nginx 日志取那 98 个 404 文件名
pat = re.compile(r'"(?:GET|HEAD) /tk-product-automation/(?:auto-temp|products)/([^"?]+) HTTP[^"]*" 404')
miss = set()
for f in ["/var/log/nginx/access.log"] + glob.glob("/var/log/nginx/*access*.log"):
    if not os.path.exists(f):
        continue
    for line in open(f, encoding="utf-8", errors="replace"):
        m = pat.search(line)
        if m:
            miss.add(m.group(1).split("/")[-1].rsplit(".", 1)[0])

print(f"=== 之前 404 的图片: {len(miss)} 个 ===")

db = SessionLocal()
try:
    PRODUCT_BASE = "https://aohuang888.com/tk-product-automation/products/"
    AUTO_BASE = "https://aohuang888.com/tk-product-automation/auto-temp/"

    # 找出改写后指向这些文件的商品 URL
    fixed = []
    still_auto = 0
    for p in db.query(Product).all():
        for field in ("payload", "images", "detail_images", "sku_properties"):
            v = getattr(p, field, None)
            if v is None:
                continue
            text = str(v)
            for stem in miss:
                if stem in text:
                    if AUTO_BASE + stem in text:
                        still_auto += 1
                    for m in re.finditer(re.escape(PRODUCT_BASE) + r"([A-Za-z0-9_.-]+\.(?:jpg|png|webp))", text):
                        if m.group(1).rsplit(".", 1)[0] == stem:
                            fixed.append((p.id, m.group(0)))
                            break
    print(f"  改写后指向成品区的引用: {len(fixed)} 处")
    print(f"  仍指向临时区: {still_auto} 处")

    print("")
    print("=== 抽 6 个实际 HTTP 验证 ===")
    seen = set()
    ok = 0
    bad = 0
    for pid, url in fixed:
        if url in seen:
            continue
        seen.add(url)
        if len(seen) > 6:
            break
        out = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                              "-w", "%{http_code}", url],
                             capture_output=True, text=True, timeout=25)
        code = out.stdout.strip()
        mark = "OK" if code == "200" else "FAIL"
        if code == "200":
            ok += 1
        else:
            bad += 1
        print(f"  [{mark}] pid={pid} HTTP={code}  {url.split('/')[-1][:50]}")
    print(f"\n  抽检结果: {ok} 个 200, {bad} 个失败")
finally:
    db.close()
