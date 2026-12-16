"""审计：哪些商品的 payload 还是原图、而翻译图其实已经就绪（2026-12-07）。"""
import sys
import os
import re
from collections import Counter
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.image_job import ImageJob
from models.product import Product
from services import warehouse_service

AUTO_DIR = os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", "").strip().rstrip("/")
PROD_DIR = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip().rstrip("/")
URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)


def stem_of(u):
    return str(u).split("?")[0].rsplit("/", 1)[-1].rsplit(".", 1)[0]


def exists(d, name):
    if not d:
        return False
    s = name.rsplit(".", 1)[0]
    return any(os.path.isfile(os.path.join(d, s + e))
               for e in (".jpg", ".png", ".webp", ".jpeg"))


db = SessionLocal()
try:
    prods = db.query(Product).filter(Product.status.in_(["ready", "published"])).all()
    print(f"=== 在用商品 {len(prods)} 件 ===")

    stats = Counter()
    need_fix = []
    for p in prods:
        pl = p.payload if isinstance(p.payload, dict) else {}
        urls = set()
        for f in ("payload", "images", "detail_images", "sku_properties"):
            v = getattr(p, f, None)
            if v is not None:
                urls.update(URL_RE.findall(str(v)))
        if not urls:
            continue
        stems = {stem_of(u) for u in urls}
        jobs = db.query(ImageJob).filter(ImageJob.product_id == p.id,
                                         ImageJob.status == "ready").all()
        if not jobs:
            stats["no_jobs"] += 1
            continue
        # 有译文结果的源图 stem
        translated_stems = set()
        for j in jobs:
            if not (j.filename or str(j.result_url or "").startswith("https://")):
                continue
            translated_stems.add(stem_of(j.source_url))
        # payload 里还有几张是「源图 stem」（说明没换成译文）
        still_original = stems & translated_stems
        if still_original:
            stats["has_unapplied"] += 1
            need_fix.append((p, len(still_original), len(translated_stems)))
        else:
            stats["ok"] += 1

    print("")
    print(f"  译文已就绪但 payload 仍是原图: {stats['has_unapplied']} 件")
    print(f"  payload 已是译文: {stats['ok']} 件")
    print(f"  没有任何图片任务: {stats['no_jobs']} 件")

    print("")
    print(f"=== 需要修的前 15 件 ===")
    for p, n_orig, n_trans in need_fix[:15]:
        print(f"  pid={p.id} acc={p.account_id} {p.status} "
              f"原图残留 {n_orig} 张 / 译文 {n_trans} 张  标题={str(p.title)[:26]}")
finally:
    db.close()