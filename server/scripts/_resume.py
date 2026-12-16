import os, psycopg, time
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 运行中的批次 ===")
    rows = c.execute("""
        select id, status, account_id, owner_operator_id,
               round(extract(epoch from now()) - created_at) age
        from automation_runs where status in ('running','pending')
        order by created_at desc""").fetchall()
    for r in rows:
        print(f"  {r[0]} {r[1]} acc={r[2]} op={r[3]} 建{r[4]:.0f}秒前")
    if not rows:
        print("  无运行中批次")

    print("\n=== 各状态数量 ===")
    for r in c.execute("""
        select process_status, count(*) from automation_run_items
        where run_id in (select id from automation_runs where status='running')
        group by 1 order by 2 desc""").fetchall():
        print(f"  {r[0]}: {r[1]}")

    print("\n=== 连接数 ===")
    r = c.execute("select count(*) from pg_stat_activity where datname=current_database()").fetchone()
    print(f"  当前 {r[0]} 条")
finally:
    c.close()
