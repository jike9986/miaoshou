"""精确审计：payload 里的图是原图还是译文（2026-12-07 修正版）。

判据（比第一版严格）：
  对每个 payload 图片 URL 取 stem——
    · stem 是 64 位十六进制  → 这是 ImageJob 结果的哈希名 = **译文图**
    · stem 形如 store-xxxx / 40位hex → **原图**（固化时按源图命名）
  只有当「原图 stem」在 ready 的 ImageJob.source_url 里能找到时，
  才说明「译文已就绪但没写进 payload」= 真需要修。
"""
import sys
import os
import re
from collections import Counter
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.image_job import ImageJob
from models.product import Product

URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)
HEX64 = re.compile(r"^[0-9a-f]{64}$", re.I)


def stem_of(u):
    return str(u).split("?")[0].rsplit("/", 1)[-1].rsplit(".", 1)[0]


def is_translation_stem(s):
    return bool(HEX64.match(s))


db = SessionLocal()
try:
    prods = db.query(Product).filter(Product.status.in_(["ready", "published"])).all()
    jobs_by_product = {}
    for j in db.query(ImageJob).filter(ImageJob.status == "ready").all():
        jobs_by_product.setdefault(j.product_id, []).append(j)

    stats = Counter()
    fixable = []
    for p in prods:
        urls = set()
        for f in ("payload", "images", "detail_images", "sku_properties"):
            v = getattr(p, f, None)
            if v is not None:
                urls.update(URL_RE.findall(str(v)))
        if not urls:
            continue
        trans = [u for u in urls if is_translation_stem(stem_of(u))]
        orig = [u for u in urls if not is_translation_stem(stem_of(u))]
        if trans and not orig:
            stats["all_translated"] += 1
            continue
        if not trans and not orig:
            continue
        jobs = jobs_by_product.get(p.id, [])
        ready_src_stems = {stem_of(j.source_url) for j in jobs
                           if j.filename or str(j.result_url or "").startswith("https://")}
        orig_stems = {stem_of(u) for u in orig}
        matchable = orig_stems & ready_src_stems
        if matchable:
            stats["has_unapplied"] += 1
            fixable.append((p, len(matchable), len(orig_stems)))
        elif trans:
            stats["partial_translated"] += 1
        else:
            stats["original_no_translation"] += 1

    print(f"=== 在用商品 {len(prods)} 件 ===")
    print(f"  全部是译文: {stats['all_translated']} 件")
    print(f"  译文已就绪但 payload 仍是原图（真需要修）: {stats['has_unapplied']} 件")
    print(f"  部分译文 + 部分原图（原图无译文）: {stats['partial_translated']} 件")
    print(f"  全是原图且没有译文: {stats['original_no_translation']} 件")

    print("")
    print("=== 真需要修的前 15 件 ===")
    for p, n_match, n_orig in fixable[:15]:
        print(f"  pid={p.id} acc={p.account_id} {p.status} "
              f"可换 {n_match}/{n_orig} 张  标题={str(p.title)[:24]}")
finally:
    db.close()