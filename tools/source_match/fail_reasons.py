"""汇总当前所有图片任务失败的真实原因（按 message 分组）。"""
import os
import time
import warnings

import psycopg

warnings.filterwarnings("ignore")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
now = time.time()

with psycopg.connect(u) as conn:
    print("=== 图片任务状态（全部历史） ===")
    for st, n in conn.execute(
            "select status, count(*) from image_jobs group by 1 order by 2 desc").fetchall():
        print("  %-12s %d" % (st, n))

    print()
    print("=== 失败任务的 message 分组 ===")
    for msg, n in conn.execute("""
        select coalesce(nullif(message, ''), '(空)') as m, count(*)
        from image_jobs where status = 'failed'
        group by 1 order by 2 desc limit 20
    """).fetchall():
        print("  %4d  %s" % (n, str(msg)[:90]))

    print()
    print("=== 24 小时内失败任务 ===")
    for msg, n in conn.execute("""
        select coalesce(nullif(message, ''), '(空)') as m, count(*)
        from image_jobs where status = 'failed' and created_at > %s
        group by 1 order by 2 desc limit 20
    """, (now - 86400,)).fetchall():
        print("  %4d  %s" % (n, str(msg)[:90]))

    print()
    print("=== 商品层面：因图片问题失败的（failed>0） ===")
    total = conn.execute("""
        select count(*) from products
        where deleted_at is null and automation_result = true
          and (automation_images->>'failed')::int > 0
    """).fetchone()[0]
    print("  %d 件" % total)
    for did, fail, req, sub, reason in conn.execute("""
        select detail_id,
               (automation_images->>'failed')::int,
               (automation_images->>'requested')::int,
               (automation_images->>'submitted')::int,
               coalesce(automation_images->>'reason', '')
        from products
        where deleted_at is null and automation_result = true
          and (automation_images->>'failed')::int > 0
        order by updated_at desc limit 15
    """).fetchall():
        print("  %-13s fail=%-3s req=%-3s sub=%-3s  %s" % (
            did, fail, req, sub, str(reason)[:60]))