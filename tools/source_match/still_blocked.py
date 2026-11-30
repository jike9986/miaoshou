"""查剩下不能入库的商品，卡在哪一条。"""
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
with psycopg.connect(u) as conn:
    rows = conn.execute("""
        select p.id, p.detail_id, p.revision, p.draft_verified_revision,
               p.automation_images
        from products p
        where p.deleted_at is null and p.automation_result is true
        order by p.updated_at desc
    """).fetchall()

    print("%-13s %-4s %-6s %-4s %-4s %s" % (
        "detailId", "rev", "verif", "req", "fail", "问题"))
    print("-" * 84)
    bad = 0
    for pid, did, rev, ver, ai in rows:
        ai = ai or {}
        probs = []
        if ver is None:
            probs.append("无核验记录")
        elif ver != rev:
            probs.append(f"ver={ver}≠rev={rev}")
        nj = conn.execute("""
            select count(*) from image_jobs
            where product_id = %s and status != 'ready'
        """, (pid,)).fetchone()[0]
        if nj:
            probs.append(f"{nj}个图未ready")
        if probs:
            bad += 1
            print("%-13s %-4s %-6s %-4s %-4s %s" % (
                did, rev, ver, ai.get("requested"), ai.get("failed"),
                " | ".join(probs)))
    print()
    print("不能入库 %d / 共 %d" % (bad, len(rows)))