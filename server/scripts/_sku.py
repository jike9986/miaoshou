import os, sys, json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

db = SessionLocal()
try:
    print("=== 含 Hijau Zaitun / Unta 的商品规格 ===")
    rows = db.query(Product).filter(Product.status != "archived").all()
    hit = 0
    for p in rows:
        sku = p.sku_properties if isinstance(p.sku_properties, list) else []
        txt = json.dumps(sku, ensure_ascii=False)
        if "Hijau Zaitun" in txt or "Unta" in txt:
            hit += 1
            if hit > 3:
                continue
            print(f"\n pid={p.id} detail={p.detail_id} claimed={p.claimed}")
            print(f"   title={str(p.title)[:50]}")
            for dim in sku:
                if not isinstance(dim, dict):
                    continue
                vals = dim.get("values") or dim.get("options") or []
                names = []
                for v in vals:
                    if isinstance(v, dict):
                        names.append(str(v.get("label") or v.get("name") or v.get("value") or ""))
                    else:
                        names.append(str(v))
                print(f"   维度 {dim.get('name') or dim.get('label')}: {len(names)} 个值")
                print(f"      {names}")
    print(f"\n共 {hit} 件含这些值")
finally:
    db.close()
