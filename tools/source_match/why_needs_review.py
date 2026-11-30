"""查「待核对」的商品具体卡在哪一条核验条件。"""
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
with psycopg.connect(u) as conn:
    rows = conn.execute("""
        select p.detail_id, p.revision, p.draft_verified_revision,
               p.automation_images, i.process_status, i.process_reason
        from products p
        join automation_run_items i
          on i.process_result->>'productId' = p.id::text
        where p.deleted_at is null
          and i.process_status = 'needs_review'
        order by i.updated_at desc
        limit 20
    """).fetchall()

    print("待核对 %d 件\n" % len(rows))
    for did, rev, verified_rev, ai, status, reason in rows:
        ai = ai or {}
        c1 = ai.get("completed") is True
        c2 = (ai.get("failed") or 0) == 0
        c3 = verified_rev is not None and verified_rev == rev
        bad = []
        if not c1:
            bad.append("completed=False")
        if not c2:
            bad.append(f"failed={ai.get('failed')}")
        if not c3:
            bad.append(f"draft_verified={verified_rev} != revision={rev}")
        print("%-13s %s" % (did, " | ".join(bad) or "(三项都过)"))
        print("      reason: %s" % str(reason or "")[:100])
        print("      req=%s sub=%s fail=%s running=%s" % (
            ai.get("requested"), ai.get("submitted"),
            ai.get("failed"), ai.get("running")))