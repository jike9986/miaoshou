"""列出当前会出现在「自动化结果」里的商品，看是不是超了。"""
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
with psycopg.connect(u) as conn:
    rows = conn.execute("""
        select detail_id, revision, draft_verified_revision, updated_at,
               (automation_images->>'completed') as done,
               (automation_images->>'failed') as fail
        from products
        where deleted_at is null
          and automation_result is true
          and draft_verified_revision is not null
          and draft_verified_revision = revision
        order by updated_at desc
    """).fetchall()

    print("自动化结果里现有 %d 件：\n" % len(rows))
    import datetime
    for i, (did, rev, ver, upd, done, fail) in enumerate(rows, 1):
        t = datetime.datetime.fromtimestamp(float(upd or 0)).strftime("%H:%M")
        print("  %2d. %-13s rev=%-3s ver=%-3s  %s  done=%s fail=%s" % (
            i, did, rev, ver, t, done, fail))