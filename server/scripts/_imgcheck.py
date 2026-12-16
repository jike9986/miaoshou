import sys
import os
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

BASE = "https://aohuang888.com/tk-product-automation/"
ROOT = "/var/www/tk-product-automation/"

db = SessionLocal()
try:
    ids = [949, 953, 948, 950, 951, 954]
    print("=== 每个 URL 的磁盘文件 + HTTP 状态 ===")
    missing_disk = 0
    bad_http = 0
    checked = 0
    for pid in ids:
        p = db.get(Product, pid)
        if not p:
            continue
        pl = p.payload if isinstance(p.payload, dict) else {}
        for u in (pl.get("imgUrls") or []):
            u = str(u)
            if not u.startswith(BASE):
                continue
            rel = u[len(BASE):]
            path = os.path.join(ROOT, rel)
            checked += 1
            on_disk = os.path.isfile(path)
            if not on_disk:
                missing_disk += 1
            out = subprocess.run(
                ["curl", "-s", "-o", "/dev/null", "-m", "15",
                 "-w", "%{http_code}", u],
                capture_output=True, text=True, timeout=25)
            code = out.stdout.strip()
            if code != "200":
                bad_http += 1
            if (not on_disk) or code != "200":
                print(f"  ✗ pid={pid} 磁盘={on_disk} HTTP={code}")
                print(f"      {u}")
            elif checked <= 4:
                print(f"  ✓ pid={pid} 磁盘=True HTTP=200  {rel[:60]}")
    print(f"\n  共检查 {checked} 张：磁盘缺失 {missing_disk}，HTTP 非200 {bad_http}")
finally:
    db.close()