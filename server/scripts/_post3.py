import os, psycopg, json
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
RID = "arun_173ba63766635177d46aefae"
try:
    print("=== 部署后 3 条 needs_review 详情 ===")
    rows = c.execute("""
        select detail_id, process_reason, process_result,
               to_char(to_timestamp(updated_at),'HH24:MI:SS')
        from automation_run_items
        where run_id=%s and process_status='needs_review'
          and to_char(to_timestamp(updated_at),'HH24:MI:SS') >= '17:44:37'
        order by updated_at""", (RID,)).fetchall()
    for r in rows:
        print(f"\n  detail={r[0]} @{r[3]}")
        print(f"    原因: {r[1]}")
        if r[2]:
            txt = json.dumps(r[2], ensure_ascii=False)
            print(f"    结果: {txt[:400]}")

    print("\n\n=== 那 6 条 queued 还在排队吗（批次已 100/100 完成）===")
    rows = c.execute("""
        select detail_id, process_status
        from automation_run_items where run_id=%s and process_status='queued'""", (RID,)).fetchall()
    print(f"  queued 数量: {len(rows)}")
    for r in rows:
        print(f"    detail={r[0]} {r[1]}")

    print("\n=== 批次状态 ===")
    r = c.execute("select status from automation_runs where id=%s", (RID,)).fetchone()
    print(f"  {r[0]}")
finally:
    c.close()
