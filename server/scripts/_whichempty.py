import os, sys, json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

db = SessionLocal()
try:
    print("=== 截图那两件用的接口数据（仓库商品）===")
    rows = db.query(Product).filter(Product.title.ilike("%selipar%")).order_by(
        Product.id.desc()).limit(6).all()
    for p in rows:
        imgs = p.images if isinstance(p.images, list) else []
        print(f"\n pid={p.id} detail={p.detail_id} claimed={p.claimed}")
        print(f"   title={str(p.title)[:50]}")
        print(f"   images[0]={str(imgs[0]) if imgs else '(空)'}")
        print(f"   images 数={len(imgs)}  cover={str(p.cover)[:80]}")

    print("\n\n=== 全局统计：仓库商品 images 为空的 ===")
    n_empty = db.query(Product).filter(
        Product.status != "archived").filter(
        (Product.images.is_(None)) | (Product.images == "[]")).count()
    n_all = db.query(Product).filter(Product.status != "archived").count()
    print(f"  images 为空: {n_empty} / {n_all}")

    print("\n=== 用 JSON 长度精确统计 ===")
    from sqlalchemy import text
    r = db.execute(text("""
        select count(*) from products
        where status is distinct from 'archived'
          and (images is null or json_array_length(images) = 0)""")).fetchone()
    print(f"  精确为空: {r[0]}")
    r2 = db.execute(text("""
        select id, detail_id, left(coalesce(title,''),36), claimed
        from products
        where status is distinct from 'archived'
          and (images is null or json_array_length(images) = 0)
        order by id desc limit 12""")).fetchall()
    for x in r2:
        print(f"    pid={x[0]:<6} detail={x[1]:<13} claimed={x[3]} {x[2]}")
finally:
    db.close()
