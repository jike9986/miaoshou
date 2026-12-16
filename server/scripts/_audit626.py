"""专查「成品仓库」当前商品的全部图片字段（2026-12-07）。"""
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
    stem, _ = os.path.splitext(rel)
    for ext in ("", ".jpg", ".png", ".webp", ".jpeg"):
        name = rel if not ext else stem + ext
        if os.path.isfile(os.path.join(directory, name)):
            return True
    return False


def check_url(u):
    """返回 ok / missing_prod / missing_auto / external"""
    if u.startswith(PROD_BASE):
        return "ok" if on_disk(PROD_DIR, u[len(PROD_BASE):]) else "missing_prod"
    if u.startswith(AUTO_BASE):
        return "ok" if on_disk(AUTO_DIR, u[len(AUTO_BASE):]) else "missing_auto"
    return "external"


db = SessionLocal()
try:
    # 成品仓库口径：ready + 非归档
    prods = db.query(Product).filter(
        Product.status != "archived", Product.status == "ready").all()
    print(f"=== status='ready' 商品数: {len(prods)} ===")

    stats = Counter()
    missing_products = {}
    cover_missing = 0
    thumbs_missing = 0

    for p in prods:
        urls = set()
        for field in ("payload", "images", "detail_images", "sku_properties"):
            v = getattr(p, field, None)
            if v is None:
                continue
            urls.update(URL_RE.findall(str(v)))
        # cover 单独列（顶图，列表页用它）
        cover = str(p.cover or "")
        if cover:
            urls.add(cover)

        for u in urls:
            r = check_url(u)
            stats[r] += 1
            if r in ("missing_prod", "missing_auto"):
                missing_products.setdefault(p.id, []).append((r, u))
        if cover:
            if check_url(cover) != "ok":
                cover_missing += 1

    print("")
    print("=== 引用状态 ===")
    for k, v in stats.most_common():
        print(f"  {k}: {v}")
    print(f"  其中 cover 字段异常商品: {cover_missing}")

    print("")
    print(f"=== 有缺失图片的商品: {len(missing_products)} 件 ===")
    for pid, lst in list(missing_products.items())[:15]:
        p = db.get(Product, pid)
        print(f"  pid={pid} acc={p.account_id} status={p.status} 缺 {len(lst)} 张")
        for r, u in lst[:2]:
            print(f"      [{r}] {u[:95]}")
finally:
    db.close()