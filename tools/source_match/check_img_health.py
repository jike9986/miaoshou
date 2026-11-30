"""检查本次 100 件商品的每张图片 URL 是否真的可用（大小 + 图片头）。"""
import json
import os
import re
import warnings

import httpx
import psycopg

warnings.filterwarnings("ignore")

MIN_BYTES = 3000  # 小于这个基本是占位图/损坏

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
ids = [x["detailId"] for x in json.load(open("/tmp/box_items.json"))]

with psycopg.connect(u) as conn:
    rows = conn.execute("""
        select detail_id, payload, automation_images from products
        where detail_id = any(%s) and deleted_at is null
    """, (ids,)).fetchall()

    m = {r[0]: r for r in rows}
    bad_items = []
    total_imgs = tiny = broken = ok = 0

    with httpx.Client(timeout=20, follow_redirects=True, verify=False) as c:
        for did in ids:
            r = m.get(did)
            if not r:
                continue
            payload, ai = r[1] or {}, r[2] or {}
            notes = str(payload.get("notes") or "")
            urls = list(payload.get("imgUrls") or [])
            urls += re.findall(r"https?://[^\s\"'<>]+", notes)
            seen, uniq = set(), []
            for x in urls:
                x = str(x)
                if x not in seen:
                    seen.add(x)
                    uniq.append(x)
            item_tiny = item_broken = 0
            for url in uniq:
                total_imgs += 1
                try:
                    resp = c.get(url)
                    body = resp.content
                    head = body[:12]
                    is_img = (head[:3] == b"\xff\xd8\xff" or head[:8] == b"\x89PNG\r\n\x1a\n"
                              or head[:4] == b"RIFF" or head[:6] in (b"GIF87a", b"GIF89a"))
                    if resp.status_code != 200 or not is_img:
                        broken += 1
                        item_broken += 1
                    elif len(body) < MIN_BYTES:
                        tiny += 1
                        item_tiny += 1
                    else:
                        ok += 1
                except Exception:  # noqa: BLE001
                    broken += 1
                    item_broken += 1
            if item_tiny or item_broken:
                bad_items.append((did, len(uniq), item_tiny, item_broken))

    print(f"检查 {len(ids)} 件商品，共 {total_imgs} 张图")
    print(f"  正常 {ok} 张")
    print(f"  过小(<{MIN_BYTES}B) {tiny} 张")
    print(f"  打不开/不是图 {broken} 张")
    print()
    print(f"有问题的商品 {len(bad_items)} 件：")
    for did, n, t, b in bad_items[:25]:
        print("  %-13s 共 %2d 张  过小 %d  失败 %d" % (did, n, t, b))