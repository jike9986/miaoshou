"""最终核验：修好的商品图片全部可访问，且是译文（2026-12-07）。"""
import sys
import os
import re
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)
HEX64 = re.compile(r"^[0-9a-f]{64}$", re.I)
PROD_DIR = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip().rstrip("/")


def stem(u):
    return str(u).split("?")[0].rsplit("/", 1)[-1].rsplit(".", 1)[0]


def on_disk(url):
    if "/products/" not in url:
        return None
    rel = url.split("/products/", 1)[-1]
    s = rel.rsplit(".", 1)[0]
    return any(os.path.isfile(os.path.join(PROD_DIR, s + e))
               for e in (".jpg", ".png", ".webp", ".jpeg"))


db = SessionLocal()
try:
    pids = [int(x) for x in sys.argv[1:]] or [853, 857, 752, 797, 855, 723]
    for pid in pids:
        p = db.get(Product, pid)
        if not p:
            print(f"pid={pid} 不存在")
            continue
        urls = set()
        for f in ("payload", "images", "detail_images", "sku_properties"):
            v = getattr(p, f, None)
            if v is not None:
                urls.update(URL_RE.findall(str(v)))
        trans = [u for u in urls if HEX64.match(stem(u))]
        orig = [u for u in urls if not HEX64.match(stem(u))]
        missing_disk = [u for u in urls if on_disk(u) is False]
        print(f"\n=== pid={pid} {str(p.title)[:34]} ===")
        print(f"  译文图 {len(trans)} 张 / 非译文名 {len(orig)} 张")
        print(f"  磁盘缺失 {len(missing_disk)} 张")
        # 抽 4 张实测
        for u in list(trans)[:4]:
            c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "12",
                                "-w", "%{http_code}", u],
                               capture_output=True, text=True, timeout=20).stdout.strip()
            print(f"    [{c}] {u.rsplit('/',1)[-1][:50]}")
finally:
    db.close()