import sys, os, re
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

AUTO_BASE = os.environ.get("AOHUANG_IMAGE_LOCAL_BASE", "").strip().rstrip("/")
PROD_BASE = os.environ.get("AOHUANG_IMAGE_PRODUCT_BASE", "").strip().rstrip("/")
URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)
NAMES = ["58814421fd972fe9d1718fef01dfc27b30c87da704e5d2b3677ceade34fa644f",
         "738624c5042352e1d99b3a37671a07871d574a90fc7bb78299b39a00bac8a1b8"]

db = SessionLocal()
try:
    print("=== 精确检查：还有没有 auto-temp/ 前缀指向这两个文件 ===")
    bad = 0
    for p in db.query(Product).all():
        txt = ""
        for f in ("payload", "images", "detail_images", "sku_properties", "cover"):
            v = getattr(p, f, None)
            if v is not None:
                txt += str(v)
        for n in NAMES:
            if f"auto-temp/{n}" in txt:
                bad += 1
                print(f"  仍指临时区: pid={p.id} {p.status} {n[:20]}")
            elif f"products/{n}" in txt:
                print(f"  ✓ pid={p.id} {p.status} 已改为 products/{n[:20]}…")
    print(f"\n  仍指向临时区: {bad} 处")

    print("")
    print("=== 全库扫描：任何商品还引用 auto-temp 且文件不存在 ===")
    still = 0
    for p in db.query(Product).all():
        txt = ""
        for f in ("payload", "images", "detail_images", "sku_properties", "cover"):
            v = getattr(p, f, None)
            if v is not None:
                txt += str(v)
        for u in set(URL_RE.findall(txt)):
            if u.startswith(AUTO_BASE + "/"):
                rel = u[len(AUTO_BASE) + 1:]
                s = rel.rsplit(".", 1)[0]
                if not any(os.path.isfile(os.path.join(
                        os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", ""), s + e))
                        for e in (".jpg", ".png", ".webp", ".jpeg")):
                    still += 1
                    if still <= 5:
                        print(f"  pid={p.id} {p.status} {rel[:60]}")
    print(f"  失效 auto-temp 引用: {still} 处")
finally:
    db.close()