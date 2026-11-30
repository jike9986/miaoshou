"""把还没替换的图（主图前 3 张 + SKU 图）按现有译文任务强制替换。

用于 `apply_image_results` 没覆盖到的边角：同一张图有多个 job（重提过），
`replacements` 是按 URL 建的字典，后写的覆盖前面的，某些 URL 就没进映射。
这里直接按「源 URL → 最新 ready job 的译文 URL」全量重建一次。
"""
import argparse
import re
import sys
import warnings

warnings.filterwarnings("ignore")

from db.session import SessionLocal  # noqa: E402
from models import Account, ImageJob, Product  # noqa: E402
from services import account_service, product_service, warehouse_service  # noqa: E402

DID = sys.argv[1]
ap = argparse.ArgumentParser()
ap.add_argument("detail_id")
ap.add_argument("--apply", action="store_true")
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

    # 建立 源URL → 译文公网URL（同一源有多条 job 时取最新 ready 的）
    mapping = {}
    jobs = (db.query(ImageJob)
            .filter(ImageJob.product_id == p.id,
                    ImageJob.status == "ready")
            .order_by(ImageJob.created_at.asc()).all())
    for job in jobs:
        src = str(job.source_url or "").strip()
        if not src or not job.filename:
            continue
        target = warehouse_service._public_result_url(job, None)
        if target:
            mapping[src] = target
    print(f"可用译文映射 {len(mapping)} 条")

    payload = dict(p.payload or {})

    # 主图
    mains = list(payload.get("imgUrls") or [])
    hit_main = 0
    for i, url in enumerate(mains):
        url = str(url)
        if url in mapping:
            mains[i] = mapping[url]
            hit_main += 1
    if hit_main:
        payload["imgUrls"] = mains

    # 详情图
    notes = str(payload.get("notes") or "")
    urls = re.findall(r"https?://[^\s\"'<>]+", notes)
    hit_detail = 0
    for url in urls:
        if url in mapping:
            notes = notes.replace(url, mapping[url])
            hit_detail += 1
    if hit_detail:
        payload["notes"] = notes

    # SKU 图
    props = payload.get("skuPropertyList") or []
    hit_sku = 0
    for prop in props:
        for val in (prop.get("attrValueList") or []):
            for field in ("imgUrl", "imageUrl"):
                v = val.get(field)
                if isinstance(v, str) and v in mapping:
                    val[field] = mapping[v]
                    hit_sku += 1
            arr = val.get("imgUrls")
            if isinstance(arr, list):
                for i, v in enumerate(arr):
                    if isinstance(v, str) and v in mapping:
                        arr[i] = mapping[v]
                        hit_sku += 1
    if hit_sku:
        payload["skuPropertyList"] = props

    print(f"命中：主图 {hit_main} 详情 {hit_detail} SKU {hit_sku}")

    if not (hit_main + hit_detail + hit_sku):
        print("没有命中，退出")
        sys.exit()

    if not args.apply:
        print("（加 --apply 才写）")
        sys.exit()

    account = db.get(Account, p.account_id)
    client = account_service.account_client(account)
    try:
        fresh = product_service.detail_block(client.shop_detail(p.detail_id, p.shop_id))
        warehouse_service._save_processed_draft(
            client, detail_id=p.detail_id, shop_id=p.shop_id,
            oss_md5=fresh["ossMd5"], payload=payload, original=fresh["info"],
            coverage=(payload.get("translation") or {}).get("coverage") or {},
            pricing_enabled=True)
    finally:
        client.close()

    p.payload = payload
    p.images = product_service.main_images(payload)
    p.detail_images = product_service.detail_images(payload)
    p.sku_properties = product_service.sku_properties(payload)
    if p.images:
        p.cover = p.images[0]
    p.revision = int(p.revision or 0) + 1
    p.draft_verified_revision = p.revision
    db.commit()
    print("已写回妙手并落库")
finally:
    db.close()