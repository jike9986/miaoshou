"""实证：翻译结果到底有没有写进 payload（2026-12-07）。"""
import sys
import json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.image_job import ImageJob
from models.product import Product
from services import warehouse_service

PID = 723
db = SessionLocal()
try:
    p = db.get(Product, PID)
    jobs = db.query(ImageJob).filter(ImageJob.product_id == PID).all()
    ready = [j for j in jobs if j.status == "ready" and (j.filename or j.result_url)]
    print(f"=== pid={PID} ===")
    print(f"  图片任务 {len(jobs)} 个，其中 ready 且有结果 {len(ready)} 个")

    print("\n  源图 URL vs payload URL 对比：")
    pl = p.payload if isinstance(p.payload, dict) else {}
    iu = [str(u) for u in (pl.get("imgUrls") or [])]
    for j in ready[:3]:
        src = str(j.source_url or "")
        stem = src.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        in_payload_as_autotemp = any(stem in u and "auto-temp" in u for u in iu)
        in_payload_as_products = any(stem in u and "/products/" in u for u in iu)
        print(f"    job {j.id[:12]}: source_url 含 {stem}")
        print(f"        payload 里有 auto-temp 版本? {in_payload_as_autotemp}")
        print(f"        payload 里有 products  版本? {in_payload_as_products}")

    print("\n=== 直接调 apply_image_results 看替换了几处 ===")
    payload_copy = json.loads(json.dumps(pl))
    rep = warehouse_service.apply_image_results(db, p, payload_copy)
    print(f"  {json.dumps({k: v for k, v in rep.items() if k != 'missing'}, ensure_ascii=False)}")
    print(f"  missing（拿不到译文地址的源图）: {len(rep.get('missing') or [])} 张")

    print("\n=== 替换后 payload.imgUrls 有没有变化 ===")
    new_iu = [str(u) for u in (payload_copy.get("imgUrls") or [])]
    changed = sum(1 for a, b in zip(iu, new_iu) if a != b)
    print(f"  变化 {changed}/{len(iu)} 处")
    for a, b in list(zip(iu, new_iu))[:3]:
        print(f"    旧: {a[:88]}")
        print(f"    新: {b[:88]}")
finally:
    db.close()