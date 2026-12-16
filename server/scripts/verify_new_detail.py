"""核对认领后妙手新建商品 3589823468 的图片（2026-12-07）。"""
import sys
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from services import account_service

NEW_DETAIL = "3589823468"
SHOP_ID = "19977183"
ACCOUNT_ID = 12

db = SessionLocal()
try:
    acc = db.get(Account, ACCOUNT_ID)
    client = account_service.account_client(acc)

    print(f"=== shop_detail({NEW_DETAIL}, {SHOP_ID}) ===")
    d = client.shop_detail(NEW_DETAIL, SHOP_ID)
    info = (d or {}).get("info") or {}
    print(f"  标题: {str(info.get('title'))[:70]}")
    print(f"  oriTitle: {str(info.get('oriTitle'))[:70]}")
    print(f"  重量: {info.get('weight')}  类目: {info.get('cid')}")

    imgs = info.get("imgUrls") or []
    print(f"\n  主图 {len(imgs)} 张:")
    bad = 0
    for u in imgs:
        c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "12",
                            "-w", "%{http_code}", str(u)],
                           capture_output=True, text=True, timeout=20).stdout.strip()
        if c != "200":
            bad += 1
        host = str(u).split("/")[2] if "://" in str(u) else "?"
        print(f"    [{c}] {host:<26} {str(u)[:78]}")
    print(f"  → 主图 {len(imgs)-bad}/{len(imgs)} 可访问")

    # SKU 图
    spl = info.get("skuPropertyList") or []
    total_sku = 0
    bad_sku = 0
    print(f"\n  规格 {len(spl)} 组:")
    for prop in spl:
        vals = prop.get("attrValueList") or []
        print(f"    {prop.get('attrName') or prop.get('propName')}: {len(vals)} 个值")
        for v in vals:
            u = v.get("imgUrl")
            if not u:
                continue
            total_sku += 1
            c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "12",
                                "-w", "%{http_code}", str(u)],
                               capture_output=True, text=True, timeout=20).stdout.strip()
            if c != "200":
                bad_sku += 1
                print(f"      [{c}] {str(v.get('attrValue'))} {str(u)[:70]}")
    print(f"  → SKU 图 {total_sku-bad_sku}/{total_sku} 可访问")

    # 详情图（notes）
    notes = str(info.get("notes") or "")
    import re
    detail_urls = re.findall(r"https?://[^\s\"'<>]+\.(?:jpg|jpeg|png|webp)", notes, re.I)
    print(f"\n  详情图 {len(detail_urls)} 张:")
    bad_d = 0
    for u in detail_urls:
        c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "12",
                            "-w", "%{http_code}", u],
                           capture_output=True, text=True, timeout=20).stdout.strip()
        if c != "200":
            bad_d += 1
            print(f"    [{c}] {u[:85]}")
    print(f"  → 详情图 {len(detail_urls)-bad_d}/{len(detail_urls)} 可访问")
finally:
    db.close()