"""真丢失图片按商品状态分组（2026-12-07）。只查磁盘，不发网络。"""
import sys
import os
import re
from collections import Counter, defaultdict
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

PROD_DIR = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip().rstrip("/")
PROD_BASE = os.environ.get("AOHUANG_IMAGE_PRODUCT_BASE", "").strip().rstrip("/") + "/"
URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)


def exists(rel):
    stem, _ = os.path.splitext(rel)
    for ext in ("", ".jpg", ".png", ".webp", ".jpeg"):
        name = rel if not ext else stem + ext
        if os.path.isfile(os.path.join(PROD_DIR, name)):
            return True
    return False


db = SessionLocal()
try:
    by_status = Counter()
    by_account = Counter()
    lost_products = defaultdict(int)
    for p in db.query(Product).all():
        urls = set()
        for field in ("payload", "images", "detail_images", "sku_properties"):
            v = getattr(p, field, None)
            if v is None:
                continue
            urls.update(URL_RE.findall(str(v)))
        for u in urls:
            if not u.startswith(PROD_BASE):
                continue
            rel = u[len(PROD_BASE):]
            if not exists(rel):
                lost_products[p.id] += 1
                by_status[p.status] += 1
                by_account[p.account_id] += 1

    print("=== 真丢失图片按商品状态 ===")
    for s, n in by_status.most_common():
        print(f"  {s}: {n} 张")

    print("")
    print("=== 按账号 ===")
    for a, n in by_account.most_common():
        print(f"  account {a}: {n} 张")

    print("")
    print(f"=== 受影响商品 {len(lost_products)} 件，按状态 ===")
    st = Counter()
    for pid in lost_products:
        p = db.get(Product, pid)
        if p:
            st[p.status] += 1
    for s, n in st.most_common():
        print(f"  {s}: {n} 件")

    print("")
    non_archived = [pid for pid in lost_products
                    if (db.get(Product, pid).status != "archived")]
    print(f"=== 非归档商品（当前在用的）: {len(non_archived)} 件 ===")
    for pid in sorted(non_archived)[:15]:
        p = db.get(Product, pid)
        print(f"  pid={pid} acc={p.account_id} status={p.status} claimed={p.claimed} "
              f"丢失 {lost_products[pid]} 张")
finally:
    db.close()