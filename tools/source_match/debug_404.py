"""列出某件商品 payload 里 404 的图片 URL，并对照本地结果文件。"""
import os
import re
import sys
import warnings

import httpx

warnings.filterwarnings("ignore")

from db.session import SessionLocal  # noqa: E402
from models import ImageJob, Product  # noqa: E402
from core.config import get_settings  # noqa: E402

DID = sys.argv[1]
db = SessionLocal()
try:
    p = (db.query(Product)
         .filter(Product.detail_id == DID, Product.deleted_at.is_(None))
         .one_or_none())
    if p is None:
        print("没找到")
        sys.exit()
    payload = p.payload or {}
    notes = str(payload.get("notes") or "")
    urls = list(payload.get("imgUrls") or [])
    urls += re.findall(r"https?://[^\s\"'<>]+", notes)
    uniq = list(dict.fromkeys(str(x) for x in urls))

    results_dir = str(get_settings().image_results_dir)
    jobs = (db.query(ImageJob).filter(ImageJob.product_id == p.id).all())

    with httpx.Client(timeout=20, verify=False, follow_redirects=True) as c:
        for u in uniq:
            try:
                r = c.get(u)
                ok = r.status_code == 200 and len(r.content) > 3000
            except Exception:  # noqa: BLE001
                ok = False
            if ok:
                continue
            name = u.rsplit("/", 1)[-1]
            print("404/坏:", u[-70:])
            print("   文件名:", name)
            hit = None
            for job in jobs:
                if job.filename and (job.filename == name or job.filename.endswith(name)):
                    hit = job
                    break
            if hit:
                src = os.path.join(results_dir, hit.filename)
                print("   对应 job:", hit.id[:10], "本地文件存在:", os.path.isfile(src),
                      (os.path.getsize(src) if os.path.isfile(src) else "-"))
            else:
                print("   没有对应 job")
finally:
    db.close()