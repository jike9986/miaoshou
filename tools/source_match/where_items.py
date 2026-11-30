"""查「自动化结果」里的商品按账号/店铺分布，对照界面上的账号店铺。"""
import json
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
with psycopg.connect(u) as conn:
    print("=== 账号 ===")
    for r in conn.execute("select id, name from accounts order by id").fetchall():
        print("  id=%-4s %s" % r)

    print()
    print("=== 自动化结果（automation_result=true）按账号/店铺 ===")
    rows = conn.execute("""
        select p.account_id, a.name, p.shop_id, p.shop_name, count(*) as n,
               sum(case when p.draft_verified_revision = p.revision then 1 else 0 end) as verified
        from products p left join accounts a on a.id = p.account_id
        where p.deleted_at is null and p.automation_result = true
        group by 1,2,3,4 order by n desc
    """).fetchall()
    for acc, aname, shop, sname, n, ver in rows:
        print("  account=%-4s %-14s shop=%-12s %-16s 共%-4d 已核验%d" % (
            acc, aname or "", shop, (sname or "")[:16], n, ver))

    print()
    print("=== 本次 100 件按账号/店铺 ===")
    ids = [x["detailId"] for x in json.load(open("/tmp/box_items.json"))]
    rows = conn.execute("""
        select p.account_id, a.name, p.shop_id, count(*)
        from products p left join accounts a on a.id = p.account_id
        where p.detail_id = any(%s) and p.deleted_at is null
        group by 1,2,3 order by 4 desc
    """, (ids,)).fetchall()
    for acc, aname, shop, n in rows:
        print("  account=%-4s %-14s shop=%-12s %d 件" % (acc, aname or "", shop, n))

    print()
    print("=== 本次 100 件的 automation_result 状态 ===")
    r = conn.execute("""
        select count(*), sum(case when automation_result then 1 else 0 end)
        from products where detail_id = any(%s) and deleted_at is null
    """, (ids,)).fetchone()
    print("  共 %d 件，其中 automation_result=true 的 %s 件" % (r[0], r[1]))