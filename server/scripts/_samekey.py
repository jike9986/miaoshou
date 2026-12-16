import os, psycopg
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== acc=21 那两个批次的真实情况 ===")
    rows = c.execute("""
        select id, status, current_index, json_array_length(detail_ids) n,
               to_char(to_timestamp(created_at),'HH24:MI:SS') created,
               to_char(to_timestamp(finished_at),'HH24:MI:SS') fin,
               operator_id, shop_id
        from batches where account_id=21
        order by created_at desc limit 6""").fetchall()
    for r in rows:
        print(f"\n  {r[0]}  {r[1]}")
        print(f"     进度 {r[2]}/{r[3]}   建于 {r[4]}  结束 {r[5]}")
        print(f"     operator={r[6]} shop={r[7]}")

    print("\n\n=== 关键：两个批次的 detail_ids 有没有重叠 ===")
    rows = c.execute("""
        select id, detail_ids from batches where account_id=21
          and id in ('clm_b9c52e209b7b','clm_e54c4099c3c0')""").fetchall()
    d = {}
    for r in rows:
        ids = [str(x) for x in (r[1] or [])]
        d[r[0]] = ids
        print(f"  {r[0]}: {len(ids)} 件, 前5={ids[:5]}")
    if len(d) == 2:
        a, b = list(d.values())
        ov = set(a) & set(b)
        print(f"\n  重叠 {len(ov)} 件: {sorted(ov)[:10]}")

    print("\n\n=== 失败批次的 50 件里，现在在采集箱有草稿的吗 ===")
    r = c.execute("""
        select results from batches where id='clm_b9c52e209b7b'""").fetchone()
    res = r[0] if isinstance(r[0], list) else []
    ok = [x for x in res if x.get("status") == "ok"]
    bad = [x for x in res if x.get("status") == "failed"]
    print(f"  成功 {len(ok)} 条, 失败 {len(bad)} 条")
    for x in res[:6]:
        print(f"    {x.get('detailId')} {x.get('status')} {str(x.get('message'))[:60]}")
finally:
    c.close()
