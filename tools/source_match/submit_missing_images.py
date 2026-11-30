"""把 payload 里「没有对应 image_job」的原图补提交翻译，等完成后写回。

用于历史遗留：早期流程只提交了部分图，payload 里剩下的原图从未进过任务表，
`apply_image_results` 找不到映射就跳过，于是这些图永远带中文。
"""
import argparse
import re
import sys
import time
import warnings

warnings.filterwarnings("ignore")

from db.session import SessionLocal  # noqa: E402
from models import Account, ImageJob, Product  # noqa: E402
from services import account_service, image_service, product_service, warehouse_service  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("detail_id")
ap.add_argument("--apply", action="store_true")
ap.add_argument("--wait", type=int, default=180)
args = ap.parse_args()
DID = args.detail_id

db = SessionLocal()
try:
    p = (db.query(Product)
         .filter(Product.detail_id == DID, Product.deleted_at.is_(None))
         .one_or_none())
    if p is None:
        print("没找到")
        sys.exit()

    payload = dict(p.payload or {})
    known = {str(j.source_url or "").strip()
             for j in (db.query(ImageJob).filter(ImageJob.product_id == p.id).all())}

    # payload 里所有 auto-temp 原图
    cand = []
    for url in (payload.get("imgUrls") or []):
        u = str(url)
        # 原图可能落在两个区：auto-temp（临时）或 products（已入库搬运过）。
        # 两个都要算「可能没翻译」，否则入库后那批图永远漏掉。
        if ("/auto-temp/store-" in u or "/products/store-" in u) and u not in known:
            cand.append(("main", u))
    notes = str(payload.get("notes") or "")
    for u in re.findall(r"https?://[^\s\"'<>]+", notes):
        if ("/auto-temp/store-" in u or "/products/store-" in u) and u not in known:
            cand.append(("detail", u))

    # 去重
    seen = set()
    uniq = []
    for src, u in cand:
        if u in seen:
            continue
        seen.add(u)
        uniq.append((src, u))

    print(f"未提交过的原图 {len(uniq)} 张")
    for s, u in uniq:
        print("  %-7s %s" % (s, u[-55:]))
    if not uniq:
        sys.exit()
    if not args.apply:
        print("（加 --apply 才提交，会扣费）")
        sys.exit()

    items = [{"productId": str(p.id), "detailId": DID, "source": s, "url": u}
             for s, u in uniq]
    result = image_service.translate(db, {"items": items, "size": "1:1"})
    jobs = result.get("jobs") or []
    print(f"\n提交 {len(jobs)} 个任务")
    ids = [j.get("id") for j in jobs if j.get("id")]
    for j in jobs:
        print("  ", str(j.get("id", ""))[:10], j.get("status"), j.get("message"))

    deadline = time.time() + args.wait
    while time.time() < deadline and ids:
        db.expire_all()
        rows = (db.query(ImageJob).filter(ImageJob.id.in_(ids))
                .populate_existing().all())
        if all(r.status in ("ready", "failed", "unknown") for r in rows):
            break
        time.sleep(8)
    print("等待结束，状态：")
    for r in (db.query(ImageJob).filter(ImageJob.id.in_(ids))
              .populate_existing().all()):
        print("  ", r.id[:10], r.status, r.message)

    # 写回
    account = db.get(Account, p.account_id)
    client = account_service.account_client(account)
    try:
        fresh = product_service.detail_block(client.shop_detail(p.detail_id, p.shop_id))
        payload2 = dict(p.payload or {})
        rep = warehouse_service.apply_image_results(db, p, payload2)
        print("\napply 结果：", {k: rep.get(k) for k in
                                ("replaced", "main", "detail", "sku", "error")})
        if rep.get("replaced"):
            warehouse_service._save_processed_draft(
                client, detail_id=p.detail_id, shop_id=p.shop_id,
                oss_md5=fresh["ossMd5"], payload=payload2, original=fresh["info"],
                coverage=(payload2.get("translation") or {}).get("coverage") or {},
                pricing_enabled=True)
            p.payload = payload2
            p.images = product_service.main_images(payload2)
            p.detail_images = product_service.detail_images(payload2)
            p.sku_properties = product_service.sku_properties(payload2)
            if p.images:
                p.cover = p.images[0]
            p.revision = int(p.revision or 0) + 1
            p.draft_verified_revision = p.revision
            db.commit()
            print("已写回妙手并落库")
    finally:
        client.close()
finally:
    db.close()