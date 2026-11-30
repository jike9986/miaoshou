"""直接查库里最近处理的商品状态，不依赖任何临时文件。"""
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")

LIMIT = 40

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
with psycopg.connect(u) as conn:
    rows = conn.execute("""
        select p.detail_id, p.revision, p.draft_verified_revision,
               p.automation_images, p.title
        from products p
        where p.deleted_at is null
          and p.automation_images is not null
          and p.updated_at > extract(epoch from now()) - 7200
        order by p.updated_at desc
        limit %s
    """, (LIMIT,)).fetchall()

    print("%-13s %-4s %-5s %-4s %-4s %-4s %-10s %s" % (
        "detailId", "rev", "verif", "req", "sub", "fail", "图片", "原因"))
    print("-" * 96)
    done = pending = failed = 0
    for did, rev, verif, ai, title in rows:
        ai = ai or {}
        f = ai.get("failed") or 0
        if ai.get("completed"):
            st, done = "done", done + 1
        elif f:
            st, failed = "fail", failed + 1
        elif ai.get("queued"):
            st, pending = "queued", pending + 1
        else:
            st = "?"
        ok = (verif is not None and verif == rev and ai.get("completed") is True and f == 0)
        flag = "" if ok else ("  <<<" if st == "done" else "")
        print("%-13s %-4s %-5s %-4s %-4s %-4s %-10s %s%s" % (
            did, rev, verif, ai.get("requested"), ai.get("submitted"), f, st,
            str(ai.get("reason") or "")[:36], flag))
    print()
    print("已完成 %d / 进行中 %d / 失败 %d" % (done, pending, failed))
    for r in conn.execute("""
        select status, count(*) from image_jobs
        where created_at > extract(epoch from now()) - 7200
        group by 1 order by 2 desc
    """).fetchall():
        print("  image_jobs %-10s %d" % r)