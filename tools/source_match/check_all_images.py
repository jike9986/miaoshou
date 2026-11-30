"""全量核对：payload 里还有多少原图没换成译图。"""
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
with psycopg.connect(u) as conn:
    rows = conn.execute("""
        select detail_id, payload, automation_images, revision, draft_verified_revision
        from products
        where deleted_at is null and automation_result = true
        order by updated_at desc
    """).fetchall()

    total = len(rows)
    clean = dirty = 0
    bad = []
    for did, payload, ai, rev, ver in rows:
        payload = payload or {}
        ai = ai or {}
        if ai.get("completed") is not True:
            continue
        mains = payload.get("imgUrls") or []
        notes = str(payload.get("notes") or "")
        stale = sum(1 for x in mains if "/auto-temp/store-" in str(x))
        stale += notes.count("/auto-temp/store-")
        if stale:
            dirty += 1
            bad.append((did, stale, ai.get("requested")))
        else:
            clean += 1

    print("已完成图片处理的商品：%d 件" % (clean + dirty))
    print("  图片已全部换成译图：%d 件" % clean)
    print("  仍有原图残留：%d 件" % dirty)
    for b in bad[:15]:
        print("    %-13s 残留 %d 处 (请求 %s 张)" % b)