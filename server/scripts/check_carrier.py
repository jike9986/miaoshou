"""查认领实际写入妙手的载体内容（commonId=4193314385）及其图片（2026-12-07）。"""
import sys
import json
import re
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from services import account_service

COMMON_ID = "4193314385"
ACCOUNT_ID = 12
URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)

db = SessionLocal()
try:
    acc = db.get(Account, ACCOUNT_ID)
    client = account_service.account_client(acc)

    print(f"=== common_box_detail({COMMON_ID}) ===")
    d = client.common_box_detail(COMMON_ID)
    data = (d or {}).get("data") if isinstance(d, dict) else None
    if data is None:
        data = d
    print(f"  顶层键: {list(data.keys())[:18] if isinstance(data, dict) else type(data)}")
    info = (data or {}).get("productInfo") or {}
    print(f"  标题: {str(info.get('title'))[:70]}")

    # 收集所有图片 URL
    urls = set()
    def walk(node, depth=0):
        if depth > 12:
            return
        if isinstance(node, str):
            urls.update(URL_RE.findall(node))
        elif isinstance(node, list):
            for x in node:
                walk(x, depth + 1)
        elif isinstance(node, dict):
            for v in node.values():
                walk(v, depth + 1)
    walk(data)

    print(f"\n  载体里共 {len(urls)} 个图片地址:")
    bad = 0
    from collections import Counter
    hosts = Counter()
    for u in sorted(urls):
        c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "12",
                            "-w", "%{http_code}", u],
                           capture_output=True, text=True, timeout=20).stdout.strip()
        host = u.split("/")[2] if "://" in u else "?"
        hosts[host] += 1
        if c != "200":
            bad += 1
            print(f"    [{c}] {host:<26} {u[:78]}")
    print(f"\n  图床分布: {dict(hosts)}")
    print(f"  → {len(urls)-bad}/{len(urls)} 可访问")

    # 主图字段
    for key in ("imgUrls", "images", "mainImgUrls"):
        v = (info or {}).get(key) or (data or {}).get(key)
        if isinstance(v, list) and v:
            print(f"\n  {key}（{len(v)} 张）:")
            for u in v[:8]:
                print(f"    {str(u)[:96]}")
finally:
    db.close()