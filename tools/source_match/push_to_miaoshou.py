"""把本地库的 payload（图片 URL 已修好）全量写回妙手草稿。

## 为什么需要这一步

本地 payload 里的图片 URL 已经换成了能访问的 `/products/...` 地址，
但妙手草稿里还是旧的 `/auto-temp/<拼错的名字>`，那些文件不存在 → 404 裂图。

妙手草稿不会自己同步本地库，必须主动保存一次。
"""
import argparse
import json
import warnings

warnings.filterwarnings("ignore")

from db.session import SessionLocal  # noqa: E402
from models import Account, Product  # noqa: E402
from services import account_service, product_service, warehouse_service  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--apply", action="store_true")
ap.add_argument("--limit", type=int, default=0)
args = ap.parse_args()

ids = [x["detailId"] for x in json.load(open("/tmp/box_items.json"))]

db = SessionLocal()
try:
    done = saved = failed = 0
    for did in ids:
        p = (db.query(Product)
             .filter(Product.detail_id == did, Product.deleted_at.is_(None))
             .one_or_none())
        if p is None:
            continue
        done += 1
        if args.limit and done > args.limit:
            break

        acc = db.get(Account, p.account_id)
        if acc is None:
            continue
        client = account_service.account_client(acc)
        try:
            fresh = product_service.detail_block(
                client.shop_detail(p.detail_id, p.shop_id))
            local_notes = str((p.payload or {}).get("notes") or "")
            up_notes = str(fresh["info"].get("notes")
                           or fresh["info"].get("description") or "")
            if local_notes.strip() == up_notes.strip():
                print(f"  {did} 已一致")
                continue
            print(f"  {did} 需写回", end="  ", flush=True)
            if args.apply:
                warehouse_service._save_processed_draft(
                    client, detail_id=p.detail_id, shop_id=p.shop_id,
                    oss_md5=fresh["ossMd5"], payload=dict(p.payload or {}),
                    original=fresh["info"],
                    coverage=((p.payload or {}).get("translation")
                              or {}).get("coverage") or {},
                    pricing_enabled=True)
                db.commit()
            saved += 1
            print("OK")
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            print(f"  {did} 失败 {type(exc).__name__} {str(exc)[:50]}")
            failed += 1
        finally:
            client.close()

    print(f"\n共 {done} 件，写回 {saved}，失败 {failed}（apply={args.apply}）")
finally:
    db.close()