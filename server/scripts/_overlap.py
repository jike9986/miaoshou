import os, psycopg, json
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== acc=21 两个批次的重叠情况 ===")
    rows = c.execute("""
        select id, status, to_char(to_timestamp(created_at),'HH24:MI:SS') t,
               detail_ids
        from batches where account_id=21
          and id in ('clm_b9c52e209b7b','clm_e54c4099c3c0')
        order by created_at""").fetchall()
    ids_map = {}
    for r in rows:
        ids = set(str(x) for x in (r[3] or []))
        ids_map[r[0]] = ids
        print(f"  {r[0]} {r[1]} 建于{r[2]} {len(ids)} 件")

    if len(ids_map) == 2:
        a, b = list(ids_map.values())
        overlap = a & b
        print(f"\n  重叠商品数: {len(overlap)}")
        if overlap:
            print(f"  重叠的 detailId: {sorted(overlap)[:10]}")
            print("  → 两个批次抢同一批商品，后跑的必然因锁/重复而失败")

    print("\n\n=== 失败批次的 results / 逐件状态 ===")
    r = c.execute("""
        select results, errors from batches where id='clm_b9c52e209b7b'""").fetchone()
    res = r[0] if isinstance(r[0], (list, dict)) else None
    print(f"  results 类型={type(res).__name__}")
    if isinstance(res, list) and res:
        print(f"  共 {len(res)} 条")
        for x in res[:5]:
            print(f"    {json.dumps(x, ensure_ascii=False)[:250]}")
    elif isinstance(res, dict):
        print(f"  键: {list(res.keys())[:10]}")
        print(f"  {json.dumps(res, ensure_ascii=False)[:400]}")
    else:
        print(f"  results 为空（错误都记在 message 里）: {json.dumps(r[1], ensure_ascii=False)[:300]}")
finally:
    c.close()
