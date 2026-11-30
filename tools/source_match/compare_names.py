"""对比：妙手里的图片 URL 文件名 vs 本地结果目录里的真实文件名。

`image_upload.upload_image` 返回的 URL 文件名可能和本地文件不同名
（它拼了 job id 前缀），于是 URL 404。
"""
import json
import os
import re
import sys
import warnings

warnings.filterwarnings("ignore")

from core.config import get_settings  # noqa: E402
from db.session import SessionLocal  # noqa: E402
from models import Account, ImageJob, Product  # noqa: E402
from services import account_service, product_service  # noqa: E402

DID = sys.argv[1]
WEB = "/var/www/tk-product-automation"
results = str(get_settings().image_results_dir)

db = SessionLocal()
try:
    p = (db.query(Product)
         .filter(Product.detail_id == DID, Product.deleted_at.is_(None))
         .one_or_none())
    if p is None:
        print("本地没有")
        sys.exit()
    acc = db.get(Account, p.account_id)
    client = account_service.account_client(acc)
    info = product_service.detail_block(client.shop_detail(DID, p.shop_id))["info"]
    client.close()

    notes = str(info.get("notes") or info.get("description") or "")
    urls = [str(x) for x in (info.get("imgUrls") or [])]
    urls += re.findall(r"https?://[^\s\"'<>]+", notes)
    uniq = list(dict.fromkeys(urls))

    jobs = (db.query(ImageJob).filter(ImageJob.product_id == p.id).all())
    job_names = [j.filename for j in jobs if j.filename]

    print(f"妙手里 {len(uniq)} 张图\n")
    for u in uniq[:6]:
        rel = u.split("/tk-product-automation/", 1)[-1]
        disk = os.path.join(WEB, rel)
        name = rel.rsplit("/", 1)[-1]
        # 本地结果目录里有没有这个文件
        in_results = os.path.isfile(os.path.join(results, name))
        # 有没有哪个 job 的 filename 以它结尾
        tail = [n for n in job_names if n.endswith(name) or name.endswith(n)]
        print(f"URL  {rel}")
        print(f"     磁盘: {'有' if os.path.isfile(disk) else '无'} | "
              f"results: {'有' if in_results else '无'} | "
              f"匹配 job: {len(tail)} 个")
        if tail:
            print(f"     job 文件名: {tail[0]}")
            print(f"     results 里有该 job 文件: "
                  f"{os.path.isfile(os.path.join(results, tail[0]))}")
        print()
finally:
    db.close()