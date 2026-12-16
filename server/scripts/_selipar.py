import os, psycopg, json
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 截图那两件（马来语 selipar + 主图区显示缺图）===")
    rows = c.execute("""
        select id, detail_id, left(coalesce(title,''),50) t,
               cover, images,
               automation_result, claimed, status
        from products
        where title ilike '%selipar%'
        order by id desc limit 6""").fetchall()
    for r in rows:
        imgs = r[4] if isinstance(r[4], list) else []
        print(f"\n pid={r[0]} detail={r[1]} 自动化={r[5]} 认领={r[6]} 状态={r[7]}")
        print(f"   title={r[2]}")
        print(f"   cover={r[3]}")
        print(f"   images 数={len(imgs)}")
        for i, u2 in enumerate(imgs[:4]):
            print(f"      [{i}] {str(u2)[:95]}")

    print("\n\n=== 「未认领」且图片少的商品 ===")
    rows = c.execute("""
        select id, detail_id, left(coalesce(title,''),40),
               coalesce(json_array_length(images),0) n, claimed
        from products
        where claimed is not true and status is distinct from 'archived'
        order by n asc limit 10""").fetchall()
    for r in rows:
        print(f"  pid={r[0]:<6} 图数={r[3]:<3} 认领={r[4]} {r[2]}")
finally:
    c.close()
