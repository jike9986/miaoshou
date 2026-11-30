"""把本地有、但没成功上传到图床的译文图补传，并把新地址写回 payload。"""
import argparse
import os
import re
import warnings

warnings.filterwarnings("ignore")

from core.config import get_settings  # noqa: E402
from db.session import SessionLocal  # noqa: E402
from models import Account, ImageJob, Product  # noqa: E402
from services import account_service, image_upload, product_service, warehouse_service  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    settings = get_settings()
    results_dir = settings.image_results_dir
    db = SessionLocal()
    try:
        products = (db.query(Product)
                    .filter(Product.deleted_at.is_(None),
                            Product.automation_result.is_(True)).all())
        fixed_items = 0
        for p in products:
            payload = p.payload or {}
            notes = str(payload.get("notes") or "")
            urls = list(payload.get("imgUrls") or [])
            urls += re.findall(r"https?://[^\s\"'<>]+", notes)
            stale = []
            for u in set(str(x) for x in urls):
                name = u.rsplit("/", 1)[-1]
                path = f"/var/www/tk-product-automation/{u.split('/tk-product-automation/', 1)[-1]}"
                if not os.path.isfile(path):
                    stale.append(name)
            if not stale:
                continue

            # 这些文件名对应的 job：找 filename 以该名字结尾的
            jobs = (db.query(ImageJob)
                    .filter(ImageJob.product_id == p.id,
                            ImageJob.status == "ready").all())
            by_name = {}
            for job in jobs:
                if job.filename:
                    by_name[job.filename] = job

            mapping = {}
            for name in stale:
                job = by_name.get(name)
                if job is None:
                    print(f"  {p.detail_id} {name[:16]} 无对应任务，跳过")
                    continue
                target = results_dir / job.filename
                if not target.is_file():
                    print(f"  {p.detail_id} {name[:16]} 本地文件也没有，跳过")
                    continue
                try:
                    new_url = image_upload.upload_image(target, timeout=30)
                except Exception as exc:  # noqa: BLE001
                    print(f"  {p.detail_id} {name[:16]} 上传失败 {type(exc).__name__}")
                    continue
                if new_url and new_url.startswith("https://"):
                    mapping[name] = new_url
                    print(f"  {p.detail_id} {name[:16]} -> 补传成功")

            if not mapping:
                continue
            print(f"  {p.detail_id} 需重写 {len(mapping)} 处")
            fixed_items += 1
            if not args.apply:
                continue

            # 重写 payload
            new_notes = notes
            for old_name, new_url in mapping.items():
                new_notes = re.sub(
                    r"https?://[^\s\"'<>]*/" + re.escape(old_name),
                    new_url, new_notes)
            if new_notes != notes:
                payload["notes"] = new_notes
            new_mains = []
            for u in (payload.get("imgUrls") or []):
                name = str(u).rsplit("/", 1)[-1]
                new_mains.append(mapping.get(name, u))
            if new_mains:
                payload["imgUrls"] = new_mains
            p.payload = payload

            account = db.get(Account, p.account_id)
            client = account_service.account_client(account)
            try:
                fresh = product_service.detail_block(
                    client.shop_detail(p.detail_id, p.shop_id))
                warehouse_service._save_processed_draft(
                    client, detail_id=p.detail_id, shop_id=p.shop_id,
                    oss_md5=fresh["ossMd5"], payload=dict(payload),
                    original=fresh["info"],
                    coverage=(payload.get("translation") or {}).get("coverage") or {},
                    pricing_enabled=True)
            finally:
                client.close()
            p.images = product_service.main_images(payload)
            p.detail_images = product_service.detail_images(payload)
            p.revision = int(p.revision or 0) + 1
            p.draft_verified_revision = p.revision
            db.commit()
            print(f"  {p.detail_id} 已写回妙手")

        print(f"\n涉及商品 {fixed_items} 件（apply={args.apply}）")
    finally:
        db.close()


if __name__ == "__main__":
    main()