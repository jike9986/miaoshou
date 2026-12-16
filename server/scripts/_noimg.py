import os, psycopg, json
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 找截图那件（马来语 selipar kapas + 拿货7.40）===")
    rows = c.execute("""
        select id, detail_id, title, purchase_price, weight,
               coalesce(cover,'') cov, coalesce(array_length(images,1),0) n_img,
               automation_result, claimed
        from products
        where (title ilike '%selipar kapas%' or title ilike '%selipar%')
           or purchase_price = 7.40
        order by id desc limit 8""").fetchall()
    for r in rows:
        print(f"  pid={r[0]} detail={r[1]} 拿货={r[3]} 重={r[4]}")
        print(f"     title={str(r[2])[:60]}")
        print(f"     cover={r[5][:70]}")
        print(f"     图片数={r[6]} 自动化结果={r[7]} 已认领={r[8]}")

    print("\n\n=== 自动化结果里主图为空的商品 ===")
    rows = c.execute("""
        select id, detail_id, left(coalesce(title,''),40),
               coalesce(cover,'') cov,
               coalesce(array_length(images,1),0) n_img
        from products
        where automation_result is true and status is distinct from 'archived'
          and (cover is null or cover = '' or coalesce(array_length(images,1),0) = 0)
        order by id desc limit 15""").fetchall()
    print(f"  共 {len(rows)} 件（前15）")
    for r in rows:
        print(f"  pid={r[0]:<6} detail={r[1]:<13} 图数={r[4]:<3} cover={r[3][:50]:<50} {r[2]}")

    print("\n=== 统计：自动化结果总数 vs 主图为空 ===")
    r1 = c.execute("""select count(*) from products
                      where automation_result is true and status is distinct from 'archived'""").fetchone()
    r2 = c.execute("""select count(*) from products
                      where automation_result is true and status is distinct from 'archived'
                        and (cover is null or cover = '' or coalesce(array_length(images,1),0)=0)""").fetchone()
    print(f"  自动化结果总数: {r1[0]}")
    print(f"  其中主图为空: {r2[0]}")
finally:
    c.close()
