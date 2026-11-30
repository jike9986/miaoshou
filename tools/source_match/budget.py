"""查图片翻译的预算用量。"""
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
with psycopg.connect(u) as conn:
    print("=== 今日图片任务 ===")
    rows = conn.execute("""
        select status, count(*), sum(reserved_milliyuan), 0
        from image_jobs
        where created_at > extract(epoch from now()) - 86400
        group by 1 order by 2 desc
    """).fetchall()
    for st, n, res, cost in rows:
        print("  %-12s %4d 张  预扣=%s 毫  实扣=%s 毫" % (st, n, res, cost))

    print()
    print("=== 额度设置 ===")
    for key, val in conn.execute(
            "select key, value from settings where key like 'image.limits%'").fetchall():
        print(" ", key, "=", val)

    print()
    tot = conn.execute("""
        select count(*), 0,
               sum(coalesce(reserved_milliyuan, 0))
        from image_jobs
        where created_at > extract(epoch from now()) - 86400
    """).fetchone()
    print("今日 %d 张，实扣 %.2f 元，预扣 %.2f 元" % (
        tot[0], (tot[1] or 0) / 1000, (tot[2] or 0) / 1000))

    print()
    print("=== 未完成的任务(占用预扣) ===")
    for st, n, res in conn.execute("""
        select status, count(*), sum(reserved_milliyuan)
        from image_jobs where status not in ('ready')
        group by 1
    """).fetchall():
        print("  %-12s %d 张  预扣 %s 毫" % (st, n, res))