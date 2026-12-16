import os, psycopg
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 运行中的认领任务 ===")
    rows = c.execute("""
        select id, account_id, operator_id, shop_id, status,
               total, done, failed,
               to_char(to_timestamp(created_at),'HH24:MI:SS') t,
               round(extract(epoch from now()) - created_at) age
        from batches
        where status in ('pending','running')
        order by created_at desc""").fetchall()
    for r in rows:
        print(f"  {r[0]} acc={r[1]} op={r[2]} shop={r[3]} {r[4]}")
        print(f"     {r[5]}件 done={r[6]} failed={r[7]} 建于{r[8]} ({r[9]:.0f}秒前)")

    print("\n=== 这两个任务是不是同一个 key（account）===")
    accs = {r[1] for r in rows}
    print(f"  涉及账号: {sorted(accs)}  总数 {len(accs)} 个")
    if len(rows) == 2 and len(accs) == 1:
        print("  → 同一个 account（同一个 app_key），并行会互相抢限流")
    elif len(accs) == len(rows):
        print("  → 不同 account，各自独立限流")

    print("\n=== 进度明细（最近更新）===")
    for r in rows[:2]:
        d = c.execute("""select round(extract(epoch from now()) - updated_at) s
                         from batches where id=%s""", (r[0],)).fetchone()
        print(f"  {r[0]}: 最后更新 {d[0]:.0f} 秒前")
finally:
    c.close()