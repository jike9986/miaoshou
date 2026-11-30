"""把本地库和妙手草稿的图片地址对齐（本地已是 products/，妙手还是 auto-temp/ 的）。"""
import argparse
import warnings

warnings.filterwarnings("ignore")

from db.session import SessionLocal  # noqa: E402
from models import Account, Product  # noqa: E402
from services import account_service, product_service, warehouse_service  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    db = SessionLocal()
    try:
        rows = (db.query(Product)
                .filter(Product.deleted_at.is_(None),
                        Product.automation_result.is_(True))
                .order_by(Product.updated_at.desc()).all())

        todo = []
        for p in rows:
            payload = p.payload or {}
            notes = str(payload.get("notes") or "")
            mains = payload.get("imgUrls") or []
            if "/products/" not in notes and "/products/" not in str(mains):
                continue  # 本地没有 products/ 地址，无需对齐
            todo.append(p)

        print(f"本地已是 products/ 的商品 {len(todo)} 件（apply={args.apply}）")
        if args.limit:
            todo = todo[:args.limit]

        fixed = same = failed = 0
        for p in todo:
            try:
                account = db.get(Account, p.account_id)
                client = account_service.account_client(account)
                try:
                    fresh = product_service.detail_block(
                        client.shop_detail(p.detail_id, p.shop_id))
                    upstream = str(fresh["info"].get("notes")
                                   or fresh["info"].get("description") or "")
                    local = str((p.payload or {}).get("notes") or "")
                    if upstream.strip() == local.strip():
                        same += 1
                        continue
                    print(f"  {p.detail_id} 妙手需更新 ...", end=" ", flush=True)
                    if args.apply:
                        warehouse_service._save_processed_draft(
                            client, detail_id=p.detail_id, shop_id=p.shop_id,
                            oss_md5=fresh["ossMd5"], payload=dict(p.payload or {}),
                            original=fresh["info"],
                            coverage=((p.payload or {}).get("translation")
                                      or {}).get("coverage") or {},
                            pricing_enabled=True)
                    print("完成")
                    fixed += 1
                finally:
                    client.close()
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                print(f"失败：{type(exc).__name__} {str(exc)[:60]}")
                failed += 1

        print(f"\n需更新 {fixed} 件，已一致 {same} 件，失败 {failed} 件")
    finally:
        db.close()


if __name__ == "__main__":
    main()