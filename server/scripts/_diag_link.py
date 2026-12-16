import sys, json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.batch import Batch, BatchItem

IDS = ["clm_1f9e1394dc87", "clm_1c2d81ab6404"]
db = SessionLocal()
try:
    for bid in IDS:
        b = db.query(Batch).filter(Batch.id == bid).first()
        if not b:
            print(f"{bid} 不存在")
            continue
        print(f"=== {bid} ===")
        print(f"  acc={b.account_id} op={b.operator_id} shop={b.shop_id} status={b.status}")
        print(f"  件数={len(b.detail_ids or [])} 进度={b.current_index}")
        prog = (b.settings or {}).get("progress") or {}
        for k in ("stage", "link", "error", "attempt", "built", "need", "elapsed", "reason"):
            if k in prog:
                print(f"    {k} = {str(prog[k])[:120]}")
        print(f"  results: {json.dumps(b.results or [], ensure_ascii=False)[:250]}")
        print(f"  errors: {json.dumps(b.errors or [], ensure_ascii=False)[:250]}")
        items = db.query(BatchItem).filter(BatchItem.batch_id == bid).all()
        for it in items[:3]:
            print(f"    item {it.detail_id} status={it.status} msg={str(it.message)[:100]}")
        print("")
finally:
    db.close()