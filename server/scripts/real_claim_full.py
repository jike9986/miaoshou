"""真实端到端：加入成品仓库 → 认领 → 核对妙手采集箱图片（2026-12-07）。

这是负责人在界面上走的完整流程，一步不少：
    自动化结果（auto=True, claimed=False）
    → warehouse_service.admit_automation_results()   加入成品仓库
    → claim_job_service.create() + run()             真实认领（调妙手）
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
from models.batch import Batch
from models.product import Product
from services import (account_service, claim_job_service, collect_box_service,
                      warehouse_service)

ACCOUNT_ID = 12
OPERATOR_ID = 64
SHOP_ID = "19977183"

db = SessionLocal()
try:
    acc = db.get(Account, ACCOUNT_ID)
    print(f"账号: {acc.id} {acc.name}")

    # 从 69 件未入库的自动化结果里选一件图片全可访问的
    cands = (warehouse_service.active_query(db)
             .filter(Product.status == "ready",
                     Product.account_id == ACCOUNT_ID,
                     Product.automation_result.is_(True),
                     Product.claimed.is_(False))
             .order_by(Product.id.desc()).limit(12).all())
    print(f"未入库自动化结果: {len(cands)} 件")

    target = None
    for p in cands:
        pl = p.payload if isinstance(p.payload, dict) else {}
        iu = pl.get("imgUrls") or []
        if not iu:
            continue
        ok = 0
        for u in iu[:3]:
            c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "12",
                                "-w", "%{http_code}", str(u)],
                               capture_output=True, text=True, timeout=20).stdout.strip()
            if c == "200":
                ok += 1
        if ok == len(iu[:3]):
            target = p
            break
    if target is None:
        print("没有合适的候选")
        sys.exit(1)

    print(f"选定 pid={target.id} detail={target.detail_id}")
    print(f"  标题: {str(target.title)[:58]}")

    print("\n=== 步骤1：加入成品仓库 ===")
    res = warehouse_service.admit_automation_results(db, [str(target.id)])
    db.commit()
    print(f"  {json.dumps(res, ensure_ascii=False)[:200]}")
    db.expire_all()
    target = db.get(Product, target.id)
    print(f"  automation_result={target.automation_result} claimed={target.claimed}")
    iu = (target.payload or {}).get("imgUrls") or []
    print(f"  imgUrls[{len(iu)}] 首张: {str(iu[0])[:98] if iu else '(空)'}")

    print("\n=== 步骤2：提交前验每张图 ===")
    bad = 0
    for u in iu:
        c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                            "-w", "%{http_code}", str(u)],
                           capture_output=True, text=True, timeout=25).stdout.strip()
        if c != "200":
            bad += 1
            print(f"    [{c}] {str(u)[:88]}")
    print(f"  {len(iu)-bad}/{len(iu)} 张可访问")

    print("\n=== 步骤3：建认领批次 + 真跑 ===")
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
        print(f"  run 异常: {type(exc).__name__}: {str(exc)[:200]}")
    print(f"  耗时 {time.monotonic()-t0:.1f} 秒")

    db.expire_all()
    b = db.query(Batch).filter(Batch.id == batch.id).first()
    print(f"  状态={b.status} 进度={b.current_index}/{len(b.detail_ids or [])}")
    prog = (b.settings or {}).get("progress") or {}
    print(f"  阶段={prog.get('stage')} saved={prog.get('saved')}")
    for r in (b.results or [])[:2]:
        print(f"  result: {json.dumps(r, ensure_ascii=False)[:210]}")

    print("\n=== 步骤4：妙手采集箱核对图片（按标题找）===")
    want = str(target.title or "").strip()
    client = account_service.account_client(acc)
    hit = None
    for page in range(1, 10):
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
        print(f"  ✓ 采集箱找到: {str(hit.get('title'))[:53]}")
        print(f"    图片: {u[:105]}")
        code = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                               "-w", "%{http_code}", u],
                              capture_output=True, text=True, timeout=25).stdout.strip() if u else "-"
        print(f"    实测 HTTP: {code}")
        print(f"    归属: {u.split('/')[2] if '://' in u else '?'}")
finally:
    db.close()