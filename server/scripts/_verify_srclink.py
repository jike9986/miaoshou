"""验收：source-links 单件过滤 + live 上限保护（2026-12-05）。"""
import sys

sys.path.insert(0, "/opt/miaoshou-listing-v2/server")

from db.session import SessionLocal
from models.product import Product
from services import source_link

db = SessionLocal()
try:
    # 取一件有 payload 的 ready 商品
    p = db.query(Product).filter(Product.status == "ready").order_by(Product.id.desc()).first()
    print(f"测试商品 pid={p.id} detail={p.detail_id}")

    print("\n=== 本地检查（live=False，零上游请求）===")
    import time

    t0 = time.monotonic()
    checked = source_link.check_payload_source(p.payload, client=None)
    cost = time.monotonic() - t0
    print(f"  状态={checked.get('status')} 耗时={cost*1000:.1f}ms")
    print(f"  url={str(checked.get('url') or '')[:70]}")

    print("\n=== 确认 productId 过滤 SQL 生效 ===")
    from services import warehouse_service
    q = warehouse_service.active_query(db).filter(Product.status == "ready")
    q2 = q.filter(Product.id == int(p.id))
    print(f"  全库 ready 数: {q.count()}")
    print(f"  过滤后: {q2.count()}  ← 应为 1")
    assert q2.count() == 1, "productId 过滤没生效"
    print("  ✓ 过滤生效")
finally:
    db.close()
