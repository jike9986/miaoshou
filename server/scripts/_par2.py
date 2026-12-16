import os, psycopg, json
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 运行中的认领批次 ===")
    rows = c.execute("""
        select id, account_id, operator_id, shop_id, status, current_index,
               json_array_length(detail_ids) n,
               to_char(to_timestamp(created_at),'MM-DD HH24:MI:SS') t,
               round(extract(epoch from now()) - updated_at) idle
        from batches
        where status in ('pending','running')
        order by created_at desc""").fetchall()
    for r in rows:
        print(f"  {r[0]}  acc={r[1]} op={r[2]} shop={r[3]} {r[4]}")
        print(f"     总数={r[6]} 当前进度={r[5]}  建于{r[7]}  最后更新{r[8]:.0f}秒前")

    print("\n=== 涉及几个 account（app_key）===")
    accs = sorted({r[1] for r in rows})
    print(f"  账号: {accs}  共 {len(accs)} 个")
    if len(rows) == 2 and len(accs) == 1:
        print("  → 同一个 account：两个任务共用同一个 app_key，并行会互相限流")
    elif len(accs) == len(rows):
        print("  → 不同 account：各自独立，互不影响")

    print("\n=== 每件耗时（从 results 看）===")
    for r in rows:
        res = c.execute("select results from batches where id=%s", (r[0],)).fetchone()
        data = res[0] if isinstance(res[0], (dict, list)) else {}
        print(f"  {r[0]}: results 类型={type(data).__name__} 长度={len(data) if hasattr(data,'__len__') else 0}")
finally:
    c.close()
