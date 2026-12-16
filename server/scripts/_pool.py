import os, psycopg
from collections import Counter
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 连接总数 vs 上限 ===")
    r = c.execute("select count(*) from pg_stat_activity where datname=current_database()").fetchone()
    print(f"  当前连接: {r[0]}  (max_connections={c.execute('show max_connections').fetchone()[0]})")

    print("\n=== 按状态分组 ===")
    rows = c.execute("""
        select state, count(*) n,
               round(max(extract(epoch from now()) - coalesce(xact_start, now()))) max_xact
        from pg_stat_activity where datname=current_database()
        group by 1 order by 2 desc""").fetchall()
    for r in rows:
        print(f"  {r[0]}: {r[1]} 条  最长事务 {r[2]:.0f}s")

    print("\n=== idle in transaction 明细（占着连接不放）===")
    rows = c.execute("""
        select pid, round(extract(epoch from now()) - xact_start) s,
               left(regexp_replace(query,'\\s+',' ','g'), 70)
        from pg_stat_activity
        where datname=current_database() and state='idle in transaction'
        order by s desc limit 12""").fetchall()
    if not rows:
        print("  无")
    for r in rows:
        print(f"  pid={r[0]} 事务{r[1]:.0f}s :: {r[2]}")

    print("\n=== 按 query 前缀统计（谁在占）===")
    rows = c.execute("""
        select left(regexp_replace(query,'\\s+',' ','g'), 45) q, count(*) n
        from pg_stat_activity
        where datname=current_database() and state<>'idle'
        group by 1 order by 2 desc limit 10""").fetchall()
    for r in rows:
        print(f"  {r[1]:>3} 条 | {r[0]}")
finally:
    c.close()