import sys, os, re, subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from collections import Counter
from db.session import SessionLocal
from models.product import Product

PROD_DIR = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip().rstrip("/")
PROD_BASE = os.environ.get("AOHUANG_IMAGE_PRODUCT_BASE", "").strip().rstrip("/") + "/"
URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)


def on_disk(url):
    if not url.startswith(PROD_BASE):
        return None
    rel = url[len(PROD_BASE):]
    s = rel.rsplit(".", 1)[0]
    return any(os.path.isfile(os.path.join(PROD_DIR, s + e))
               for e in (".jpg", ".png", ".webp", ".jpeg"))


db = SessionLocal()
try:
    print("=== 1. 真丢失的图按商品状态分布 ===")
    by = Counter()
    for p in db.query(Product).all():
        urls = set()
        for f in ("payload", "images", "detail_images", "sku_properties", "cover"):
            v = getattr(p, f, None)
            if v is not None:
                urls.update(URL_RE.findall(str(v)))
        for u in urls:
            if u.startswith(PROD_BASE) and on_disk(u) is False:
                by[p.status] += 1
    for s, n in by.most_common():
        print(f"  {s}: {n}")

    print("")
    print("=== 2. 截图里那两条 auto-temp 还有没有商品在用 ===")
    names = ["58814421fd972fe9d1718fef01dfc27b30c87da704e5d2b3677ceade34fa644f",
             "738624c5042352e1d99b3a37671a07871d574a90fc7bb78299b39a00bac8a1b8"]
    found = 0
    for p in db.query(Product).all():
        txt = ""
        for f in ("payload", "images", "detail_images", "sku_properties", "cover"):
            v = getattr(p, f, None)
            if v is not None:
                txt += str(v)
        for n in names:
            if n in txt:
                found += 1
                print(f"  pid={p.id} acc={p.account_id} {p.status} 仍引用 {n[:20]}")
    if not found:
        print("  没有任何商品引用这两张（只存在于历史发布记录里）")

    print("")
    print("=== 3. 抽 6 张在用商品图片实测 HTTP ===")
    urls = []
    for p in db.query(Product).filter(Product.status.in_(["ready", "published"])).limit(40).all():
        for u in (p.images or [])[:2]:
            urls.append(str(u))
    ok = bad = 0
    for u in urls[:6]:
        c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "12",
                            "-w", "%{http_code}", u],
                           capture_output=True, text=True, timeout=20).stdout.strip()
        if c == "200":
            ok += 1
        else:
            bad += 1
            print(f"    [{c}] {u[:90]}")
    print(f"  {ok} 个 200 / {bad} 个失败")
finally:
    db.close()