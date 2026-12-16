"""真实认领测试（第二版）：选未删除、可认领的商品。"""
import sys
import time
import json
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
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

    # 用生产口径选：active_query（排除软删除）+ ready + 未认领
    cands = (warehouse_service.active_query(db)
             .filter(Product.status == "ready",
                     Product.account_id == ACCOUNT_ID,
                     Product.claimed.is_(False))
             .order_by(Product.id.desc()).limit(8).all())
    print(f"可选商品 {len(cands)} 件:")
    for p in cands:
        imgs = p.images if isinstance(p.images, list) else []
        print(f"  pid={p.id} detail={p.detail_id} 图{len(imgs)} shop={p.shop_id} "
              f"删除={p.deleted_at is not None}")
    if not cands:
        print("没有可选商品")
        sys.exit(1)

    target = cands[0]
    print(f"\n选定 pid={target.id} detail={target.detail_id} 图{len(target.images or [])}")
    pl = target.payload if isinstance(target.payload, dict) else {}
    print(f"  imgUrls[0] = {str((pl.get('imgUrls') or [''])[0])[:100]}")

    print("\n=== 建批次 ===")
    batch = claim_job_service.create(db, {
        "shopId": SHOP_ID,
        "items": [{"warehouseId": str(target.id)}],
        "confirm": True,
    }, ACCOUNT_ID, OPERATOR_ID)
    db.commit()
    print(f"  {batch.id} 状态={batch.status}")

    print("\n=== 真跑 run() ===")
    t0 = time.monotonic()
    try:
        claim_job_service.run(batch.id)
    except Exception as exc:  # noqa: BLE001
        print(f"  run 抛异常: {type(exc).__name__}: {str(exc)[:200]}")
    print(f"  耗时 {time.monotonic()-t0:.1f} 秒")

    db.expire_all()
    b = db.query(Batch).filter(Batch.id == batch.id).first()
    print(f"  批次状态={b.status} 进度={b.current_index}/{len(b.detail_ids or [])}")
    prog = (b.settings or {}).get("progress") or {}
    print(f"  阶段={prog.get('stage')} saved={prog.get('saved')} processed={prog.get('processed')}")
    for r in (b.results or [])[:2]:
        print(f"  result: {json.dumps(r, ensure_ascii=False)[:200]}")

    print("\n=== 妙手采集箱核对图片 ===")
    detail_id = str(target.detail_id)
    client = account_service.account_client(acc)
    found = None
    for page in range(1, 6):
        resp = client.collect_box_list(status="all", page_no=page, page_size=60)
        rows = collect_box_service.listing_rows(resp)
        if not rows:
            break
        for r in rows:
            if str(r.get("detailId")) == detail_id:
                found = r
                break
        if found:
            break
    if not found:
        print(f"  ✗ 采集箱里没有 detail={detail_id}")
    else:
        u = str(found.get("imageUrl") or "")
        print(f"  ✓ 采集箱找到 detail={found.get('detailId')}")
        print(f"    标题: {str(found.get('title'))[:55]}")
        print(f"    图片: {u[:105]}")
        code = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                               "-w", "%{http_code}", u],
                              capture_output=True, text=True, timeout=25).stdout.strip() if u else "-"
        print(f"    实测 HTTP: {code}")

    print("\n=== 妙手详情里的全部主图 ===")
    try:
        d = client.shop_detail(detail_id, SHOP_ID)
        info = (d or {}).get("info") or {}
        imgs = info.get("imgUrls") or []
        print(f"  共 {len(imgs)} 张:")
        bad = 0
        for x in imgs:
            c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                                "-w", "%{http_code}", str(x)],
                               capture_output=True, text=True, timeout=25).stdout.strip()
            if c != "200":
                bad += 1
            print(f"    [{c}] {str(x)[:95]}")
        print(f"  → {len(imgs)-bad}/{len(imgs)} 张可访问")
    except Exception as exc:  # noqa: BLE001
        print(f"  详情查询失败: {type(exc).__name__}: {str(exc)[:120]}")
finally:
    db.close()