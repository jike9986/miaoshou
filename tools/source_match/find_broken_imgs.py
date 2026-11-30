"""找 payload 里引用了小文件（<3KB）的图片，这类必然是裂图。"""
import json
import os
import re
import warnings

import psycopg

warnings.filterwarnings("ignore")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
ids = [x["detailId"] for x in json.load(open("/tmp/box_items.json"))]

ROOT = "/var/www/tk-product-automation"
SMALL = 3000

with psycopg.connect(u) as conn:
    rows = conn.execute("""
        select detail_id, payload from products
        where detail_id = any(%s) and deleted_at is null
    """, (ids,)).fetchall()

    hits = []
    for did, payload in rows:
        payload = payload or {}
        notes = str(payload.get("notes") or "")
        urls = list(payload.get("imgUrls") or [])
        urls += re.findall(r"https?://[^\s\"'<>]+", notes)
        for url in set(str(x) for x in urls):
            path = url.split("/tk-product-automation/", 1)[-1]
            full = os.path.join(ROOT, path)
            try:
                size = os.path.getsize(full)
            except OSError:
                size = -1
            if size < SMALL:
                hits.append((did, size, url))

    print(f"引用小文件(<{SMALL}B)的图片 {len(hits)} 处：")
    for did, size, url in hits[:30]:
        print("  %-13s %6d B  %s" % (did, size, url[-58:]))

    # 同时统计：payload 引用的文件中，磁盘上根本不存在的
    missing = []
    for did, payload in rows:
        payload = payload or {}
        notes = str(payload.get("notes") or "")
        urls = list(payload.get("imgUrls") or [])
        urls += re.findall(r"https?://[^\s\"'<>]+", notes)
        for url in set(str(x) for x in urls):
            path = url.split("/tk-product-automation/", 1)[-1]
            full = os.path.join(ROOT, path)
            if not os.path.isfile(full):
                missing.append((did, url))
    print()
    print(f"磁盘上不存在的图片 {len(missing)} 处：")
    for did, url in missing[:20]:
        print("  %-13s %s" % (did, url[-58:]))