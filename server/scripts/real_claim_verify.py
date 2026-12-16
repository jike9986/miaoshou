"""真跑认领 + 核验妙手侧图片（2026-12-07）。"""
import sys
import time
import json
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from models.batch import Batch
from services import account_service, claim_job_service, collect_box_service

BATCH_ID = "clm_737168a16583"
ACCOUNT_ID = 12
DETAIL_ID = "3585015389"

print("=== 开始真跑认领（claim_job_service.run）===")
t0 = time.monotonic()
try:
    claim_job_service.run(BATCH_ID)
except Exception as exc:  # noqa: BLE001
    print(f"  run 抛异常: {type(exc).__name__}: {exc}")
cost = time.monotonic() - t0
print(f"  耗时 {cost:.1f} 秒")

db = SessionLocal()
try:
    b = db.query(Batch).filter(Batch.id == BATCH_ID).one_or_none()
    if b:
        print(f"  批次状态: {b.status}  进度 {b.current_index}/{len(b.detail_ids or [])}")
        prog = (b.settings or {}).get("progress") or {}
        print(f"  阶段: {prog.get('stage')}  成功={prog.get('saved')} 处理={prog.get('processed')}")
        res = b.results or []
        for r in res[:3]:
            print(f"    result: {json.dumps(r, ensure_ascii=False)[:180]}")
        if b.errors:
            print(f"  错误: {b.errors[:2]}")
finally:
    db.close()

print("")
print("=== 去妙手采集箱核对这件的图片 ===")
db = SessionLocal()
try:
    acc = db.get(Account, ACCOUNT_ID)
    client = account_service.account_client(acc)
    found = None
    for page in range(1, 6):
        try:
            resp = client.collect_box_list(status="all", page_no=page, page_size=60)
        except Exception as exc:  # noqa: BLE001
            print(f"  第{page}页拉取失败: {type(exc).__name__}")
            break
        rows = collect_box_service.listing_rows(resp)
        if not rows:
            break
        for r in rows:
            if str(r.get("detailId")) == DETAIL_ID:
                found = r
                break
        if found:
            break
    if not found:
        print(f"  ✗ 采集箱里没找到 detail={DETAIL_ID}")
    else:
        print(f"  ✓ 找到 detail={found.get('detailId')}")
        print(f"    标题: {str(found.get('title'))[:60]}")
        print(f"    图片: {str(found.get('imageUrl'))[:110]}")
        u = str(found.get("imageUrl") or "")
        if u:
            out = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                                  "-w", "%{http_code}", u],
                                 capture_output=True, text=True, timeout=25)
            print(f"    实测 HTTP: {out.stdout.strip()}")
        # 再查详情拿全部图
        try:
            d = client.shop_detail(DETAIL_ID, "19977183")
            info = (d or {}).get("info") or {}
            imgs = info.get("imgUrls") or []
            print(f"    详情主图 {len(imgs)} 张:")
            for x in imgs[:5]:
                code = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                                       "-w", "%{http_code}", str(x)],
                                      capture_output=True, text=True, timeout=25).stdout.strip()
                print(f"      [{code}] {str(x)[:95]}")
        except Exception as exc:  # noqa: BLE001
            print(f"    详情查询失败: {type(exc).__name__}: {str(exc)[:100]}")
finally:
    db.close()