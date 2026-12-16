"""把商品 payload 里仍指向临时区的图真正搬进成品区（2026-12-07）。

`repair_temp_zone_urls.py` 只修「文件已搬走、地址没换」的情况。
那些文件还在临时区的引用它不动（图现在能用），但临时区有 14 天清理 ——
成品仓商品指着临时区，到点必然变裂图。

所以对剩余引用调用真正的搬运 `image_upload.promote_payload_images()`：
它把文件搬进 products/、生成派生图，并用 2026-12-07 新增的整份 payload
递归替换把地址改过来。
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

AUTO_BASE = os.environ.get("AOHUANG_IMAGE_LOCAL_BASE", "").strip().rstrip("/")


def _wrap(value, key: str):
    """把任意 JSON 值包一层，让 promote_payload_images 能递归处理它。"""
    return {key: value}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    from db.session import SessionLocal
    from models.product import Product
    from services import image_upload

    if not AUTO_BASE:
        print("缺少 AOHUANG_IMAGE_LOCAL_BASE", file=sys.stderr)
        return 2

    db = SessionLocal()
    try:
        products = db.query(Product).order_by(Product.id).all()
        pending = []
        for p in products:
            fields = []
            for field in ("payload", "images", "detail_images", "sku_properties"):
                value = getattr(p, field, None)
                if value is not None and AUTO_BASE in str(value):
                    fields.append(field)
            if fields:
                pending.append((p, fields))

        print(f"仍有临时区引用的商品: {len(pending)} 件")
        if not pending:
            print("无需处理。")
            return 0

        moved_total = 0
        failed_total = 0
        for product, fields in pending:
            moved = 0
            failed = 0
            for field in fields:
                value = getattr(product, field)
                if field == "payload":
                    report = image_upload.promote_payload_images(value)
                    moved += int(report.get("moved") or 0)
                    failed += int(report.get("failed") or 0)
                    product.payload = value
                else:
                    # JSON 数组/对象：包一层跑同一套搬运，再取回
                    holder = _wrap(value, "_v")
                    report = image_upload.promote_payload_images(holder)
                    moved += int(report.get("moved") or 0)
                    failed += int(report.get("failed") or 0)
                    setattr(product, field, holder["_v"])
            moved_total += moved
            failed_total += failed
            print(f"  pid={product.id} acc={product.account_id} "
                  f"字段={fields} 搬移 {moved} 处，失败 {failed}")

        print("")
        print(f"合计搬移 {moved_total} 处，失败 {failed_total} 处")
        if not args.apply:
            print("dry-run，未写库。加 --apply 真执行。")
            return 0
        db.commit()
        print("已写库。")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
