"""查「自动化结果」里的商品，逐个核对入库要求的 5 个条件。"""
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
with psycopg.connect(u) as conn:
    rows = conn.execute("""
        select p.id, p.detail_id, p.automation_result,
               p.revision, p.draft_verified_revision,
               p.account_id, p.shop_id
        from products p
        where p.deleted_at is null
          and p.automation_result is true
        order by p.updated_at desc
    """).fetchall()

    print("automation_result=true 的商品 %d 件\n" % len(rows))
    print("%-13s %-4s %-5s %-6s %-6s %s" % (
        "detailId", "rev", "verif", "item", "imgs", "问题"))
    print("-" * 90)
    bad = 0
    for pid, did, auto, rev, ver, acc, shop in rows:
        problems = []
        if ver is None or ver != rev:
            problems.append(f"rev={rev}≠ver={ver}")
        item = conn.execute("""
            select i.id, i.process_status, r.account_id,
                   i.source_shop_id, i.detail_id
            from automation_run_items i
            join automation_runs r on r.id = i.run_id
            where i.product_id = %s
            order by i.updated_at desc limit 1
        """, (pid,)).fetchone()
        if not item:
            problems.append("无run记录")
            item_ok = "无"
        else:
            st = item[1]
            item_ok = st
            if st != "succeeded":
                problems.append(f"item={st}")
            if str(item[2]) != str(acc):
                problems.append(f"账号{item[2]}≠{acc}")
            if str(item[3]) != str(shop):
                problems.append(f"店铺{item[3]}≠{shop}")
            if str(item[4]) != str(did):
                problems.append("detailId不符")
        njobs = conn.execute("""
            select count(*) from image_jobs
            where product_id = %s and status != 'ready'
        """, (pid,)).fetchone()[0]
        if njobs:
            problems.append(f"{njobs}个图任务未ready")
        if problems:
            bad += 1
        print("%-13s %-4s %-5s %-6s %-6s %s" % (
            did, rev, ver, item_ok, njobs or "0",
            " | ".join(problems) or "OK"))
    print()
    print("有问题 %d 件 / 共 %d 件" % (bad, len(rows)))