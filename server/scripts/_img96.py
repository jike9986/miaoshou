import os, psycopg, json
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 18:07 那个已完成批次（96件全成功）===")
    rows = c.execute("""
        select id, account_id, operator_id, shop_id, status,
               json_array_length(detail_ids) n,
               to_char(to_timestamp(created_at),'HH24:MI:SS') t,
               to_char(to_timestamp(finished_at),'HH24:MI:SS') fin
        from batches
        where account_id=21 and status='done'
        order by created_at desc limit 3""").fetchall()
    for r in rows:
        print(f"  {r[0]} {r[4]} {r[5]}件 建于{r[6]} 结束{r[7]} shop={r[3]}")

    bid = rows[0][0]
    print(f"\n=== 批次 {bid} 的 detail_ids ===")
    r = c.execute("select detail_ids from batches where id=%s", (bid,)).fetchone()
    ids = r[0] if isinstance(r[0], list) else []
    print(f"  {len(ids)} 个: {ids[:8]}")

    print("\n=== 这些商品在 products 表里的图片情况 ===")
    rows = c.execute("""
        select id, detail_id, coalesce(cover,'') cov,
               coalesce(json_array_length(images::json),0) n_img,
               status, automation_result
        from products
        where account_id=21 and status is distinct from 'archived'
        order by id desc limit 10""").fetchall()
    print(f"{'pid':<6}{'detailId':<13}{'图数':<5}{'自动化':<8}{'状态':<9}cover")
    for r in rows:
        print(f"{r[0]:<6}{r[1]:<13}{r[3]:<5}{str(r[5]):<8}{r[4]:<9}{r[2][:45]}")

    print("\n=== 汇总：acc=21 的商品有没有丢图 ===")
    r1 = c.execute("""select count(*) from products
                      where account_id=21 and status is distinct from 'archived'""").fetchone()
    r2 = c.execute("""select count(*) from products
                      where account_id=21 and status is distinct from 'archived'
                        and (images is null or json_array_length(images::json)=0)""").fetchone()
    print(f"  总商品 {r1[0]}，图片为空 {r2[0]}")
finally:
    c.close()
