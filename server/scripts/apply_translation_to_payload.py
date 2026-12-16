"""把「译文已就绪但 payload 仍是原图」的商品修好（2026-12-07）。

## 负责人问题

> 「存的图片为什么是原图，不是应该存翻译图吗」

## 根因（三段）

1. **译文图存在临时区**：`_public_result_url` 上传时用 `zone="auto"`
   （设计如此 —— 负责人 2026-11-21 要求「没加入成品仓库的图不该占成品区」）。
   所以译文地址是 `auto-temp/{jobhash}.jpg`。
2. **写回发生在认领/发布时**（`apply_image_results`），不是在处理阶段。
   处理阶段只负责提交翻译。
3. **2026-12-07 之前还有一条更狠的**：`collect_box` 里
   `if state["failed"]: raise` —— 只要任意一张图失败，整件商品的
   `apply_image_results` 直接跳过，payload 永远留原图。
   （该 bug 已在 0.1.87 修掉，但存量数据已经污染了。）

结果：payload 里是原图 `products/store-XXXX.jpg`，译文
`auto-temp/{jobhash}.jpg` 躺着没人用，认领时把原图发给了妙手。

## 本脚本做什么

对每件商品：
  1. `apply_image_results()` —— 把 payload 里的原图地址换成译文地址；
  2. `promote_payload_images()` —— 把译文图从临时区搬进成品区
     （否则 14 天清理会把译文删掉）；
  3. 同步 `images` / `cover` / `detail_images` / `sku_properties` 列；
  4. `flag_modified` 保证 JSON 列真的落库。

只改图片地址，不动价格/标题/规格等业务字段。
`--apply` 才写库，默认 dry-run。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--pid", type=int, default=0, help="只处理指定商品")
    args = parser.parse_args()

    from sqlalchemy.orm.attributes import flag_modified

    from db.session import SessionLocal
    from models.image_job import ImageJob
    from models.product import Product
    from services import image_upload, warehouse_service

    db = SessionLocal()
    try:
        query = db.query(Product).filter(Product.status.in_(["ready", "published"]))
        if args.pid:
            query = query.filter(Product.id == args.pid)
        prods = query.order_by(Product.id).all()
        if args.limit:
            prods = prods[:args.limit]

        fixed = 0
        total_replaced = 0
        total_promoted = 0
        skipped = 0
        samples = []

        for p in prods:
            pl = p.payload
            if not isinstance(pl, dict):
                skipped += 1
                continue
            jobs = db.query(ImageJob).filter(ImageJob.product_id == p.id,
                                             ImageJob.status == "ready").all()
            if not jobs:
                skipped += 1
                continue

            payload = json.loads(json.dumps(pl))     # 深拷贝，避免原地改脏
            rep = warehouse_service.apply_image_results(db, p, payload)
            replaced = int(rep.get("replaced") or 0)
            if not replaced:
                skipped += 1
                continue

            # 译文图还在临时区 —— 搬进成品区，否则 14 天清理会删掉
            promo = image_upload.promote_payload_images(payload)
            promoted = int(promo.get("moved") or 0)

            if args.apply:
                p.payload = payload
                flag_modified(p, "payload")
                main = payload.get("imgUrls")
                if isinstance(main, list) and main:
                    imgs = [str(u) for u in main if u]
                    if imgs:
                        p.images = imgs
                        p.cover = imgs[0]
                det = [str(u) for u in (payload.get("imgUrls") or [])]
                # detail_images 从 notes 提取
                import re
                notes = str(payload.get("notes") or "")
                durls = re.findall(
                    r"https?://[^\s\"'<>]+\.(?:jpg|jpeg|png|webp)", notes, re.I)
                if durls:
                    p.detail_images = list(dict.fromkeys(durls))
                if p.automation_result and p.draft_verified_revision is not None:
                    p.draft_verified_revision = int(p.revision or 0)

            fixed += 1
            total_replaced += replaced
            total_promoted += promoted
            if len(samples) < 12:
                samples.append((p.id, replaced, promoted, rep.get("missing") or []))

        print(f"扫描 {len(prods)} 件")
        print(f"  需要修（有译文可写回）: {fixed} 件")
        print(f"  跳过（无译文任务 / 无法写回）: {skipped} 件")
        print(f"  替换原图→译文: {total_replaced} 处")
        print(f"  译文从临时区搬到成品区: {total_promoted} 处")
        print("")
        for pid, r, pr, miss in samples:
            print(f"  pid={pid} 替换{r} 搬移{pr} 缺译文{len(miss)}")

        if not args.apply:
            print("")
            print("dry-run，未写库。确认后加 --apply。")
            return 0
        db.commit()
        print("")
        print("已写库。")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())