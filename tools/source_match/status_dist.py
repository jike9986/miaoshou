"""看采集箱里商品的真实状态分布，以及 automation_run_items 的全部状态。"""
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
with psycopg.connect(u) as conn:
    print("=== automation_run_items 最近状态分布 ===")
    for r in conn.execute("""
        select process_status, count(*)
        from automation_run_items
        where updated_at > extract(epoch from now()) - 7200
        group by 1 order by 2 desc
    """).fetchall():
        print("  %-14s %d" % r)

    print()
    print("=== 最近 20 条明细 ===")
    for did, st, reason, ai, pr in conn.execute("""
        select i.process_result->>'detailId', i.process_status, i.process_reason,
               p.automation_images,
               (select process_status from automation_run_items x
                where x.id = i.id)
        from automation_run_items i
        left join products p on p.id::text = i.process_result->>'productId'
        where i.updated_at > extract(epoch from now()) - 7200
        order by i.updated_at desc limit 20
    """).fetchall():
        ai = ai or {}
        print("  %-13s %-14s fail=%-2s req=%-3s %s" % (
            did, st, ai.get("failed") or 0, ai.get("requested") or 0,
            str(reason or "")[:50]))