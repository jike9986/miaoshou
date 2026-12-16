"""用生产同款条件找真正可入库→可认领的商品，并完成真实认领（2026-12-07）。"""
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
                      warehouse_service)

db = SessionLocal()
try:
    # 完全复刻 _verified_automation_product_ids 的条件
    # 直接调生产函数，不在脚本里复制条件（复制就会和线上漂移）
    ids = [r[0] for r in warehouse_service._verified_automation_product_ids(db).all()]
    print(f"=== 可入库的自动化结果: {len(ids)} 件 ===")
    for pid in ids[:10]:
        p = db.get(Product, pid)
        print(f"  pid={pid} acc={p.account_id} shop={p.shop_id} rev={p.revision} "
              f"图{len(p.images or [])} 标题={str(p.title)[:28]}")

    if not ids:
        print("\n没有可入库商品。检查 723 为什么不行：")
        p = db.get(Product, 723)
        print(f"  pid=723 automation_result={p.automation_result} "
              f"rev={p.revision} verified={p.draft_verified_revision}")
        jobs = db.query(ImageJob).filter(ImageJob.product_id == 723).all()
        from collections import Counter
        print(f"  ImageJob 状态分布: {Counter(j.status for j in jobs)}")
        sys.exit(2)

    target = db.get(Product, ids[0])
    acc = db.get(Account, target.account_id)
    shop_id = str(target.shop_id or "")
    print(f"\n=== 选定 pid={target.id} 账号={acc.name} 店铺={shop_id} ===")
    print(f"  标题: {str(target.title)[:58]}")
    iu = (target.payload or {}).get("imgUrls") or []
    print(f"  imgUrls[{len(iu)}] 首张: {str(iu[0])[:95] if iu else '(空)'}")

    print("\n=== 步骤1：加入成品仓库（真实调用）===")
    res = warehouse_service.admit_automation_results(db, [str(target.id)])
    db.commit()
    print(f"  {json.dumps(res, ensure_ascii=False)[:200]}")
    db.expire_all()
    target = db.get(Product, target.id)
    print(f"  入库后: automation_result={target.automation_result} claimed={target.claimed}")
    iu = (target.payload or {}).get("imgUrls") or []
    print(f"  imgUrls[{len(iu)}] 首张: {str(iu[0])[:95] if iu else '(空)'}")

    print("\n=== 步骤2：验每张图能否访问 ===")
    bad = []
    for u in iu:
        c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                            "-w", "%{http_code}", str(u)],
                           capture_output=True, text=True, timeout=25).stdout.strip()
        if c != "200":
            bad.append((c, str(u)))
    print(f"  {len(iu)-len(bad)}/{len(iu)} 张可访问")

    print("\n=== 步骤3：真实认领 ===")
    batch = claim_job_service.create(db, {
        "shopId": shop_id,
        "items": [{"warehouseId": str(target.id)}],
        "confirm": True,
    }, acc.id, 64 if acc.id == 12 else target.operator_id)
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
        print(f"  result: {json.dumps(r, ensure_ascii=False)[:220]}")

    print("\n=== 步骤4：妙手采集箱核对图片 ===")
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
        print(f"  ✗ 采集箱没找到「{want[:18]}」")
    else:
        u = str(hit.get("imageUrl") or "")
        print(f"  ✓ 采集箱找到: {str(hit.get('title'))[:52]}")
        print(f"    图片: {u[:100]}")
        code = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                               "-w", "%{http_code}", u],
                              capture_output=True, text=True, timeout=25).stdout.strip() if u else "-"
        print(f"    实测 HTTP: {code}")
        print(f"    图床域名: {u.split('/')[2] if '://' in u else '?'}")
finally:
    db.close()