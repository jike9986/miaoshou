import sys
import os
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

PROD_DIR = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip().rstrip("/")
AUTO_DIR = os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", "").strip().rstrip("/")
PROD_BASE = os.environ.get("AOHUANG_IMAGE_PRODUCT_BASE", "").strip().rstrip("/") + "/"
AUTO_BASE = os.environ.get("AOHUANG_IMAGE_LOCAL_BASE", "").strip().rstrip("/") + "/"


def on_disk(directory, rel):
    stem, _ = os.path.splitext(rel)
    for ext in ("", ".jpg", ".png", ".webp", ".jpeg"):
        n = rel if not ext else stem + ext
        if os.path.isfile(os.path.join(directory, n)):
            return True
    return False


db = SessionLocal()
try:
    ready = db.query(Product).filter(Product.status == "ready").all()
    print(f"=== status='ready' 共 {len(ready)} 件 ===")
    bad_cover = []
    for p in ready:
        c = str(p.cover or "")
        if not c:
            bad_cover.append((p.id, "cover 为空", ""))
            continue
        if c.startswith(PROD_BASE):
            if not on_disk(PROD_DIR, c[len(PROD_BASE):]):
                bad_cover.append((p.id, "cover 指向成品区但文件缺失", c))
        elif c.startswith(AUTO_BASE):
            rel = c[len(AUTO_BASE):]
            if on_disk(AUTO_DIR, rel):
                bad_cover.append((p.id, "cover 还在临时区（图在）", c))
            elif on_disk(PROD_DIR, rel):
                bad_cover.append((p.id, "cover 指临时区但文件在成品区", c))
            else:
                bad_cover.append((p.id, "cover 两边都没有", c))

    print(f"=== cover 有问题的商品: {len(bad_cover)} 件 ===")
    from collections import Counter
    kinds = Counter(k[1] for k in bad_cover)
    for k, n in kinds.items():
        print(f"  {k}: {n}")
    print("")
    for pid, kind, c in bad_cover[:12]:
        print(f"  pid={pid} [{kind}]")
        print(f"      {c[:100]}")

    # 对「文件在成品区」的直接看能不能自动修
    fixable = [k for k in bad_cover if k[1] == "cover 指临时区但文件在成品区"]
    print("")
    print(f"=== 可自动修复（文件已在成品区）: {len(fixable)} 件 ===")
    nofix = [k for k in bad_cover if k[1] in ("cover 两边都没有", "cover 指向成品区但文件缺失")]
    print(f"=== 需重新采集（真丢失）: {len(nofix)} 件 ===")
    for pid, kind, c in nofix[:10]:
        print(f"  pid={pid} [{kind}] {c[:85]}")
finally:
    db.close()