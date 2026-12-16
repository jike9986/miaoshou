"""查 payload 里的图是原图还是翻译图（2026-12-07）。"""
import sys
import json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.image_job import ImageJob
from models.product import Product

PID = 723
db = SessionLocal()
try:
    p = db.get(Product, PID)
    pl = p.payload if isinstance(p.payload, dict) else {}
    print(f"=== pid={PID} ===")
    print(f"  images 列 ({len(p.images or [])} 张):")
    for u in (p.images or [])[:4]:
        print(f"    {str(u)[:100]}")
    print(f"  payload.imgUrls ({len(pl.get('imgUrls') or [])} 张):")
    for u in (pl.get("imgUrls") or [])[:4]:
        print(f"    {str(u)[:100]}")

    print("\n=== ImageJob 全部字段（看有没有翻译结果 URL）===")
    jobs = db.query(ImageJob).filter(ImageJob.product_id == PID).all()
    print(f"  {len(jobs)} 个任务")
    if jobs:
        j = jobs[0]
        cols = [c.name for c in j.__table__.columns]
        print(f"  字段: {cols}")
        print("")
        for j in jobs[:4]:
            print(f"  job={j.id[:14]} status={j.status} source={j.source}")
            print(f"    source_url = {str(j.source_url)[:100]}")
            for col in ("result_url", "target_url", "translated_url", "output_url",
                        "oss_url", "file_url", "url"):
                if hasattr(j, col):
                    print(f"    {col} = {str(getattr(j, col))[:100]}")
            print(f"    upstream_status = {str(j.upstream_status)[:40]}")
finally:
    db.close()