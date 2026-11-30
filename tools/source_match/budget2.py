"""查图片预扣费在 分钟/小时/日 三个窗口的占用情况。"""
import os
import time
import warnings

import psycopg

warnings.filterwarnings("ignore")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
now = time.time()

with psycopg.connect(u) as conn:
    row = conn.execute(
        "select value from settings where key = 'image.limits'").fetchone()
    limits = row[0] if row else {}
    print("配置:", limits)
    print()

    for label, window in (("分钟", 60), ("小时", 3600), ("日", 86400)):
        used = conn.execute("""
            select count(*), coalesce(sum(reserved_milliyuan), 0)
            from image_jobs
            where created_at > %s
              and status in ('ready', 'queued', 'submitted')
        """, (now - window,)).fetchone()
        cap = limits.get({"分钟": "minute", "小时": "hour", "日": "day"}[label])
        print("%s窗口: %d 张, 预扣 %.2f 元 (上限 %s 张)" % (
            label, used[0], (used[1] or 0) / 1000, cap))

    print()
    budget = None
    budgets = limits.get("budgets") or {}
    for key in ("minute", "hour", "day"):
        budget = budgets.get(key)
        if budget:
            break
    print("budgetMilliyuan =", limits.get("budgetMilliyuan"))

    print()
    print("=== 最近 1 小时 ===")
    r = conn.execute("""
        select count(*), coalesce(sum(reserved_milliyuan), 0)
        from image_jobs where created_at > %s
    """, (now - 3600,)).fetchone()
    print("  新建 %d 张，预扣 %.2f 元" % (r[0], (r[1] or 0) / 1000))

    print()
    print("=== 今日 24 小时（按状态） ===")
    for st, n, res in conn.execute("""
        select status, count(*), coalesce(sum(reserved_milliyuan), 0)
        from image_jobs where created_at > %s group by 1 order by 2 desc
    """, (now - 86400,)).fetchall():
        print("  %-12s %4d 张  %8.2f 元" % (st, n, (res or 0) / 1000))