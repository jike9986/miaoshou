"""实测一件商品完整流程，逐步打印 revision 与 draft_verified_revision。"""
import os
import sys
import time
import warnings

import httpx
import psycopg

warnings.filterwarnings("ignore")

TOKEN = os.environ.get("AOHUANG_TEST_TOKEN", "script-4bfc132a7d57feaf966f20b1643c280f")
BASE = "https://aohuang888.com/miaoshou-platform/api/v1"
DID = sys.argv[1] if len(sys.argv) > 1 else "3562895082"
SHOP = "19977183"

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")


def show(tag: str) -> None:
    with psycopg.connect(u) as conn:
        r = conn.execute("""
            select revision, draft_verified_revision, automation_images
            from products where detail_id=%s and deleted_at is null
        """, (DID,)).fetchone()
    if not r:
        print(f"  {tag}: (没有)")
        return
    rev, ver, ai = r
    ai = ai or {}
    mark = "OK" if ver == rev else "!!!!"
    print(f"  {tag:<18} rev={rev} verified={ver} {mark} "
          f"queued={ai.get('queued')} done={ai.get('completed')} "
          f"req={ai.get('requested')} fail={ai.get('failed')}")


print(f"=== {DID} ===")
show("开始")

body = {
    "shopId": SHOP, "targetShopId": SHOP, "accountId": "12",
    "language": "ms", "template": None, "save": True,
    "processImages": True, "mainImageCount": 9, "skuImageCount": 9,
    "detailImageCount": 9, "allowImageReview": True,
    "itemConcurrency": 5, "commonCollectBoxDetailId": None,
}
with httpx.Client(headers={"Authorization": f"Bearer {TOKEN}"}, timeout=1800,
                  verify=False) as c:
    r = c.post(f"{BASE}/collect-box/{DID}/process", json=body)
print(f"  /process -> {r.status_code}")
if r.status_code >= 400:
    print("   ", r.text[:300])
show("process 返回后")

for i in range(30):
    time.sleep(20)
    with psycopg.connect(u) as conn:
        r2 = conn.execute("""
            select automation_images from products
            where detail_id=%s and deleted_at is null
        """, (DID,)).fetchone()
    ai = (r2[0] if r2 else {}) or {}
    if ai.get("completed") or (ai.get("failed") or 0) > 0:
        show(f"图片结束(第{i+1}次)")
        break
    if (i + 1) % 3 == 0:
        show(f"等待中(第{i+1}次)")