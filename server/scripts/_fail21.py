import os, psycopg, json
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 任秀俊(acc=21) 的批次 ===")
    rows = c.execute("""
        select id, status, current_index, json_array_length(detail_ids) n,
               to_char(to_timestamp(created_at),'HH24:MI:SS') t,
               json_array_length(errors::json) nerr
        from batches where account_id = 21
        order by created_at desc limit 5""").fetchall()
    for r in rows:
        print(f"  {r[0]} {r[1]} {r[2]}/{r[3]} 建于{r[4]} 错误数={r[5]}")

    print("\n=== 失败批次的错误详情 ===")
    r0 = rows[0][0] if rows else None
    for r in rows:
        if r[1] == "failed":
            errs = c.execute("select errors from batches where id=%s", (r[0],)).fetchone()
            data = errs[0]
            print(f"\n  batch={r[0]}")
            if isinstance(data, list):
                print(f"    错误日志 {len(data)} 条，前 5 条：")
                for e in data[:5]:
                    print(f"      {json.dumps(e, ensure_ascii=False)[:220]}")
            else:
                print(f"    {json.dumps(data, ensure_ascii=False)[:400]}")

    print("\n\n=== 主图：看看这个批次的 detail_ids 是否已在采集箱 ===")
    r = c.execute("""select detail_ids from batches where account_id=21
                     and status='failed' order by created_at desc limit 1""").fetchone()
    if r and isinstance(r[0], list):
        print(f"  失败批次含 {len(r[0])} 个 detailId: {r[0][:5]}...")
finally:
    c.close()
