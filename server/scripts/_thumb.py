import sys
import os
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product
from services import warehouse_service

db = SessionLocal()
try:
    ready = db.query(Product).filter(Product.status == "ready").all()
    print(f"=== ready 商品 {len(ready)} 件，检查派生图（缩略图/中等图）===")

    prod_dir = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip().rstrip("/")
    thumbs = os.path.join(prod_dir, "thumbs")
    mid = os.path.join(prod_dir, "mid")
    print(f"  thumbs 目录存在: {os.path.isdir(thumbs)}  文件数: {len(os.listdir(thumbs)) if os.path.isdir(thumbs) else 0}")
    print(f"  mid    目录存在: {os.path.isdir(mid)}  文件数: {len(os.listdir(mid)) if os.path.isdir(mid) else 0}")

    missing_thumb = 0
    missing_orig = 0
    samples = []
    for p in ready:
        body = warehouse_service.serialize(p)
        thumb = str(body.get("imageThumb") or "")
        image = str(body.get("image") or "")
        if thumb and "/products/thumbs/" in thumb:
            rel = thumb.split("/products/thumbs/")[-1]
            if not os.path.isfile(os.path.join(thumbs, rel)):
                missing_thumb += 1
                if len(samples) < 5:
                    samples.append(("thumb", p.id, rel))
        if image and "/products/" in image and "/products/thumbs/" not in image:
            rel = image.split("/products/")[-1]
            stem = os.path.splitext(rel)[0]
            if not any(os.path.isfile(os.path.join(prod_dir, stem + e))
                       for e in (".jpg", ".png", ".webp", ".jpeg")):
                missing_orig += 1
                if len(samples) < 10:
                    samples.append(("orig", p.id, rel))

    print("")
    print(f"  缩略图缺失（imageThumb 指向不存在的文件）: {missing_thumb} 件")
    print(f"  原图缺失（image 指向不存在的文件）: {missing_orig} 件")
    print("")
    for kind, pid, rel in samples:
        print(f"  [{kind}] pid={pid} {rel[:70]}")
finally:
    db.close()