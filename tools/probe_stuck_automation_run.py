"""查「自动化上品」卡住的现场（字段名按实际模型）。

确认的口径（models/automation_run.py）：
  automation_runs       : id / owner_operator_id / account_id / shop_id /
                          status / settings / created_at / updated_at / finished_at
  automation_run_items  : run_id / key / process_status / process_reason /
                          publish_status / publish_reason / publish_result
"""
from __future__ import annotations

import json
import os
from datetime import datetime

import psycopg

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")


def ts(v):
    try:
        return datetime.fromtimestamp(float(v)).strftime("%m-%d %H:%M:%S")
    except Exception:
        return str(v)[:19]


with psycopg.connect(u) as c:
    print("=== status=running 的自动化任务 ===")
    rows = c.execute("""
        select r.id, r.status, r.account_id, r.owner_operator_id, r.shop_id,
               r.settings, r.created_at, r.updated_at, r.finished_at,
               (select count(*) from automation_run_items i where i.run_id = r.id),
               (select count(*) from automation_run_items i
                  where i.run_id = r.id and i.process_status = 'running')
        from automation_runs r
        where r.status = 'running'
        order by r.created_at
    """).fetchall()
    if not rows:
        print("  （无）")
    for r in rows:
        idle = datetime.now().timestamp() - float(r[7] or 0)
        print(f"\n  run={r[0]} acc={r[2]} op={r[3]} shop={r[4]}")
        print(f"    created={ts(r[6])} updated={ts(r[7])} 空闲={idle/60:.0f} 分钟")
        print(f"    件数={r[9]}  其中 process_status=running {r[10]} 件")
        s = r[5] or {}
        if isinstance(s, str):
            try:
                s = json.loads(s)
            except Exception:
                s = {}
        if isinstance(s, dict):
            print(f"    settings keys={list(s.keys())[:10]}")
            for k in ("progress", "imagePlanned", "imageSubmitted", "imagingComplete"):
                if k in s:
                    print(f"      {k}={json.dumps(s[k], ensure_ascii=False)[:160]}")

        print("    process_status 分布:",
              dict(c.execute("""select process_status, count(*)
                                from automation_run_items where run_id=%s
                                group by 1 order by 2 desc""", (r[0],)).fetchall()))
        print("    resumeKind 分布:")
        for x in c.execute("""select publish_result->>'resumeKind',
                                     publish_status, count(*)
                              from automation_run_items where run_id=%s
                              group by 1,2 order by 3 desc limit 8""",
                           (r[0],)).fetchall():
            print(f"      resumeKind={str(x[0]):18} publish={x[1]:14} {x[2]} 件")
        print("    process_reason 样例:")
        for x in c.execute("""select process_reason, count(*) from automation_run_items
                              where run_id=%s and coalesce(process_reason,'') <> ''
                              group by 1 order by 2 desc limit 4""", (r[0],)).fetchall():
            print(f"      {x[1]:3}x {str(x[0])[:100]}")

    print("\n=== 最近 8 条（不分状态）===")
    for r in c.execute("""
        select id, status, created_at, updated_at, finished_at,
               (select count(*) from automation_run_items i where i.run_id = r.id)
        from automation_runs r order by created_at desc limit 8""").fetchall():
        print(f"  {r[0]} {r[1]:12} 件={r[5]:<3} created={ts(r[2])} "
              f"updated={ts(r[3])} finished={ts(r[4]) if r[4] else '-'}")
