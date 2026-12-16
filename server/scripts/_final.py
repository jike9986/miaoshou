import os, psycopg, time
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
RID = "arun_173ba63766635177d46aefae"
try:
    print("=== 全量状态 ===")
    for r in c.execute("""select process_status, count(*) from automation_run_items
                          where run_id=%s group by 1 order by 2 desc""", (RID,)).fetchall():
        print(f"  {r[0]}: {r[1]}")

    print("\n=== 失败原因分类 ===")
    rows = c.execute("""select process_status, left(coalesce(process_reason,''),45), count(*)
                        from automation_run_items where run_id=%s
                          and process_status in ('failed','needs_review')
                        group by 1,2 order by 3 desc""", (RID,)).fetchall()
    for r in rows:
        print(f"  {r[2]:>3} 条 | {r[0]:<13} | {r[1]}")

    print("\n=== 关键：失败发生的时间分布（对上部署时间 17:44）===")
    rows = c.execute("""select
                          case when updated_at < 1796471040 then '部署前(<=17:44)'
                               else '部署后(>17:44)' end seg,
                          count(*) n
                        from automation_run_items
                        where run_id=%s and process_status in ('failed','needs_review')
                        group by 1""", (RID,)).fetchall()
    for r in rows:
        print(f"  {r[0]}: {r[1]} 条")

    print("\n=== 成功件耗时（部署前后对比）===")
    rows = c.execute("""select
                          case when updated_at < 1796471040 then '部署前' else '部署后' end seg,
                          count(*) n,
                          round(avg(extract(epoch from to_timestamp(updated_at)) -
                                    to_timestamp(created_at))) avg_sec
                        from automation_run_items
                        where run_id=%s and process_status='succeeded'
                        group by 1 order by 1""", (RID,)).fetchall()
    for r in rows:
        print(f"  {r[0]}: {r[1]} 件, 平均 {r[2]} 秒/件")
finally:
    c.close()
