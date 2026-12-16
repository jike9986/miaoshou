import sys
import os
import subprocess
import random
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

AUTO_BASE = os.environ.get("AOHUANG_IMAGE_LOCAL_BASE", "").strip().rstrip("/")
PROD_BASE = os.environ.get("AOHUANG_IMAGE_PRODUCT_BASE", "").strip().rstrip("/")

db = SessionLocal()
try:
    products = db.query(Product).all()
    print(f"=== 全库 {len(products)} 件商品，检查临时区残留 ===")
    dirty = []
    for p in products:
        for field in ("payload", "images", "detail_images", "sku_properties"):
            v = getattr(p, field, None)
            if v is not None and AUTO_BASE in str(v):
                dirty.append((p.id, field))
    print(f"  仍指向临时区: {len(dirty)} 处")
    if dirty:
        for pid, field in dirty[:10]:
            print(f"    pid={pid} {field}")

    # 抽 12 个成品区地址实测
    print("")
    print("=== 抽检 12 个成品区图片 HTTP ===")
    import re
    urls = []
    for p in products:
        for field in ("payload", "images"):
            v = getattr(p, field, None)
            if v is None:
                continue
            for m in re.finditer(re.escape(PROD_BASE) + r"/[A-Za-z0-9_.-]+\.(?:jpg|jpeg|png|webp)", str(v)):
                urls.append(m.group(0))
    uniq = list(dict.fromkeys(urls))
    print(f"  库内成品区地址共 {len(uniq)} 个，抽 {min(12, len(uniq))} 个实测")
    ok = bad = 0
    for u in random.sample(uniq, min(12, len(uniq))):
        out = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                              "-w", "%{http_code}", u],
                             capture_output=True, text=True, timeout=25)
        code = out.stdout.strip()
        if code == "200":
            ok += 1
        else:
            bad += 1
            print(f"    FAIL HTTP={code} {u}")
    print(f"  结果: {ok} 个 200, {bad} 个失败")
finally:
    db.close()
