import sys, json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from models.product import Product
from services import account_service, collect_box_service

db = SessionLocal()
try:
    acc = db.get(Account, 21)
    client = account_service.account_client(acc)

    print("=== 采箱里到底有哪些商品（按 collectBoxDetailId 看）===")
    resp = client.collect_box_list(status="all", page_no=1, page_size=100)
    data = resp.get("data") or {}
    raw = data.get("detailList") or []
    print(f"  返回 {len(raw)} 行")
    if raw:
        print(f"  顶层字段: {list(raw[0].keys())}")
        print("\n  前 8 行的关键字段:")
        for row in raw[:8]:
            print(f"    boxId={row.get('collectBoxDetailId')} "
                  f"commonId={row.get('commonCollectBoxDetailId')} "
                  f"img={(str(row.get('thumbnail')) or '')[:55]}")
            print(f"        标题={str(row.get('title'))[:45]}")

    print("\n\n=== 关键：本系统 products 表里的商品 id 是 warehouseId，与妙手 detailId 不同 ===")
    prods = db.query(Product).filter(Product.account_id == 21).limit(5).all()
    print(f"  acc=21 的 products: {len(prods)} 个")
    for p in prods:
        print(f"    pid={p.id} detail={p.detail_id}")

    print("\n=== 96 件的 warehouseId 是哪来的（是不是 products.id）===")
    import psycopg, os
    u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    c = psycopg.connect(u, autocommit=True)
    ids = ['955','954','953','951','950','949','948','947']
    r = c.execute("select id, warehouse_key, detail_id, account_id from products where id = any(%s::int[])",
                  (ids,)).fetchall()
    print(f"  products 里 id 命中的: {len(r)}")
    for x in r:
        print(f"    id={x[0]} warehouse_key={x[1]} detail={x[2]} acc={x[3]}")
    if not r:
        print("  → 96 件的 warehouseId 不是 products.id！可能是妙手侧的 ID")
    c.close()
finally:
    db.close()