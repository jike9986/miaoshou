"""找真正可认领的候选（draft_verified_revision == revision），并真实认领 + 按标题核对妙手图片。"""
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
                     Product.claimed.is_(False))
             .order_by(Product.id.desc()).limit(40).all())
    print(f"候选 {len(cands)} 件，按核验状态分类：")
    ok_c, bad_c = [], 0
    for p in cands:
        verified = (p.draft_verified_revision is not None
                    and int(p.draft_verified_revision) == int(p.revision or 0))
        if verified and not p.automation_result:
            ok_c.append(p)
        elif verified:
            ok_c.append(p)
        else:
            bad_c += 1
    print(f"  版本核验通过(可认领): {len(ok_c)} 件")
    print(f"  版本不符(不能认领): {bad_c} 件")
    for p in ok_c[:6]:
        print(f"    pid={p.id} detail={p.detail_id} rev={p.revision} "
              f"verified={p.draft_verified_revision} 图{len(p.images or [])}")
    if not ok_c:
        print("\n没有可认领商品 —— 说明这批都没做过草稿核验")
        sys.exit(2)

    target = ok_c[0]
    print(f"\n选定 pid={target.id} detail={target.detail_id}")
    print(f"  标题: {str(target.title)[:60]}")
    pl = target.payload if isinstance(target.payload, dict) else {}
    print(f"  imgUrls[0] = {str((pl.get('imgUrls') or [''])[0])[:100]}")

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
        print(f"  result: {json.dumps(r, ensure_ascii=False)[:190]}")

    print("\n=== 妙手采集箱按标题找这件 ===")
    want = str(target.title or "").strip()[:24]
    client = account_service.account_client(acc)
    hit = None
    for page in range(1, 8):
        resp = client.collect_box_list(status="all", page_no=page, page_size=60)
        rows = collect_box_service.listing_rows(resp)
        if not rows:
            break
        for r in rows:
            if want and want[:18] in str(r.get("title") or ""):
                hit = r
                break
        if hit:
            break
    if not hit:
        print(f"  ✗ 采集箱里没找到标题含「{want}」的商品")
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