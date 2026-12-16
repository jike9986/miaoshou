"""诊断 pid=853 为什么写不回译文（2026-12-07）。"""
import sys
import json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.image_job import ImageJob
from models.product import Product
from services import image_upload, warehouse_service

PID = int(sys.argv[1]) if len(sys.argv) > 1 else 853

db = SessionLocal()
try:
    p = db.get(Product, PID)
    pl = p.payload if isinstance(p.payload, dict) else {}
    print(f"=== pid={PID} ===")
    print(f"  payload.imgUrls ({len(pl.get('imgUrls') or [])}):")
    for u in (pl.get("imgUrls") or [])[:5]:
        print(f"    {str(u)[:95]}")

    jobs = db.query(ImageJob).filter(ImageJob.product_id == PID).all()
    print(f"\n  ImageJob {len(jobs)} 个:")
    ready = []
    for j in jobs:
        has = bool(j.filename or str(j.result_url or "").startswith("https://"))
        print(f"    {j.id[:12]} status={j.status:<8} source={j.source:<7} "
              f"有结果={has} filename={str(j.filename)[:20]}")
        print(f"        source_url = {str(j.source_url)[:95]}")
        if j.status == "ready" and has:
            ready.append(j)
    print(f"\n  ready 且有结果: {len(ready)}")

    print("\n=== 逐个试 _public_result_url ===")
    for j in ready[:5]:
        url = warehouse_service._public_result_url(j)
        print(f"    {j.id[:12]} → {url[:90] if url else '(空)'}")

    print("\n=== 试 zone_equivalent 匹配 ===")
    first_job = ready[0] if ready else None
    for u in (pl.get("imgUrls") or [])[:5]:
        if first_job:
            eq = image_upload.zone_equivalent(str(u), str(first_job.source_url))
            print(f"    payload {str(u).rsplit('/',1)[-1][:40]} vs job source: {eq}")

    print("\n=== 直接调 apply_image_results ===")
    copy = json.loads(json.dumps(pl))
    rep = warehouse_service.apply_image_results(db, p, copy)
    print(f"  {json.dumps({k: v for k, v in rep.items() if k != 'missing'}, ensure_ascii=False)}")
    print(f"  missing: {len(rep.get('missing') or [])}")
    for m in (rep.get("missing") or [])[:3]:
        print(f"    {str(m)[:90]}")
finally:
    db.close()