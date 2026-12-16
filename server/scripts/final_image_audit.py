"""终极核对：全库所有图片字段（含 cover），逐个比对磁盘（2026-12-07）。"""
import sys
import os
import re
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
    rel = rel.split("?")[0]
    stem, _ = os.path.splitext(rel)
    for ext in ("", ".jpg", ".png", ".webp", ".jpeg"):
        n = rel if not ext else stem + ext
        if os.path.isfile(os.path.join(directory, n)):
            return True
    return False


def classify(u):
    if u.startswith(PROD_BASE):
        return "prod_ok" if on_disk(PROD_DIR, u[len(PROD_BASE):]) else "prod_missing"
    if u.startswith(AUTO_BASE):
        rel = u[len(AUTO_BASE):]
        if on_disk(AUTO_DIR, rel):
            return "auto_ok"
        if on_disk(PROD_DIR, rel):
            return "auto_but_in_prod"
        return "auto_missing"
    return "external"


db = SessionLocal()
try:
    all_p = db.query(Product).all()
    FIELDS = ("payload", "images", "detail_images", "sku_properties", "cover")
    by_status = {}
    for p in all_p:
        urls = set()
        for field in FIELDS:
            v = getattr(p, field, None)
            if v is None:
                continue
            urls.update(URL_RE.findall(str(v)))
        for u in urls:
            k = classify(u)
            d = by_status.setdefault(p.status, Counter())
            d[k] += 1

    print("=== 按商品状态 × 引用状态 ===")
    for status, counter in sorted(by_status.items()):
        print(f"  [{status}]")
        for k, n in counter.most_common():
            mark = "  ← 问题" if k in ("prod_missing", "auto_missing", "auto_but_in_prod") else ""
            print(f"      {k}: {n}{mark}")

    print("")
    total = Counter()
    for c in by_status.values():
        total.update(c)
    print("=== 全库合计 ===")
    for k, n in total.most_common():
        print(f"  {k}: {n}")

    print("")
    bad_now = total.get("auto_but_in_prod", 0) + total.get("auto_missing", 0)
    print("=== 结论 ===")
    print(f"  地址错配（文件在成品区但 URL 指临时区）: {total.get('auto_but_in_prod', 0)}")
    print(f"  真丢失（两处都没有）: {total.get('auto_missing', 0) + total.get('prod_missing', 0)}")
    print(f"  成品区引用存在率: {total.get('prod_ok',0)}/{total.get('prod_ok',0)+total.get('prod_missing',0)}")
finally:
    db.close()