import os, psycopg
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    cols = [r[0] for r in c.execute(
        "select column_name from information_schema.columns where table_name='products'").fetchall()]
    print("products 列（含 price/img 的）:")
    print("  " + ", ".join([x for x in cols if any(k in x for k in
          ("price", "img", "cover", "image", "title", "weight"))]))

    print("\n=== 自动化结果里主图为空的商品 ===")
    rows = c.execute("""
        select id, detail_id, left(coalesce(title,''),36),
               coalesce(cover,'') cov,
               coalesce(json_array_length(images),0) n_img
        from products
        where automation_result is true and status is distinct from 'archived'
          and (cover is null or cover = '' or coalesce(json_array_length(images),0) = 0)
        order by id desc limit 15""").fetchall()
    print(f"  本页 {len(rows)} 件")
    for r in rows:
        print(f"  pid={r[0]:<6} detail={r[1]:<13} 图数={r[4]:<3} cover={r[3][:45]:<45} {r[2]}")

    print("\n=== 统计 ===")
    r1 = c.execute("""select count(*) from products
                      where automation_result is true and status is distinct from 'archived'""").fetchone()
    r2 = c.execute("""select count(*) from products
                      where automation_result is true and status is distinct from 'archived'
                        and (cover is null or cover = '' or coalesce(json_array_length(images),0)=0)""").fetchone()
    print(f"  自动化结果总数: {r1[0]}")
    print(f"  其中主图为空: {r2[0]}")
finally:
    c.close()
