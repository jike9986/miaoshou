"""补齐某件商品卡住的图片任务：把 queued 的重新提交，等结果，再写回 payload。"""
import argparse
import os
import sys
import time
import warnings

import psycopg

warnings.filterwarnings("ignore")

from db.session import SessionLocal  # noqa: E402
from models import ImageJob, Product  # noqa: E402
from services import image_service  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("detail_id")
ap.add_argument("--apply", action="store_true")
args = ap.parse_args()
DID = args.detail_id

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
with psycopg.connect(u) as conn:
    pid = conn.execute("""
        select id from products where detail_id=%s and deleted_at is null
    """, (DID,)).fetchone()
    if not pid:
        print("没找到", DID)
        sys.exit()
    pid = pid[0]
    rows = conn.execute("""
        select id, status, source_url, message from image_jobs
        where product_id=%s and status <> 'ready'
    """, (pid,)).fetchall()

print(f"productId={pid} 未完成图片 {len(rows)} 个：")
for r in rows:
    print("  %s %-8s %s" % (r[0][:10], r[1], str(r[2])[-48:]))

if not args.apply:
    print("\n（加 --apply 才真的重提）")
    sys.exit()

db = SessionLocal()
try:
    product = db.get(Product, pid)
    # 先删掉卡住的 queued 行：`image_service.translate` 见到同 digest 的
    # queued 任务会直接「复用」，不删就永远重提不了。
    for jid, status, url, msg in rows:
        if status == "queued":
            row = db.get(ImageJob, jid)
            if row is not None:
                db.delete(row)
    db.commit()
    print("已删除卡住的 queued 行")

    items = []
    for jid, status, url, msg in rows:
        items.append({
            "productId": str(pid),
            "detailId": DID,
            "source": "main",
            "url": str(url),
        })
    if not items:
        print("没有要重提的")
        sys.exit()
    result = image_service.translate(db, {"items": items, "size": "1:1"})
    jobs = result.get("jobs") or []
    print(f"\n重提 {len(items)} 张，返回 {len(jobs)} 个任务")
    for j in jobs:
        print("  ", j.get("id", "")[:10], j.get("status"), j.get("message"))
finally:
    db.close()