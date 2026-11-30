"""监控一件商品处理全程的 revision 变化，找出谁在推进 revision。"""
import os
import sys
import time
import warnings

import psycopg

warnings.filterwarnings("ignore")

DID = sys.argv[1] if len(sys.argv) > 1 else "3562895082"
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

last = None
print(f"=== 监控 {DID}，每 3 秒一次，共 100 次 ===")
for i in range(100):
    with psycopg.connect(u) as conn:
        r = conn.execute("""
            select revision, draft_verified_revision, automation_images, updated_at
            from products where detail_id=%s and deleted_at is null
        """, (DID,)).fetchone()
    if not r:
        print("  (没有)")
        break
    rev, ver, ai, upd = r
    ai = ai or {}
    cur = (rev, ver, ai.get("queued"), ai.get("completed"),
           ai.get("requested"), ai.get("failed"))
    if cur != last:
        print("  [%02d] rev=%-3s ver=%-5s queued=%-6s done=%-6s req=%-3s fail=%s" % (
            i, rev, ver, ai.get("queued"), ai.get("completed"),
            ai.get("requested"), ai.get("failed")))
        last = cur
    if ai.get("completed") and ver == rev:
        print("  >>> 完成且核验一致")
        break
    time.sleep(3)