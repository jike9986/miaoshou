import os, psycopg
from datetime import datetime
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
RID = "arun_173ba63766635177d46aefae"
try:
    # 服务本轮启动时间（部署 0.1.86 后）
    r = c.execute("select min(backend_start) from pg_stat_activity where datname=current_database()").fetchone()
    print("最早连接建立时间:", r[0])

    print("\n=== 失败/待复核 按时间排序（最后 15 条）===")
    rows = c.execute("""
        select detail_id, process_status,
               to_char(to_timestamp(updated_at),'HH24:MI:SS') t,
               left(coalesce(process_reason,''),30)
        from automation_run_items
        where run_id=%s and process_status in ('failed','needs_review')
        order by updated_at desc limit 15""", (RID,)).fetchall()
    for x in rows:
        print(f"  {x[2]}  detail={x[0]:<12} {x[1]:<13} {x[3]}")

    print("\n=== 成功件的时间范围 ===")
    rows = c.execute("""
        select to_char(to_timestamp(min(updated_at)),'HH24:MI:SS'),
               to_char(to_timestamp(max(updated_at)),'HH24:MI:SS'), count(*)
        from automation_run_items
        where run_id=%s and process_status='succeeded'""", (RID,)).fetchone()
    print(f"  {rows[0]} ~ {rows[1]}  共 {rows[2]} 件")

    print("\n=== 最后一次失败的时间 vs 现在 ===")
    r = c.execute("""
        select to_char(to_timestamp(max(updated_at)),'HH24:MI:SS'),
               round(extract(epoch from now()) - max(updated_at)) ago
        from automation_run_items
        where run_id=%s and process_status in ('failed','needs_review')""", (RID,)).fetchone()
    print(f"  最后失败于 {r[0]}，距今 {r[1]:.0f} 秒")
    print(f"  现在时间  {datetime.now().strftime('%H:%M:%S')}")
finally:
    c.close()
