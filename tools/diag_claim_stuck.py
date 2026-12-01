import os, json, threading, datetime
import psycopg

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

def ts(v):
    try:
        return datetime.datetime.fromtimestamp(float(v)).strftime("%H:%M:%S")
    except Exception:
        return "?"

with psycopg.connect(u) as c:
    print("=== 三个批次明细 ===")
    for r in c.execute("""
        select b.id, b.status, b.account_id, b.shop_id, b.current_index,
               jsonb_array_length(b.detail_ids::jsonb) as tot,
               b.settings->'progress', b.created_at, b.updated_at
        from batches b
        where b.settings->>'kind'='warehouse_claim'
          and b.status in ('running','queued') order by b.created_at
    """).fetchall():
        p = r[6] or {}
        print(f"\n  {r[0]} acc={r[2]} shop={r[3]} idx={r[4]}/{r[5]} status={r[1]}")
        print(f"    created_at={ts(r[7])} updated_at={ts(r[8])}  (现在 {datetime.datetime.now().strftime('%H:%M:%S')})")
        print(f"    progress={json.dumps(p, ensure_ascii=False)[:200]}")

        items = c.execute("""
            select status, count(*) from batch_items where batch_id=%s group by status
        """, (r[0],)).fetchall()
        print(f"    items: {dict(items)}")

print("\n=== 服务端线程数 ===")
for line in open("/proc/1/status"):
    pass
import subprocess
out = subprocess.run(["ps", "-eo", "pid,nlwp,comm"], capture_output=True, text=True).stdout
for ln in out.splitlines():
    if "uvicorn" in ln or "python" in ln:
        print("  ", ln.strip())
