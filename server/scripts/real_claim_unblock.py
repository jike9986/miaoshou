"""先把挡路的 unknown 图片任务刷新掉，再做真实认领（2026-12-07）。"""
import sys
import time
import json
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from models.batch import Batch
from models.image_job import ImageJob
from models.product import Product
from services import (account_service, claim_job_service, collect_box_service,
                      image_service, warehouse_service)

PID = 723
SINCE = time.monotonic()

db = SessionLocal()
try:
    p = db.get(Product, PID)
    acc = db.get(Account, p.account_id)
    print(f"目标 pid={PID} 账号={acc.name} 店铺={p.shop_id} rev={p.revision} verified={p.draft_verified_revision}")

    jobs = db.query(ImageJob).filter(ImageJob.product_id == PID,
                                     ImageJob.status != "ready").all()
    print(f"挡路的图片任务 {len(jobs)} 个:")
    for j in jobs:
        print(f"  {j.id[:16]} status={j.status} source={j.source} "
              f"msg={str(j.message or '')[:60]}")

    print("\n=== 刷新这些任务（真实查妙手）===")
    for j in jobs:
        try:
            image_service.refresh(db, j.id)
            db.commit()
            db.refresh(j)
            print(f"  {j.id[:16]} → {j.status}  {str(j.message or '')[:50]}")
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            print(f"  {j.id[:16]} 刷新失败: {type(exc).__name__}: {str(exc)[:90]}")

    db.expire_all()
    left = db.query(ImageJob).filter(ImageJob.product_id == PID,
                                     ImageJob.status != "ready").count()
    print(f"\n仍非 ready: {left} 个")
    if left:
        print("→ 无法完成入库，真实认领做不到（这 69 件都卡在这里）")
        sys.exit(3)

    print("\n=== 步骤1：加入成品仓库 ===")
    res = warehouse_service.admit_automation_results(db, [str(PID)])
    db.commit()
    print(f"  {json.dumps(res, ensure_ascii=False)[:180]}")
    db.expire_all()
    p = db.get(Product, PID)
    print(f"  automation_result={p.automation_result} claimed={p.claimed}")
    iu = (p.payload or {}).get("imgUrls") or []
    print(f"  imgUrls[{len(iu)}] 首张: {str(iu[0])[:95] if iu else '(空)'}")

    print("\n=== 步骤2：验图 ===")
    bad = 0
    for u in iu:
        c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                            "-w", "%{http_code}", str(u)],
                           capture_output=True, text=True, timeout=25).stdout.strip()
        if c != "200":
            bad += 1
    print(f"  {len(iu)-bad}/{len(iu)} 张可访问")

    print("\n=== 步骤3：真实认领 ===")
    batch = claim_job_service.create(db, {
        "shopId": str(p.shop_id),
        "items": [{"warehouseId": str(PID)}],
        "confirm": True,
    }, acc.id, 64)
    db.commit()
    print(f"  批次 {batch.id}")
    t0 = time.monotonic()
    try:
        claim_job_service.run(batch.id)
    except Exception as exc:  # noqa: BLE001
        print(f"  run 异常: {type(exc).__name__}: {str(exc)[:200]}")
    print(f"  耗时 {time.monotonic()-t0:.1f} 秒")

    db.expire_all()
    b = db.query(Batch).filter(Batch.id == batch.id).first()
    print(f"  状态={b.status} 进度={b.current_index}/{len(b.detail_ids or [])}")
    for r in (b.results or [])[:2]:
        print(f"  result: {json.dumps(r, ensure_ascii=False)[:200]}")

    print("\n=== 步骤4：妙手采集箱核对 ===")
    want = str(p.title or "").strip()
    client = account_service.account_client(acc)
    hit = None
    for page in range(1, 10):
        resp = client.collect_box_list(status="all", page_no=page, page_size=60)
        rows = collect_box_service.listing_rows(resp)
        if not rows:
            break
        for r in rows:
            if want[:18] and want[:18] in str(r.get("title") or ""):
                hit = r
                break
        if hit:
            break
    if not hit:
        print(f"  ✗ 采集箱没找到「{want[:18]}」")
    else:
        u = str(hit.get("imageUrl") or "")
        print(f"  ✓ {str(hit.get('title'))[:50]}")
        print(f"    图片: {u[:100]}")
        code = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                               "-w", "%{http_code}", u],
                              capture_output=True, text=True, timeout=25).stdout.strip() if u else "-"
        print(f"    实测 HTTP: {code}")
finally:
    db.close()