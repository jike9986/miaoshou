import os, sys, json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

db = SessionLocal()
try:
    p = db.get(Product, 975)
    print(f"=== pid=975 的 sku_properties 原始结构 ===")
    print(json.dumps(p.sku_properties, ensure_ascii=False, indent=1)[:1500])

    print("\n\n=== payload 里的 skuMap 结构 ===")
    payload = p.payload if isinstance(p.payload, dict) else {}
    sku_map = payload.get("skuMap")
    if isinstance(sku_map, dict):
        print(f"  skuMap 有 {len(sku_map)} 项")
        for i, (k, v) in enumerate(list(sku_map.items())[:6]):
            print(f"\n  [{i}] key={k}")
            print(f"      {json.dumps(v, ensure_ascii=False)[:260]}")
    else:
        print(f"  skuMap 类型: {type(sku_map)}")

    print("\n\n=== payload 顶层键 ===")
    print(f"  {list(payload.keys())[:20]}")
finally:
    db.close()
