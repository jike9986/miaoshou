"""把派生展示字段对齐到 payload（2026-12-01）。

## 为什么需要

255 件商品（罗蔓账号）出现「详情页有图、列表页看不到」：

    payload.imgUrls = 9 张    ← 真身
    product.images  = []      ← 派生缓存列，空的
    product.cover   = ""

代码层面已改成「列表直接从 payload 现算」，不再信任缓存列；
但缓存列本身也该修好 —— 数据库查询、排序、导出都还在用它。

## 用法

    python -X utf8 server/scripts/sync_derived_fields.py --dry-run
    python -X utf8 server/scripts/sync_derived_fields.py --apply
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parent.parent
_here = str(Path(__file__).resolve().parent)
sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != Path(_here).resolve()]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from db.session import SessionLocal  # noqa: E402
from models.product import Product  # noqa: E402
from services import product_fields  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="真的写库（默认只报告）")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        rows = db.query(Product).order_by(Product.id).all()
        changed = 0
        samples: list[dict] = []
        for product in rows:
            want = product_fields.derived_values(product.payload)
            diff = {
                field: {"旧": getattr(product, field, None), "新": value}
                for field, value in want.items()
                if getattr(product, field, None) != value
            }
            if not diff:
                continue
            changed += 1
            if len(samples) < 6:
                samples.append({
                    "id": product.id,
                    "detailId": product.detail_id,
                    "改动": {k: {"旧": str(v["旧"])[:40], "新": str(v["新"])[:40]}
                             for k, v in diff.items()},
                })
            if args.apply:
                product_fields.sync_derived_fields(product)
        if args.apply:
            db.commit()
        for sample in samples:
            print(sample)
        print(f"\n需要对齐：{changed} 件"
              + ("" if args.apply else "（dry-run，未写库）"))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
