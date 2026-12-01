import json, os, datetime
import psycopg

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

def ts(v):
    if not v:
        return "?"
    try:
        return datetime.datetime.fromtimestamp(float(v)).strftime("%m-%d %H:%M:%S")
    except Exception:
        return str(v)[:19]

with psycopg.connect(u) as c:
    print("=== 妙手账号（Pacer 按 appKey 分组）===")
    for r in c.execute("select id,name,app_key from accounts order by id").fetchall():
        print(f"  accId={r[0]}  {str(r[1])[:16]:16}  appKey={str(r[2])[:10]}...")

    print("\n=== 在跑的认领批次 ===")
    rows = c.execute("""
        select b.id, b.status, b.account_id, b.shop_id, b.current_index,
               jsonb_array_length(b.detail_ids::jsonb) as tot,
               b.settings->'progress' as prog, b.created_at, b.updated_at
        from batches b
        where b.settings->>'kind' = 'warehouse_claim'
          and b.status in ('running','queued')
        order by b.created_at
    """).fetchall()
    if not rows:
        print("  （无）")
    for r in rows:
        p = r[6] or {}
        print(f"  {r[0]} {r[1]:8} acc={r[2]} shop={r[3]} idx={r[4]}/{r[5]} "
              f"stage={p.get('stage')} proc={p.get('processed')} created={p.get('created')} "
              f"start={ts(r[7])} upd={ts(r[8])}")

    print("\n=== 最近 10 个认领批次 ===")
    for r in c.execute("""
        select b.id, b.status, b.account_id, b.shop_id, b.current_index,
               jsonb_array_length(b.detail_ids::jsonb) as tot,
               b.settings->'progress' as prog, b.created_at, b.updated_at
        from batches b
        where b.settings->>'kind' = 'warehouse_claim'
        order by b.created_at desc limit 10
    """).fetchall():
        p = r[6] or {}
        print(f"  {r[0]} {r[1]:7} acc={r[2]} idx={r[4]}/{r[5]:<4} {ts(r[7])}→{ts(r[8])} stage={p.get('stage')}")

    # 该店所属账号
    print("\n=== 店铺 → 账号 映射（含 appKey）===")
    try:
        for r in c.execute("""
            select s.id, s.name, s.account_id, a.app_key
            from shops s left join accounts a on a.id = s.account_id
            order by s.account_id, s.id limit 20
        """).fetchall():
            print(f"  shop={r[0]} {str(r[1])[:14]:14} acc={r[2]} appKey={str(r[3])[:10]}...")
    except Exception as exc:
        print("  shops 表查询失败:", exc)
