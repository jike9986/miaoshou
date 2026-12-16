"""真实端到端认领测试：建自动化任务 → 认领 → 核对妙手采集箱图片（2026-12-07）。

完全走生产路径：
    AutomationRun(publishEnabled=True) + AutomationRunItem(publish_status=running)
    → claim_job_service.create() → claim_job_service.run()
    → 回查妙手采集箱该商品的图片，逐个实测 HTTP
"""
import sys
import time
import json
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from core.utils import now_ts
from db.session import SessionLocal
from models.account import Account
from models.automation_run import AutomationRun, AutomationRunItem
from models.batch import Batch
from models.product import Product
from services import account_service, claim_job_service, collect_box_service, warehouse_service

ACCOUNT_ID = 12
OPERATOR_ID = 64
SHOP_ID = "19977183"

db = SessionLocal()
try:
    acc = db.get(Account, ACCOUNT_ID)
    print(f"账号: {acc.id} {acc.name}")

    # 选一件版本的核验通过、未认领的自动化商品
    cands = (warehouse_service.active_query(db)
             .filter(Product.status == "ready",
                     Product.account_id == ACCOUNT_ID,
                     Product.claimed.is_(False),
                     Product.automation_result.is_(True))
             .order_by(Product.id.desc()).limit(40).all())
    target = None
    for p in cands:
        if (p.draft_verified_revision is not None
                and int(p.draft_verified_revision) == int(p.revision or 0)):
            target = p
            break
    if target is None:
        print("没有版本核验通过的可认领商品")
        sys.exit(1)

    print(f"选定 pid={target.id} detail={target.detail_id} rev={target.revision}")
    print(f"  标题: {str(target.title)[:58]}")
    pl = target.payload if isinstance(target.payload, dict) else {}
    iu = pl.get("imgUrls") or []
    print(f"  imgUrls[{len(iu)}] 首张: {str(iu[0])[:98] if iu else '(空)'}")

    print("\n=== 提交前验 payload 每张图 ===")
    bad = 0
    for u in iu:
        c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                            "-w", "%{http_code}", str(u)],
                           capture_output=True, text=True, timeout=25).stdout.strip()
        if c != "200":
            bad += 1
            print(f"    [{c}] {str(u)[:88]}")
    print(f"  {len(iu)-bad}/{len(iu)} 张可访问")

    # 建自动化任务（模拟 UI 里「发布到店铺」已启动）
    run_id = f"arun_realtest_{int(time.time())}"
    run = AutomationRun(id=run_id, status="running", account_id=ACCOUNT_ID,
                        owner_operator_id=OPERATOR_ID, shop_id=SHOP_ID,
                        settings={"publishEnabled": True},
                        created_at=now_ts(), updated_at=now_ts())
    db.add(run)
    db.flush()
    item = AutomationRunItem(
        run_id=run_id, key=f"{target.account_id}:{target.id}",
        detail_id=str(target.detail_id), source_shop_id=str(target.shop_id or ""),
        title=str(target.title or ""), product_id=target.id,
        process_status="succeeded", publish_status="running",
        created_at=now_ts(), updated_at=now_ts())
    db.add(item)
    db.commit()
    print(f"\n=== 已建自动化任务 {run_id}（publishEnabled=True）===")

    print("=== 建认领批次 + 真跑 ===")
    batch = claim_job_service.create(db, {
        "shopId": SHOP_ID,
        "items": [{"warehouseId": str(target.id)}],
        "confirm": True,
    }, ACCOUNT_ID, OPERATOR_ID)
    db.commit()
    print(f"  批次 {batch.id}")
    t0 = time.monotonic()
    try:
        claim_job_service.run(batch.id)
    except Exception as exc:  # noqa: BLE001
        print(f"  run 异常: {type(exc).__name__}: {str(exc)[:220]}")
    print(f"  耗时 {time.monotonic()-t0:.1f} 秒")

    db.expire_all()
    b = db.query(Batch).filter(Batch.id == batch.id).first()
    print(f"  状态={b.status} 进度={b.current_index}/{len(b.detail_ids or [])}")
    for r in (b.results or [])[:2]:
        print(f"  result: {json.dumps(r, ensure_ascii=False)[:200]}")

    print("\n=== 妙手采集箱核对（按标题找）===")
    want = str(target.title or "").strip()
    client = account_service.account_client(acc)
    hit = None
    for page in range(1, 8):
        resp = client.collect_box_list(status="all", page_no=page, page_size=60)
        rows = collect_box_service.listing_rows(resp)
        if not rows:
            break
        for r in rows:
            t = str(r.get("title") or "")
            if want[:20] and want[:20] in t:
                hit = r
                break
        if hit:
            break
    if not hit:
        print(f"  ✗ 采集箱没找到标题含「{want[:20]}」")
    else:
        u = str(hit.get("imageUrl") or "")
        print(f"  ✓ 找到: {str(hit.get('title'))[:55]}")
        print(f"    图片: {u[:105]}")
        code = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                               "-w", "%{http_code}", u],
                              capture_output=True, text=True, timeout=25).stdout.strip() if u else "-"
        print(f"    实测 HTTP: {code}")
finally:
    db.close()