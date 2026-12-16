"""查「全原图·无译文任务」的商品为什么没有翻译任务（2026-12-07）。"""
import sys
import json
import re
from collections import Counter
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.image_job import ImageJob
from models.product import Product

URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)
HEX64 = re.compile(r"^[0-9a-f]{64}$", re.I)


def stem(u):
    return str(u).split("?")[0].rsplit("/", 1)[-1].rsplit(".", 1)[0]


db = SessionLocal()
try:
    prods = (db.query(Product)
             .filter(Product.claimed.is_(True), Product.deleted_at.is_(None),
                     Product.status != "archived")
             .order_by(Product.id).all())
    no_job = []
    for p in prods:
        has_job = db.query(ImageJob.id).filter(ImageJob.product_id == p.id).first()
        if has_job:
            continue
        urls = set()
        for f in ("payload", "images", "detail_images", "sku_properties"):
            v = getattr(p, f, None)
            if v is not None:
                urls.update(URL_RE.findall(str(v)))
        if urls:
            no_job.append(p)

    print(f"=== 完全没有图片任务的商品: {len(no_job)} 件 ===")
    print("\n前 10 件的 automation_images 状态:")
    for p in no_job[:10]:
        ai = p.automation_images if isinstance(p.automation_images, dict) else {}
        print(f"  pid={p.id} acc={p.account_id} {p.status}")
        print(f"    automation_images: requested={ai.get('requested')} "
              f"submitted={ai.get('submitted')} failed={ai.get('failed')} "
              f"completed={ai.get('completed')}")
        print(f"    reason={str(ai.get('reason') or '')[:60]}")
        print(f"    operator={p.operator_id} 图{len(p.images or [])}")

    print("\n=== 汇总：这些商品的 automation_images 情况 ===")
    kinds = Counter()
    for p in no_job:
        ai = p.automation_images if isinstance(p.automation_images, dict) else {}
        req = ai.get("requested")
        if ai is None or not ai:
            kinds["automation_images 为空（老数据）"] += 1
        elif req == 0:
            kinds["requested=0（OCR 判定无需翻译）"] += 1
        elif req:
            kinds[f"requested={req} 但没生成任务"] += 1
        else:
            kinds["其他"] += 1
    for k, n in kinds.most_common():
        print(f"  {k}: {n} 件")
finally:
    db.close()