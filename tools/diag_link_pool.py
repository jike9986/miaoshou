import os, datetime
import psycopg

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

with psycopg.connect(u) as c:
    print("=== 货源链接池 ===")
    try:
        rows = c.execute("""select coalesce(state,'(null)'), count(*),
                              max(last_used_at), sum(failures::int)
                            from source_links group by 1 order by 2 desc""").fetchall()
        for r in rows:
            print(f"  state={r[0]:12} 数量={r[1]:<5} 最后使用={r[2]} 失败数合计={r[3]}")
        total = c.execute("select count(*) from source_links").fetchone()[0]
        print(f"  合计 {total} 条")
        print("\n  可用（state 允许）:")
        for r in c.execute("""select url, state, failures, last_used_at
                              from source_links order by failures asc, last_used_at asc nulls first
                              limit 6""").fetchall():
            print(f"    {str(r[0])[:52]:52} state={r[1]} fail={r[2]}")
    except Exception as exc:
        print("  source_links 查询失败:", exc)

    print("\n=== 两个卡住批次的 items / 载体线索 ===")
    for bid in ("clm_5cc27deca106", "clm_34f37c07387d", "clm_e1bbf49a9142"):
        r = c.execute("""select id, status, account_id, shop_id, current_index,
                                settings->'progress'
                         from batches where id=%s""", (bid,)).fetchone()
        if not r:
            continue
        p = r[5] or {}
        print(f"  {r[0]} acc={r[2]} shop={r[3]} idx={r[4]} stage={p.get('stage')} "
              f"created={p.get('created')} processed={p.get('processed')} "
              f"commonId={p.get('commonId')} reason={str(p.get('reason'))[:40]}")

    print("\n=== 公共箱（每账号）===")
    try:
        for r in c.execute("""select account_id, count(*), 
                                     count(*) filter (where status in ('success','collectsuccess'))
                              from common_box_items group by 1 order by 1""").fetchall():
            print(f"  acc={r[0]} 总数={r[1]} 可用={r[2]}")
    except Exception as exc:
        print("  common_box_items 不存在或字段不同:", exc)