"""查 requested=0 的两件为什么没启动图片线程。"""
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
with psycopg.connect(u) as conn:
    for did in ("3562895213", "3562895216", "3562895187", "3562895178", "3562895154"):
        r = conn.execute("""
            select id, automation_images, updated_at
            from products where detail_id=%s and deleted_at is null
        """, (did,)).fetchone()
        if not r:
            print(did, "(没有)")
            continue
        pid, ai, upd = r
        ai = ai or {}
        print("%-13s id=%-4s queued=%-5s running=%-5s done=%-5s req=%-3s sub=%-3s gen=%s" % (
            did, pid, ai.get("queued"), ai.get("running"), ai.get("completed"),
            ai.get("requested"), ai.get("submitted"),
            str(ai.get("generation"))[:8]))
        print("      startedAt=%s runningAt=%s reason=%s" % (
            ai.get("startedAt"), ai.get("runningAt"), str(ai.get("reason") or "")[:60]))