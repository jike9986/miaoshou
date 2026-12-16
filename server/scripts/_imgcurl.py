import sys, subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from services import account_service, collect_box_service

db = SessionLocal()
try:
    acc = db.get(Account, 21)
    client = account_service.account_client(acc)
    resp = client.collect_box_list(status="notPublish", page_no=1, page_size=60)
    rows = collect_box_service.listing_rows(resp)
    urls = [str(r.get("imageUrl")) for r in rows if r.get("imageUrl")][:6]
    print("=== 采集箱图片 URL 实测可访问性 ===")
    for u in urls:
        out = subprocess.run(
            ["curl", "-s", "-o", "/dev/null", "-m", "20", "-A", "Mozilla/5.0",
             "-w", "HTTP=%{http_code} 大小=%{size_download}B", u],
            capture_output=True, text=True, timeout=30)
        print(f"  {out.stdout}  {u[:75]}")
finally:
    db.close()