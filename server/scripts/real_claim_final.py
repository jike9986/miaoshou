"""真实端到端认领：用那唯一一件核验通过的商品（2026-12-07）。"""
import sys
import time
import json
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from models.batch import Batch
from models.product import Product
from services import (account_service, claim_job_service, collect_box_service,
                      warehouse_service)

db = SessionLocal()
try:
    rows = (warehouse_service.active_query(db)
            .filter(Product.status == "ready",
                    Product.automation_result.is_(True),
                    Product.claimed.is_(False))
            .order_by(Product.id.desc()).all())
    target = None
    for p in rows:
        if (p.draft_verified_revision is not None
                and int(p.draft_verified_revision) == int(p.revision or 0)):
            target = p
            break
    if target is None:
        print("没有核验通过的商品")
        sys.exit(1)

    acc = db.get(Account, target.account_id)
    shop_id = str(target.shop_id or "")
    print(f"账号: {acc.id} {acc.name}  店铺: {shop_id}")
    print(f"目标: pid={target.id} detail={target.detail_id} rev={target.revision}")
    print(f"  标题: {str(target.title)[:58]}")
    iu = (target.payload or {}).get("imgUrls") or []
    print(f"  imgUrls[{len(iu)}] 首张: {str(iu[0])[:98] if iu else '(空)'}")

    print("\n=== 步骤1：加入成品仓库 ===")
    res = warehouse_service.admit_automation_results(db, [str(target.id)])
    db.commit()
    print(f"  {json.dumps(res, ensure_ascii=False)[:180]}")
    db.expire_all()
    target = db.get(Product, target.id)
    print(f"  automation_result={target.automation_result} claimed={target.claimed}")
    iu = (target.payload or {}).get("imgUrls") or []
    print(f"  入库后 imgUrls[{len(iu)}]")

    print("\n=== 步骤2：验每张图 ===")
    bad = []
    for u in iu:
        c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                            "-w", "%{http_code}", str(u)],
                           capture_output=True, text=True, timeout=25).stdout.strip()
        if c != "200":
            bad.append((c, str(u)))
    print(f"  {len(iu)-len(bad)}/{len(iu)} 张可访问")
    for c, u in bad[:3]:
        print(f"    [{c}] {u[:88]}")

    print("\n=== 步骤3：真实认领 ===")
    batch = claim_job_service.create(db, {
        "shopId": shop_id,
        "items": [{"warehouseId": str(target.id)}],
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
    prog = (b.settings or {}).get("progress") or {}
    print(f"  阶段={prog.get('stage')} saved={prog.get('saved')}")
    for r in (b.results or [])[:2]:
        print(f"  result: {json.dumps(r, ensure_ascii=False)[:220]}")

    print("\n=== 步骤4：妙手采集箱核对 ===")
    want = str(target.title or "").strip()
    client = account_service.account_client(acc)
    hit = None
    for page in range(1, 10):
        resp = client.collect_box_list(status="all", page_no=page, page_size=60)
        rows2 = collect_box_service.listing_rows(resp)
        if not rows2:
            break
        for r in rows2:
            t = str(r.get("title") or "")
            if want[:18] and want[:18] in t:
                hit = r
                break
        if hit:
            break
    if not hit:
        print(f"  ✗ 采集箱没找到标题含「{want[:18]}」")
    else:
        u = str(hit.get("imageUrl") or "")
        print(f"  ✓ 找到: {str(hit.get('title'))[:52]}")
        print(f"    图片: {u[:100]}")
        code = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                               "-w", "%{http_code}", u],
                              capture_output=True, text=True, timeout=25).stdout.strip() if u else "-"
        print(f"    实测 HTTP: {code}")
        print(f"    图床: {u.split('/')[2] if '://' in u else '?'}")
finally:
    db.close()