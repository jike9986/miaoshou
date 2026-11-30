"""查这批的真实状态：图片是否真的跑完、草稿核验是否通过。"""
import json
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")

with open("/tmp/batch_result.json", encoding="utf-8") as fh:
    data = json.load(fh)

did_list = [r["detailId"] for r in data["results"]]
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

with psycopg.connect(u) as conn:
    print("%-13s %-9s %-9s %-4s %-4s %-4s %-22s %s" % (
        "detailId", "rev", "verified", "req", "sub", "fail", "图片状态", "原因"))
    print("-" * 110)
    bad = 0
    for did in did_list:
        r = conn.execute("""
            select p.revision, p.draft_verified_revision, p.automation_images,
                   p.title
            from products p where p.detail_id=%s and p.deleted_at is null
        """, (did,)).fetchone()
        if not r:
            print("%-13s (库里没有)" % did)
            bad += 1
            continue
        rev, verified, ai, title = r
        ai = ai or {}
        st = ("done" if ai.get("completed") else
              "queued" if ai.get("queued") else
              "failed" if (ai.get("failed") or 0) > 0 else "?")
        ok = (verified is not None and verified == rev
              and ai.get("completed") is True and (ai.get("failed") or 0) == 0)
        if not ok:
            bad += 1
        print("%-13s %-9s %-9s %-4s %-4s %-4s %-22s %s%s" % (
            did, rev, verified, ai.get("requested"), ai.get("submitted"),
            ai.get("failed"), st, str(ai.get("reason") or "")[:40],
            "" if ok else "   <<< 未完成"))
    print()
    print(f"真正完成 {len(did_list)-bad}/{len(did_list)}")