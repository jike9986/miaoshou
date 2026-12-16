import os, psycopg
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
RID = "arun_173ba63766635177d46aefae"
DEPLOY = "17:44:37"   # 0.1.86 部署后服务启动时间（已从 pg_stat_activity 确认）
try:
    print(f"=== 失败/待复核 按「部署前/后」拆分（部署 {DEPLOY}）===")
    rows = c.execute("""
        select
          case when to_char(to_timestamp(updated_at),'HH24:MI:SS') < %s
               then '部署前' else '部署后' end seg,
          left(coalesce(process_reason,''), 32) reason,
          count(*) n
        from automation_run_items
        where run_id=%s and process_status in ('failed','needs_review')
        group by 1,2 order by 1 desc, 3 desc""", (DEPLOY, RID)).fetchall()
    for r in rows:
        print(f"  {r[0]} | {r[2]:>3} 条 | {r[1]}")

    print(f"\n=== 部署前后 成功/失败 数量 ===")
    rows = c.execute("""
        select
          case when to_char(to_timestamp(updated_at),'HH24:MI:SS') < %s
               then '部署前' else '部署后' end seg,
          process_status, count(*)
        from automation_run_items where run_id=%s
        group by 1,2 order by 1 desc, 2""", (DEPLOY, RID)).fetchall()
    for r in rows:
        print(f"  {r[0]} | {r[1]:<13} | {r[2]} 条")

    print("\n=== 部署后仍在跑的件是否顺利 ===")
    rows = c.execute("""
        select detail_id, process_status,
               to_char(to_timestamp(updated_at),'HH24:MI:SS')
        from automation_run_items
        where run_id=%s and to_char(to_timestamp(updated_at),'HH24:MI:SS') >= %s
        order by updated_at""", (RID, DEPLOY)).fetchall()
    print(f"  部署后完成 {len(rows)} 件：")
    for r in rows:
        print(f"    {r[2]}  detail={r[0]:<12} {r[1]}")
finally:
    c.close()
