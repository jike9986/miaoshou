"""核对刚刚认领成功那件在妙手采集箱里的图片（2026-12-07）。"""
import sys
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from models.product import Product
from services import account_service, collect_box_service

db = SessionLocal()
try:
    p = db.get(Product, 723)
    acc = db.get(Account, p.account_id)
    print(f"商品 pid=723 claimed={p.claimed} shop={p.claimed_shop_id} detail={p.detail_id}")
    print(f"  标题: {str(p.title)[:70]}")

    client = account_service.account_client(acc)
    resp = client.collect_box_list(status="all", page_no=1, page_size=20)
    rows = collect_box_service.listing_rows(resp)
    print(f"\n=== 采集箱最新 10 条 ===")
    for r in rows[:10]:
        t = str(r.get("title") or "")
        u = str(r.get("imageUrl") or "")
        code = "-"
        if u:
            code = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "12",
                                   "-w", "%{http_code}", u],
                                  capture_output=True, text=True, timeout=20).stdout.strip()
        host = u.split("/")[2] if "://" in u else "?"
        print(f"  [{code}] {host:<28} {t[:44]}")
        if code != "200" and u:
            print(f"         {u[:100]}")

    # 精确比对：用标题前 15 字
    head = str(p.title or "").strip()[:15]
    print(f"\n=== 按前 15 字「{head}」精确找 ===")
    found = False
    for page in range(1, 12):
        resp = client.collect_box_list(status="all", page_no=page, page_size=60)
        rs = collect_box_service.listing_rows(resp)
        if not rs:
            break
        for r in rs:
            if head and head in str(r.get("title") or ""):
                u = str(r.get("imageUrl") or "")
                code = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "12",
                                       "-w", "%{http_code}", u],
                                      capture_output=True, text=True, timeout=20).stdout.strip()
                print(f"  ✓ 第{page}页找到: {str(r.get('title'))[:55]}")
                print(f"     图片: {u[:100]}")
                print(f"     HTTP: {code}")
                found = True
                break
        if found:
            break
    if not found:
        print("  仍未找到 —— 妙手可能改了标题，或商品进了别的列表")
        # 用全量搜 boxId 附近的商品
        print("\n  采集箱前 60 条里是否有含 'berlubang' 的:")
        for page in range(1, 4):
            resp = client.collect_box_list(status="all", page_no=page, page_size=60)
            for r in collect_box_service.listing_rows(resp):
                if "berlubang" in str(r.get("title") or "").casefold():
                    print(f"    {str(r.get('detailId'))} {str(r.get('title'))[:60]}")
finally:
    db.close()