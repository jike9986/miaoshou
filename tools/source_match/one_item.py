"""查某个 detailId 的完整图片状态与失败原因。"""
import os
import sys
import warnings

import psycopg

warnings.filterwarnings("ignore")

DID = sys.argv[1]
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
with psycopg.connect(u) as conn:
    r = conn.execute("""
        select id, revision, draft_verified_revision, automation_images, updated_at
        from products where detail_id=%s and deleted_at is null
    """, (DID,)).fetchone()
    if not r:
        print("没有这件商品")
        sys.exit()
    pid, rev, ver, ai, upd = r
    ai = ai or {}
    print(f"detailId={DID} productId={pid}")
    print(f"  revision={rev} draft_verified={ver}  {'OK' if ver == rev else 'MISMATCH'}")
    print(f"  queued={ai.get('queued')} completed={ai.get('completed')} "
          f"running={ai.get('running')} failed={ai.get('failed')}")
    print(f"  requested={ai.get('requested')} submitted={ai.get('submitted')}")
    print(f"  generation={str(ai.get('generation'))[:12]}")
    print(f"  reason={ai.get('reason')}")
    print(f"  updated_at={upd}")
    print("  image_jobs:")
    for j in conn.execute("""
        select status, count(*) from image_jobs where product_id=%s group by 1
    """, (pid,)).fetchall():
        print("    ", j)
    for j in conn.execute("""
        select id, status, message from image_jobs
        where product_id=%s and status not in ('ready') limit 5
    """, (pid,)).fetchall():
        print("     异常任务:", j[0][:12], j[1], j[2])