"""查商品的 payload 里详情图/主图的实际 URL，判断哪些是原图哪些是译图。"""
import json
import os
import sys
import warnings

import psycopg

warnings.filterwarnings("ignore")

DID = sys.argv[1]
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

with psycopg.connect(u) as conn:
    row = conn.execute("""
        select id, payload, title from products where detail_id=%s and deleted_at is null
    """, (DID,)).fetchone()
    if not row:
        print("没找到")
        sys.exit()
    pid, payload, title = row
    payload = payload or {}

    print("detailId =", DID, " productId =", pid)
    print("title =", str(title)[:70])
    print()
    print("payload 顶层字段:", sorted(payload.keys())[:20])
    print()

    # 主图
    for key in ("imgUrls", "images", "mainImages"):
        v = payload.get(key)
        if isinstance(v, list) and v:
            print(f"{key}: {len(v)} 张")
            for i, u2 in enumerate(v, 1):
                print("  %2d. %s" % (i, str(u2)[-75:]))
            break

    print()
    # 详情图可能在 notes 里
    notes = str(payload.get("notes") or "")
    print("notes 长度:", len(notes))
    import re
    urls = re.findall(r"https?://[^\s\"'<>]+", notes)
    print("notes 里的图片 URL:", len(urls))
    for i, u2 in enumerate(urls[:15], 1):
        print("  %2d. %s" % (i, u2[-75:]))

    print()
    print("=== image_jobs 与 payload 的对应 ===")
    jobs = conn.execute("""
        select source, source_url, filename, status from image_jobs
        where product_id=%s order by created_at
    """, (pid,)).fetchall()
    print("任务数:", len(jobs))
    for src, src_url, fn, st in jobs:
        print("  %-7s %-8s src=%s" % (src, st, str(src_url)[-50:]))
        if fn:
            print("           -> %s" % fn[-50:])