import os, psycopg, json
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 截图那两个：shop 名含 renxiujun，200件 和 50件 ===")
    rows = c.execute("""
        select b.id, b.account_id, b.operator_id, b.shop_id, b.status,
               json_array_length(b.detail_ids) n, b.current_index,
               a.name acc_name, s.name shop_name
        from batches b
        left join accounts a on a.id = b.account_id
        left join shops s on s.account_id = b.account_id and s.shop_id = b.shop_id
        where b.status in ('pending','running')
        order by b.created_at desc""").fetchall()
    for r in rows:
        print(f"\n  {r[0]}")
        print(f"    account_id={r[1]} ({r[7]})  operator={r[2]}")
        print(f"    shop={r[3]} ({r[8]})")
        print(f"    件数={r[5]} 进度={r[6]}")

    print("\n\n=== 关键：同一个 account 是否被多个批次同时占用 ===")
    rows2 = c.execute("""
        select account_id, count(*) n, string_agg(id, ', ')
        from batches where status in ('pending','running')
        group by account_id having count(*) > 1""").fetchall()
    if rows2:
        for r in rows2:
            print(f"  account {r[0]} 有 {r[1]} 个并行批次: {r[2]}")
    else:
        print("  每个 account 只有 1 个批次在跑")

    print("\n=== 全服务器并行批次总数 ===")
    r = c.execute("select count(*) from batches where status in ('pending','running')").fetchone()
    print(f"  {r[0]} 个")
finally:
    c.close()
