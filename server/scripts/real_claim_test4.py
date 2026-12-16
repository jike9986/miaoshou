"""真实认领测试（第三版）：用非自动化商品，跳过自动化发布闸门。"""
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

    cands = (warehouse_service.active_query(db)
             .filter(Product.status == "ready",
                     Product.account_id == ACCOUNT_ID,
                     Product.claimed.is_(False),
                     Product.automation_result.is_(False))
             .order_by(Product.id.desc()).limit(10).all())
    print(f"非自动化、未认领、ready 商品: {len(cands)} 件")
    for p in cands[:6]:
        print(f"  pid={p.id} detail={p.detail_id} 图{len(p.images or [])} "
              f"标题={str(p.title)[:32]}")
    if not cands:
        print("没有合适的商品 —— 换账号 3 或 8 试试")
        for aid in (3, 8, 5):
            c2 = (warehouse_service.active_query(db)
                  .filter(Product.status == "ready", Product.account_id == aid,
                          Product.claimed.is_(False),
                          Product.automation_result.is_(False))
                  .order_by(Product.id.desc()).limit(5).all())
            print(f"  account {aid}: {len(c2)} 件")
        sys.exit(1)

    target = cands[0]
    print(f"\n选定 pid={target.id} detail={target.detail_id} 图{len(target.images or [])}")
    print(f"  标题: {str(target.title)[:60]}")
    pl = target.payload if isinstance(target.payload, dict) else {}
    iu = pl.get("imgUrls") or []
    print(f"  imgUrls[{len(iu)}] 首张: {str(iu[0])[:100] if iu else '(空)'}")

    print("\n=== 提交前先验 payload 里每张图能否访问 ===")
    bad = 0
    for u in iu:
        c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15",
                            "-w", "%{http_code}", str(u)],
                           capture_output=True, text=True, timeout=25).stdout.strip()
        if c != "200":
            bad += 1
            print(f"    [{c}] {str(u)[:90]}")
    print(f"  {len(iu)-bad}/{len(iu)} 张可访问")

    print("\n=== 建批次 + 真跑 ===")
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