"""真实认领测试：走完整生产链路，然后去妙手采集箱核对图片（2026-12-07）。

负责人要求：「你自己拿一个账号真实认领然后看图片是否还有」。

流程完全用生产代码：
    claim_job_service.create()  → 建批次
    claim_job_service.run()     → 真调妙手认领（含我新加的重试/排队）
然后回查妙手采集箱里这一件的图片地址，逐个实测 HTTP。
"""
import sys
import time
import json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from models.batch import Batch
from models.product import Product
from services import account_service, claim_job_service, collect_box_service

ACCOUNT_ID = 12
OPERATOR_ID = 64
TARGET_WID = "1016"      # 5 张图，未认领
SHOP_ID = "19977183"

db = SessionLocal()
try:
    acc = db.get(Account, ACCOUNT_ID)
    print(f"账号: {acc.id} {acc.name}")
    # 确认没有在跑的批次
    running = db.query(Batch).filter(
        Batch.account_id == ACCOUNT_ID,
        Batch.status.in_(["pending", "running"])).all()
    print(f"该账号在跑批次: {len(running)} 个")
    for b in running:
        print(f"  {b.id} {b.status}")

    p = db.get(Product, int(TARGET_WID))
    print(f"\n目标商品 pid={p.id} detail={p.detail_id} 图{len(p.images or [])} claimed={p.claimed}")
    print(f"  images[0] = {str((p.images or [''])[0])[:95]}")
    pl = p.payload if isinstance(p.payload, dict) else {}
    print(f"  payload.imgUrls[0] = {str((pl.get('imgUrls') or [''])[0])[:95]}")

    print("\n=== 建认领批次（真实调用）===")
    body = {
        "shopId": SHOP_ID,
        "items": [{"warehouseId": TARGET_WID}],
        "confirm": True,
    }
    batch = claim_job_service.create(db, body, ACCOUNT_ID, OPERATOR_ID)
    db.commit()
    print(f"  批次已建: {batch.id} 状态={batch.status}")
finally:
    db.close()
