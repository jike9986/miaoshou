import os, psycopg
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 当前 running 的商品已跑多久 ===")
    rows = c.execute("""
        select detail_id, round(extract(epoch from now()) - updated_at) age
        from automation_run_items where process_status='running'
        order by updated_at limit 8""").fetchall()
    for r in rows:
        print(f"  detail={r[0]} 已跑 {r[1]:.0f} 秒")

    print("\n=== 近1小时成功件的耗时（=锁持有时长）===")
    rows = c.execute("""
        select detail_id, round(extract(epoch from now()) - created_at) dur
        from automation_run_items
        where process_status='succeeded'
          and created_at > extract(epoch from now()) - 3600
        order by dur desc limit 10""").fetchall()
    for r in rows:
        print(f"  detail={r[0]} 耗时 {r[1]:.0f} 秒")

    print("\n=== 正在处理中的商品，锁键是否重复 ===")
    rows = c.execute("""
        select detail_id, source_shop_id, count(*)
        from automation_run_items
        where process_status in ('running')
        group by 1,2""").fetchall()
    for r in rows:
        print(f"  detail={r[0]} shop={r[1]} x{r[2]}")
finally:
    c.close()