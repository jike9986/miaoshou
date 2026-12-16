import os, psycopg
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 批次 clm_e1f30997a4c5 的 items 记录 ===")
    rows = c.execute("""
        select detail_id, status, left(coalesce(message,''),50)
        from batch_items where batch_id='clm_e1f30997a4c5'
        limit 8""").fetchall()
    for r in rows:
        print(f"  {r[0]:<8} {r[1]:<8} {r[2]}")

    print("\n=== 这些 detailId 在 products 表里吗（跨账号查）===")
    rows = c.execute("""
        select id, account_id, detail_id, status, claimed,
               coalesce(json_array_length(images::json),0) n
        from products
        where detail_id in ('955','954','953','951','950','949','948','947')
        order by id""").fetchall()
    if rows:
        for r in rows:
            print(f"  pid={r[0]} acc={r[1]} detail={r[2]} {r[3]} claimed={r[4]} 图数={r[5]}")
    else:
        print("  一个都没有")

    print("\n=== products 表按 account 分布 ===")
    rows = c.execute("""
        select account_id, count(*) n,
               sum(case when images is null or json_array_length(images::json)=0 then 1 else 0 end) 空图
        from products where status is distinct from 'archived'
        group by account_id order by account_id""").fetchall()
    for r in rows:
        print(f"  account {r[0]}: {r[1]} 件，图空 {r[2]}")

    print("\n=== 这个批次成功 96 件，商品在哪？查 products 全表总数 ===")
    r = c.execute("select count(*) from products").fetchone()
    print(f"  products 总数（含归档）: {r[0]}")
finally:
    c.close()
