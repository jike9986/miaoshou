"""验证 `_recompute` 的 images_queued 判定为什么让 run 永远 running。

## 假设（读代码得出）

`_recompute(db)`：
    images_queued = any(
        row.process_status == "succeeded"
        and row.process_result["images"]["queued"] is True for row in rows)
    if ... or images_queued:
        run.status = "running"      # ← 永远 running

而 `recover()` 只清 `product.automation_images` 的 queued，**没清**
`row.process_result["images"]["queued"]`。

两者是两份独立的数据。product 那份清了，row 那份没清 →
images_queued 永远 True → run 永远 running → 前端永远「正在恢复」。

## 验证

直接读那条 run 的 20 件，看 process_result.images.queued 到底是什么值，
以及对应 product.automation_images 是不是已经清了。
"""
from __future__ import annotations

import json
import os

import psycopg

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
RUN = "arun_22251fd67cd44becb023d6ca"

with psycopg.connect(u) as c:
    run = c.execute("""select id, status, updated_at from automation_runs
                       where id=%s""", (RUN,)).fetchone()
    print(f"run={run[0]} status={run[1]}\n")

    rows = c.execute("""
        select i.key, i.process_status, i.publish_status,
               i.process_result, i.product_id,
               p.automation_images
        from automation_run_items i
        left join products p on p.id = i.product_id
        where i.run_id = %s order by i.id""", (RUN,)).fetchall()

    print(f"{'key':>4} {'process':12} {'images.queued':14} {'product.queued':15} {'product.completed':17}")
    print("-" * 78)
    any_queued = False
    for key, ps, pub, pr, pid, ai in rows:
        pr = pr or {}
        if isinstance(pr, str):
            try:
                pr = json.loads(pr)
            except Exception:
                pr = {}
        ai = ai or {}
        if isinstance(ai, str):
            try:
                ai = json.loads(ai)
            except Exception:
                ai = {}
        img = pr.get("images") if isinstance(pr.get("images"), dict) else {}
        row_queued = img.get("queued")
        prod_queued = ai.get("queued")
        prod_done = ai.get("completed")
        if ps == "succeeded" and row_queued is True:
            any_queued = True
        print(f"{key[:4]:>4} {ps:12} {str(row_queued):14} {str(prod_queued):15} {str(prod_done):17}")

    print(f"\n_recompute 会算出 images_queued = {any_queued}")
    print(f"→ run.status = {'running（永远恢复不了）' if any_queued else '可以进终态'}")

    # 全库统计：有多少 run 因此卡死
    print("\n=== 全库：status=running 但没有任何 item 在跑的 run ===")
    stuck = c.execute("""
        select r.id, r.updated_at,
               (select count(*) from automation_run_items i
                 where i.run_id = r.id and i.process_status = 'succeeded'
                   and (i.process_result->'images'->>'queued')::bool is true) as q
        from automation_runs r
        where r.status = 'running'
          and not exists (select 1 from automation_run_items i
                          where i.run_id = r.id
                            and (i.process_status = 'running'
                                 or i.publish_status = 'running'))
    """).fetchall()
    for r in stuck:
        print(f"  {r[0]}  queued=True 的件数={r[2]}")
    if not stuck:
        print("  （无）")
