import os, psycopg, json
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
c = psycopg.connect(u, autocommit=True)
try:
    print("=== 这三个任务的真实耗时速率（看 submissions 时间戳）===")
    for bid in ["clm_7f598028e023", "clm_08ddbabbaba6", "clm_e54c4099c3c0"]:
        row = c.execute("""
            select account_id, current_index, json_array_length(detail_ids) n,
                   round(extract(epoch from now()) - created_at) age,
                   round(extract(epoch from now()) - updated_at) idle
            from batches where id=%s""", (bid,)).fetchone()
        if not row:
            continue
        acc, idx, n, age, idle = row
        rate = idx / age * 60 if age > 0 else 0
        print(f"\n  {bid}  account={acc}")
        print(f"     进度 {idx}/{n}  存活 {age:.0f}秒  最后更新 {idle:.0f}秒前")
        print(f"     速率 {rate:.2f} 件/分钟" + (f"  → 单件 {age/idx:.1f} 秒" if idx else ""))

    print("\n\n=== 这三个是不是同一个 operator ===")
    rows = c.execute("""
        select operator_id, count(*) n, string_agg(id, ', ')
        from batches where status in ('pending','running')
        group by operator_id""").fetchall()
    for r in rows:
        print(f"  operator {r[0]}: {r[1]} 个批次 → {r[2]}")

    print("\n=== 每个 account 的妙手限流配额（settings）===")
    rows = c.execute("""
        select "key", left(value, 200) from settings
        where "key" ilike '%rate%' or "key" ilike '%limit%' or "key" ilike '%concurr%'""").fetchall()
    for r in rows:
        print(f"  {r[0]} = {r[1]}")
finally:
    c.close()
