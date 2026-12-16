"""打印 shop_detail 原始响应，定位认领后商品（2026-12-07）。"""
import sys
import json
import re
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from services import account_service

URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)
NEW = "3589823468"
SHOP = "19977183"

db = SessionLocal()
try:
    acc = db.get(Account, 12)
    client = account_service.account_client(acc)

    print(f"=== shop_detail({NEW}, {SHOP}) 原始响应（前 900 字）===")
    d = client.shop_detail(NEW, SHOP)
    print(json.dumps(d, ensure_ascii=False)[:900])

    print("\n=== 该响应里的图片地址 ===")
    urls = set()
    def walk(n, dep=0):
        if dep > 10:
            return
        if isinstance(n, str):
            urls.update(URL_RE.findall(n))
        elif isinstance(n, list):
            for x in n:
                walk(x, dep+1)
        elif isinstance(n, dict):
            for v in n.values():
                walk(v, dep+1)
    walk(d)
    ok = bad = 0
    for u in sorted(urls):
        c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "12",
                            "-w", "%{http_code}", u],
                           capture_output=True, text=True, timeout=20).stdout.strip()
        host = u.split("/")[2] if "://" in u else "?"
        if c == "200":
            ok += 1
        else:
            bad += 1
        print(f"  [{c}] {host:<24} {u[:80]}")
    print(f"  → {ok}/{ok+bad} 可访问")

    print("\n=== 换店铺试：这账号的所有店铺 ===")
    try:
        sl = client.shop_list()
        shops = (sl.get("data") or sl.get("list") or []) if isinstance(sl, dict) else []
        for s in (shops or [])[:10]:
            if isinstance(s, dict):
                print(f"  shopId={s.get('shopId') or s.get('id')} name={s.get('shopName') or s.get('name')}")
    except Exception as exc:  # noqa: BLE001
        print(f"  shop_list 失败: {type(exc).__name__}")
finally:
    db.close()