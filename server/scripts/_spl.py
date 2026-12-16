import os, sys, json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

db = SessionLocal()
try:
    p = db.get(Product, 975)
    payload = p.payload if isinstance(p.payload, dict) else {}
    spl = payload.get("skuPropertyList")
    print("=== skuPropertyList 结构 ===")
    print(json.dumps(spl, ensure_ascii=False, indent=1)[:2200])
finally:
    db.close()
