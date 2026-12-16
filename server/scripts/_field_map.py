import sys
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product
from services import warehouse_service

db = SessionLocal()
try:
    for pid in (597, 600, 607, 984):
        p = db.get(Product, pid)
        print(f"=== pid={pid} ===")
        print(f"  cover 列 : {str(p.cover)[:95]}")
        imgs = p.images if isinstance(p.images, list) else []
        print(f"  images 列: [{len(imgs)}] {str(imgs[0])[:95] if imgs else '(空)'}")
        pl = p.payload if isinstance(p.payload, dict) else {}
        iu = pl.get("imgUrls") or []
        print(f"  payload.imgUrls[0]: {str(iu[0])[:95] if iu else '(空)'}")
        body = warehouse_service.serialize(p)
        print(f"  → serialize image      : {str(body.get('image'))[:95]}")
        print(f"  → serialize imageThumb : {str(body.get('imageThumb'))[:95]}")
        print(f"  → serialize images[0]  : {str((body.get('images') or [''])[0])[:95]}")
        print("")
finally:
    db.close()