"""把已完成翻译、但 payload 里仍是原图的商品，用译图重写并保存到妙手。

## 背景

图片翻译任务早就 `ready`、译文图也上传了，但 `payload.notes` / `imgUrls`
里仍是 `store-xxx.jpg` 原图。原因见 collect_box.py 的注释：线程里
`db.refresh(row)` 把刚算好的 payload 冲掉，落库的是旧值。

现在 `apply_image_results()` 本身是对的（实测能替换 17 处），所以这里
对每件商品重跑一次：算 → 校验真的换了 → 写妙手 → 落库。

## 安全边界

  · 只处理 `automation_images.completed=true` 且 `failed=0` 的商品；
  · `apply_image_results` 报告 `replaced > 0` 才继续；
  · 写妙手前后都不碰标题/价格/重量/SKU 主键（只换图片 URL）。
"""
import argparse
import os
import sys
import warnings

import psycopg

warnings.filterwarnings("ignore")

from copy import deepcopy  # noqa: E402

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
                .order_by(Product.updated_at.desc())
                .all())
        todo = []
        for p in rows:
            ai = p.automation_images or {}
            if ai.get("completed") is not True or int(ai.get("failed") or 0) > 0:
                continue
            payload = p.payload or {}
            notes = str(payload.get("notes") or "")
            mains = payload.get("imgUrls") or []
            # 判断「还有原图没换」：auto-temp 里 store- 开头的是原图
            stale = sum(1 for u in mains if "/auto-temp/store-" in str(u))
            stale += notes.count("/auto-temp/store-")
            if stale == 0:
                continue
            todo.append((p, stale))

        print(f"需要重写图片地址的商品 {len(todo)} 件（apply={args.apply}）\n")
        if args.limit:
            todo = todo[:args.limit]

        fixed = failed = 0
        for p, stale in todo:
            print(f"  {p.detail_id} 原图残留 {stale} 处 ...", end=" ", flush=True)
            try:
                account = db.get(Account, p.account_id)
                if account is None:
                    print("跳过（账号不存在）")
                    failed += 1
                    continue
                client = account_service.account_client(account)
                try:
                    fresh = product_service.detail_block(
                        client.shop_detail(p.detail_id, p.shop_id))
                    original = fresh["info"]
                    payload = deepcopy(p.payload or {})
                    report = warehouse_service.apply_image_results(db, p, payload)
                    if not report.get("replaced"):
                        print(f"跳过（没命中：{report.get('error') or '无译文'}）")
                        failed += 1
                        continue
                    if args.apply:
                        warehouse_service._save_processed_draft(
                            client, detail_id=p.detail_id, shop_id=p.shop_id,
                            oss_md5=fresh["ossMd5"], payload=payload,
                            original=original,
                            coverage=(payload.get("translation") or {}).get("coverage") or {},
                            pricing_enabled=True)
                        p.payload = payload
                        p.images = product_service.main_images(payload)
                        p.detail_images = product_service.detail_images(payload)
                        p.sku_properties = product_service.sku_properties(payload)
                        if p.images:
                            p.cover = p.images[0]
                        p.revision = int(p.revision or 0) + 1
                        p.draft_verified_revision = p.revision
                        db.commit()
                    print(f"换了 {report['replaced']} 处"
                          f"（主图{report['main']} 详情{report['detail']} SKU{report['sku']}）")
                    fixed += 1
                finally:
                    client.close()
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                print(f"失败：{type(exc).__name__} {str(exc)[:70]}")
                failed += 1

        print(f"\n完成 {fixed} 件，失败 {failed} 件")
    finally:
        db.close()


if __name__ == "__main__":
    main()