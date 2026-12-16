"""全库图片引用审计：数据库引用的每个 URL，磁盘上到底有没有（2026-12-07）。

只查磁盘，不发 HTTP（快且不受网络影响）。按分区统计。
"""
import sys
import os
import re
from collections import Counter, defaultdict
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

AUTO_DIR = os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", "").strip().rstrip("/")
PROD_DIR = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip().rstrip("/")
AUTO_BASE = os.environ.get("AOHUANG_IMAGE_LOCAL_BASE", "").strip().rstrip("/") + "/"
PROD_BASE = os.environ.get("AOHUANG_IMAGE_PRODUCT_BASE", "").strip().rstrip("/") + "/"

URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)


def variants(path):
    stem, ext = os.path.splitext(path)
    return [path, stem + ".jpg", stem + ".png", stem + ".webp", stem + ".jpeg"]


def exists(directory, rel):
    if not directory or not rel:
        return False
    for cand in variants(rel):
        if os.path.isfile(os.path.join(directory, cand)):
            return True
    return False


# 全库可能被引用的文件（用于反查「文件在别处」）
prod_files = set(os.listdir(PROD_DIR)) if os.path.isdir(PROD_DIR) else set()
auto_files = set(os.listdir(AUTO_DIR)) if os.path.isdir(AUTO_DIR) else set()
prod_stems = {os.path.splitext(f)[0] for f in prod_files}
auto_stems = {os.path.splitext(f)[0] for f in auto_files}

db = SessionLocal()
try:
    products = db.query(Product).all()
    stats = Counter()
    missing_by_product = defaultdict(list)
    missing_samples = []

    for p in products:
        urls = set()
        for field in ("payload", "images", "detail_images", "sku_properties"):
            v = getattr(p, field, None)
            if v is None:
                continue
            urls.update(URL_RE.findall(str(v)))
        for u in urls:
            if u.startswith(PROD_BASE):
                rel = u[len(PROD_BASE):]
                stats["prod_ref"] += 1
                if exists(PROD_DIR, rel):
                    stats["prod_ok"] += 1
                else:
                    stats["prod_missing"] += 1
                    stem = os.path.splitext(rel)[0]
                    if stem in auto_stems:
                        stats["prod_missing_but_in_auto"] += 1
                    elif stem in prod_stems:
                        stats["prod_missing_but_ext_differs"] += 1
                    else:
                        stats["prod_truly_lost"] += 1
                        missing_by_product[p.id].append(u)
                        if len(missing_samples) < 5:
                            missing_samples.append((p.id, p.status, rel))
            elif u.startswith(AUTO_BASE):
                rel = u[len(AUTO_BASE):]
                stats["auto_ref"] += 1
                if exists(AUTO_DIR, rel):
                    stats["auto_ok"] += 1
                else:
                    stats["auto_missing"] += 1
                    stem = os.path.splitext(rel)[0]
                    if stem in prod_stems:
                        stats["auto_missing_but_in_prod"] += 1
                    else:
                        stats["auto_truly_lost"] += 1
                        missing_by_product[p.id].append(u)
            else:
                stats["external"] += 1

    print("=== 引用统计 ===")
    for k in ("prod_ref", "prod_ok", "prod_missing", "prod_missing_but_in_auto",
              "prod_missing_but_ext_differs", "prod_truly_lost",
              "auto_ref", "auto_ok", "auto_missing", "auto_missing_but_in_prod",
              "auto_truly_lost", "external"):
        if stats[k]:
            print(f"  {k}: {stats[k]}")

    print("")
    print(f"=== 有真丢失图片的商品: {len(missing_by_product)} 件 ===")
    for pid, urls in list(missing_by_product.items())[:12]:
        p = db.get(Product, pid)
        print(f"  pid={pid} acc={p.account_id} status={p.status} claimed={p.claimed} "
              f"丢失 {len(urls)} 张")
    print("")
    print("=== 真丢失样本 ===")
    for pid, st, rel in missing_samples:
        print(f"  pid={pid} status={st}  {rel}")
finally:
    db.close()