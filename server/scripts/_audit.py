import os, psycopg, json
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 18:07 批次完成后到现在的操作审计 ===")
    rows = c.execute("""
        select action, operator_id, to_char(to_timestamp(created_at),'HH24:MI:SS') t,
               left(detail::text,70)
        from audit_logs
        where to_timestamp(created_at) > to_timestamp(1796628000)
        order by created_at desc limit 25""").fetchall()
    for r in rows:
        print(f"  {r[2]} op={r[1]:<5} {r[0]:<34} {r[3]}")

    print("\n=== 有没有删除类操作 ===")
    rows = c.execute("""
        select action, count(*), max(to_char(to_timestamp(created_at),'HH24:MI:SS'))
        from audit_logs
        where action ilike '%delete%' or action ilike '%remove%' or action ilike '%archive%'
        group by 1 order by 2 desc limit 10""").fetchall()
    for r in rows:
        print(f"  {r[0]}: {r[1]} 次，最近 {r[2]}")
finally:
    c.close()