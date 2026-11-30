"""实测 apply_image_results 对指定商品能不能把详情图换成译图。"""
import os
import sys
import warnings

import psycopg

warnings.filterwarnings("ignore")

DID = sys.argv[1]
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

from db.session import SessionLocal  # noqa: E402
from models import Product  # noqa: E402
from services import warehouse_service  # noqa: E402

db = SessionLocal()
try:
    product = (db.query(Product)
               .filter(Product.detail_id == DID, Product.deleted_at.is_(None))
               .one_or_none())
    if product is None:
        print("没找到", DID)
        sys.exit()

    payload = dict(product.payload or {})
    print("productId =", product.id)
    before_main = list(payload.get("imgUrls") or [])
    before_detail = warehouse_service.pre_save_check.extract_detail_image_urls(
        payload.get("notes"))
    print("改前 主图 %d 张, 详情图 %d 张" % (len(before_main), len(before_detail)))

    report = warehouse_service.apply_image_results(db, product, payload)
    print()
    print("apply_image_results 报告:")
    for k in ("replaced", "main", "detail", "sku", "error", "reason"):
        if k in report:
            print("  %-10s %s" % (k, report[k]))
    print("  missing     %d 张" % len(report.get("missing") or []))
    for m in (report.get("missing") or [])[:5]:
        print("      ", m[-60:])

    after_main = list(payload.get("imgUrls") or [])
    after_detail = warehouse_service.pre_save_check.extract_detail_image_urls(
        payload.get("notes"))
    print()
    print("改后 主图 %d 张, 详情图 %d 张" % (len(after_main), len(after_detail)))
    for i, u2 in enumerate(after_detail[:9], 1):
        print("  详情图 %d. %s" % (i, str(u2)[-65:]))
finally:
    db.close()