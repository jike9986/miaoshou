import os, psycopg, json, time
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 50 条失败的时间戳分布 ===")
    r = c.execute("select results from batches where id='clm_b9c52e209b7b'").fetchone()
    res = r[0]
    ts = [x.get("at") for x in res if isinstance(x, dict) and x.get("at")]
    if ts:
        print(f"  {len(ts)} 条，最早 {min(ts):.2f} 最晚 {max(ts):.2f}")
        print(f"  跨度 {max(ts)-min(ts):.2f} 秒")
        from datetime import datetime
        print(f"  时间点: {datetime.fromtimestamp(min(ts)).strftime('%m-%d %H:%M:%S')}")
        print("  → 跨度<1秒 = 一次性批量标记，不是逐件失败")

    print("\n=== 同一时刻其他账号的批次是否也失败 ===")
    rows = c.execute("""
        select account_id, status, json_array_length(detail_ids) n,
               to_char(to_timestamp(created_at),'HH24:MI:SS') t
        from batches
        where created_at between 1796628400 and 1796628800
        order by created_at""").fetchall()
    for x in rows:
        print(f"  acc={x[0]} {x[1]:<8} {x[2]}件 建于{x[3]}")

    print("\n=== 关键时间段（15:17 前后）的妙手错误日志 ===")
finally:
    c.close()
