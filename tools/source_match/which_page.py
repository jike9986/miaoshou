"""按界面排序列出自动化结果，标出本次 100 件在第几页。"""
import json
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
ids = [x["detailId"] for x in json.load(open("/tmp/box_items.json"))]
idset = set(ids)

with psycopg.connect(u) as conn:
    rows = conn.execute("""
        select p.detail_id, p.saved_at, p.title, p.shop_id, p.draft_verified_revision, p.revision
        from products p
        where p.deleted_at is null and p.automation_result = true
        order by p.saved_at desc nulls last, p.id desc
    """).fetchall()

    print("自动化结果共 %d 件，按界面排序（saved_at desc）：" % len(rows))
    page_size = 24
    hit_pages = []
    for i, (did, saved, title, shop, ver, rev) in enumerate(rows):
        page = i // page_size + 1
        mine = did in idset
        if mine:
            hit_pages.append(page)
        if i < 30 or mine:
            print("  %3d. p%-2d %-13s %s %s" % (
                i + 1, page, did, "★本次" if mine else "      ",
                (title or "")[:28]))
    print()
    print("本次 100 件分布在页:", sorted(set(hit_pages)))
    print("本次 100 件最早位置:", min(i for i, r in enumerate(rows) if r[0] in idset) + 1)
    print("本次 100 件最晚位置:", max(i for i, r in enumerate(rows) if r[0] in idset) + 1)