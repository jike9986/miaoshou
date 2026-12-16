import sys, os
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.image_job import ImageJob
from models.product import Product
from services import warehouse_service

PID = int(sys.argv[1]) if len(sys.argv) > 1 else 401
NAME = sys.argv[2] if len(sys.argv) > 2 else "58814421fd972fe9d1718fef01dfc27b30c87da704e5d2b3677ceade34fa644f"

db = SessionLocal()
try:
    p = db.get(Product, PID)
    print(f"=== pid={PID} acc={p.account_id} {p.status} ===")
    print(f"  标题: {str(p.title)[:60]}")
    print(f"  images 数: {len(p.images or [])}")
    for u in (p.images or [])[:10]:
        mark = "  ← 失效" if NAME in str(u) else ""
        print(f"    {str(u)[:95]}{mark}")

    print("")
    print("=== 这个失效文件有没有对应的译文任务 ===")
    hit = None
    for j in db.query(ImageJob).filter(ImageJob.product_id == PID).all():
        if NAME in str(j.source_url):
            hit = j
            print(f"  找到 job={j.id[:16]} status={j.status}")
            print(f"    filename={str(j.filename)[:60]}")
            url = warehouse_service._public_result_url(j)
            print(f"    译文公网地址: {url[:100] if url else '(无)'}")
    if hit is None:
        print("  没有对应任务 —— 这张图从未提交过翻译")

    print("")
    print("=== 看 payload 里这张在哪、其余图是否正常 ===")
    pl = p.payload if isinstance(p.payload, dict) else {}
    import re
    URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)
    for field in ("imgUrls", "notes", "skuPropertyList", "colorMap", "sizeChart"):
        v = pl.get(field)
        if v is None:
            continue
        urls = URL_RE.findall(str(v))
        bad = [u for u in urls if NAME in u]
        print(f"  {field}: {len(urls)} 个地址，其中失效 {len(bad)}")
finally:
    db.close()