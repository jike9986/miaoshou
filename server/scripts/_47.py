import os, psycopg
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 最近的批次 ===")
    rows = c.execute("""
        select id, status, account_id, owner_operator_id,
               to_char(to_timestamp(created_at),'MM-DD HH24:MI') t
        from automation_runs order by created_at desc limit 5""").fetchall()
    for r in rows:
        print(f"  {r[0]} {r[1]:<10} acc={r[2]} op={r[3]} {r[4]}")

    print("\n=== 各批次 item 状态统计 ===")
    for run in rows[:3]:
        rid = run[0]
        st = c.execute("""
            select process_status, count(*) from automation_run_items
            where run_id=%s group by 1 order by 2 desc""", (rid,)).fetchall()
        total = sum(x[1] for x in st)
        print(f"\n  {rid}  总{total}")
        for x in st:
            print(f"     {x[0]}: {x[1]}")

    print("\n\n=== 自动化结果表（原页面读的是什么）===")
    tabs = c.execute("""
        select table_name from information_schema.tables
        where table_schema='public' and (table_name like '%automation%' or table_name like '%result%')
        order by 1""").fetchall()
    for t in tabs:
        print(f"  {t[0]}")
finally:
    c.close()
