"""在采集箱里按 detailId 找认领后的商品，核对图片（2026-12-07）。"""
import sys
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from services import account_service, collect_box_service

TARGET = "3589823468"
ACCOUNT_ID = 12

db = SessionLocal()
try:
    acc = db.get(Account, ACCOUNT_ID)
    client = account_service.account_client(acc)

    print("=== client 可用方法 ===")
    print("  " + ", ".join(m for m in dir(client) if not m.startswith("_"))[:400])

    print(f"\n=== 在采集箱里找 detailId={TARGET} ===")
    found = None
    scanned = 0
    for status in ("all", "notPublish", "published"):
        for page in range(1, 8):
            try:
                resp = client.collect_box_list(status=status, page_no=page, page_size=60)
            except Exception as exc:  # noqa: BLE001
                print(f"  status={status} page={page} 失败: {type(exc).__name__}")
                break
            rows = collect_box_service.listing_rows(resp)
            if not rows:
                break
            scanned += len(rows)
            for r in rows:
                if str(r.get("detailId")) == TARGET:
                    found = r
                    break
            if found:
                break
        if found:
            break
    print(f"  扫描 {scanned} 行")
    if not found:
        print("  未找到。改用原始行字段搜索：")
        resp = client.collect_box_list(status="all", page_no=1, page_size=60)
        raw = (resp.get("data") or {}).get("detailList") or []
        if raw:
            print(f"  原始行字段: {list(raw[0].keys())}")
            for row in raw:
                for f in ("collectBoxDetailId", "commonCollectBoxDetailId"):
                    if str(row.get(f)) == TARGET:
                        print(f"  命中字段 {f}: {row.get('title')}  img={row.get('thumbnail')}")
    else:
        u = str(found.get("imageUrl") or "")
        print(f"  ✓ 找到: {str(found.get('title'))[:55]}")
        print(f"    图片: {u[:105]}")
        code = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "12",
                               "-w", "%{http_code}", u],
                              capture_output=True, text=True, timeout=20).stdout.strip() if u else "-"
        print(f"    HTTP: {code}")
finally:
    db.close()