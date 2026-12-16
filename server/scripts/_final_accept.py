"""最终验收：当前在用商品的图片与标题（2026-12-07）。"""
import sys
import os
import re
import random
import subprocess
from collections import Counter
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

PROD_DIR = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip().rstrip("/")
AUTO_DIR = os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", "").strip().rstrip("/")
PROD_BASE = os.environ.get("AOHUANG_IMAGE_PRODUCT_BASE", "").strip().rstrip("/") + "/"
AUTO_BASE = os.environ.get("AOHUANG_IMAGE_LOCAL_BASE", "").strip().rstrip("/") + "/"
URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)


def on_disk(directory, rel):
    stem, _ = os.path.splitext(rel)
    for ext in ("", ".jpg", ".png", ".webp", ".jpeg"):
        name = rel if not ext else stem + ext
        if os.path.isfile(os.path.join(directory, name)):
            return True
    return False


db = SessionLocal()
try:
    print("=== 1. 当前在用商品（非归档）图片完整性 ===")
    stats = Counter()
    urls_to_test = []
    for p in db.query(Product).filter(Product.status != "archived").all():
        urls = set()
        for field in ("payload", "images", "detail_images", "sku_properties"):
            v = getattr(p, field, None)
            if v is None:
                continue
            urls.update(URL_RE.findall(str(v)))
        for u in urls:
            if u.startswith(PROD_BASE):
                stats["prod_ref"] += 1
                rel = u[len(PROD_BASE):]
                if on_disk(PROD_DIR, rel):
                    stats["prod_ok"] += 1
                    urls_to_test.append(u)
                else:
                    stats["prod_missing"] += 1
            elif u.startswith(AUTO_BASE):
                stats["auto_ref"] += 1
                rel = u[len(AUTO_BASE):]
                if on_disk(AUTO_DIR, rel):
                    stats["auto_ok"] += 1
                else:
                    stats["auto_missing"] += 1
    for k in ("prod_ref", "prod_ok", "prod_missing", "auto_ref", "auto_ok", "auto_missing"):
        print(f"  {k}: {stats.get(k, 0)}")

    print("")
    print("=== 2. 抽 10 张在用商品图片实际 HTTP ===")
    sample = random.sample(urls_to_test, min(10, len(urls_to_test))) if urls_to_test else []
    ok = bad = 0
    for u in sample:
        out = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                              "-w", "%{http_code}", u],
                             capture_output=True, text=True, timeout=25)
        code = out.stdout.strip()
        if code == "200":
            ok += 1
        else:
            bad += 1
            print(f"  FAIL {code} {u[:90]}")
    print(f"  {ok} 个 200, {bad} 个失败")

    print("")
    print("=== 3. 结论 ===")
    clean = (stats.get("prod_missing", 0) == 0 and stats.get("auto_missing", 0) == 0
             and bad == 0)
    print(f"  {'✓ 当前在用商品图片全部完好' if clean else '✗ 仍有缺失'}")
finally:
    db.close()
