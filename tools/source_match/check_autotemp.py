"""列出 notes 里用 auto-temp 的商品，并检查那些文件是否还能访问。"""
import os
import re
import warnings

import httpx
import psycopg

warnings.filterwarnings("ignore")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
with psycopg.connect(u) as conn:
    rows = conn.execute("""
        select detail_id, payload, automation_images
        from products
        where deleted_at is null and automation_result = true
          and payload->>'notes' like '%auto-temp%'
        order by updated_at desc
    """).fetchall()

    print(f"notes 用 auto-temp 的商品 {len(rows)} 件\n")

    import json
    ids = [x["detailId"] for x in json.load(open("/tmp/box_items.json"))]
    idset = set(ids)

    with httpx.Client(timeout=15, follow_redirects=True, verify=False) as c:
        for did, payload, ai in rows:
            payload = payload or {}
            ai = ai or {}
            notes = str(payload.get("notes") or "")
            urls = re.findall(r"https?://[^\s\"'<>]+", notes)
            ok = bad = 0
            for url in urls:
                try:
                    r = c.head(url)
                    if r.status_code == 200:
                        ok += 1
                    else:
                        bad += 1
                except Exception:  # noqa: BLE001
                    bad += 1
            mark = "★本次" if did in idset else "     "
            print("  %-13s %s 图 %d 张  可访问 %d / 404 %d  fail=%s" % (
                did, mark, len(urls), ok, bad, ai.get("failed")))
            if urls:
                print("             例：%s" % urls[0][-60:])