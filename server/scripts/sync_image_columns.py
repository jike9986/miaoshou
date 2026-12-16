"""把包装列（images / cover / detail_images / sku_properties）从 payload 重新算一遍（2026-12-07）。

## 为什么需要

`payload` 是图片地址的**唯一真相**（译文写回只改 payload）。
而 `images` / `cover` / `detail_images` / `sku_properties` 是给列表页和卡片用的**副本**。

副本没跟着同步时：
  · 列表页显示原图，详情页显示译文（同件商品两个样）；
  · 认领时若某条链路读了副本，就把原图发给妙手。

实测（2026-12-07）：pid=853 的 payload 已经全是译文哈希名，
但 `detail_images` 列里还留着 6 个 `store-xxxx` 原图 —— 就是这个漂移。
"""

from __future__ import annotations

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    from sqlalchemy.orm.attributes import flag_modified

    from db.session import SessionLocal
    from models.product import Product
    from services import product_service, warehouse_service

    db = SessionLocal()
    try:
        query = db.query(Product).filter(Product.status.in_(["ready", "published"]))
        prods = query.order_by(Product.id).all()
        if args.limit:
            prods = prods[:args.limit]

        changed = 0
        detail_changed = 0
        sku_changed = 0
        samples = []

        for p in prods:
            pl = p.payload
            if not isinstance(pl, dict):
                continue
            try:
                main = product_service.main_images(pl)
                details = product_service.detail_images(pl)
                skus = product_service.sku_properties(pl)
            except Exception:  # noqa: BLE001
                continue

            diffs = []
            if isinstance(main, list) and main and list(p.images or []) != list(main):
                diffs.append(("images", len(main)))
                if args.apply:
                    p.images = list(main)
                    p.cover = main[0]
            if isinstance(details, list) and details and list(p.detail_images or []) != list(details):
                diffs.append(("detail_images", len(details)))
                detail_changed += 1
                if args.apply:
                    p.detail_images = list(details)
            if isinstance(skus, list) and skus and list(p.sku_properties or []) != list(skus):
                diffs.append(("sku_properties", len(skus)))
                sku_changed += 1
                if args.apply:
                    p.sku_properties = list(skus)

            if diffs:
                changed += 1
                if len(samples) < 15:
                    samples.append((p.id, diffs))

        print(f"扫描 {len(prods)} 件")
        print(f"  包装列与 payload 不一致: {changed} 件")
        print(f"    其中 detail_images 需更新: {detail_changed}")
        print(f"    其中 sku_properties 需更新: {sku_changed}")
        print("")
        for pid, diffs in samples:
            print(f"  pid={pid} " + ", ".join(f"{k}({n})" for k, n in diffs))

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