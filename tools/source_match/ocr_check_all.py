"""全量 OCR 复查：把所有已完成商品的译图跑一遍，列出仍检出中文的图。

输出每张图所属商品的 detailId + URL + 检出的汉字，方便决定重翻哪些。
"""
import os
import sys
import warnings

import psycopg

warnings.filterwarnings("ignore")

from services import image_review_service  # noqa: E402

LIMIT = int(sys.argv[1]) if len(sys.argv) > 1 else 999
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

with psycopg.connect(u) as conn:
    rows = conn.execute("""
        select detail_id, payload from products
        where deleted_at is null and automation_result = true
          and (automation_images->>'completed') = 'true'
          and (automation_images->>'failed') in ('0', 'null')
        order by updated_at desc limit %s
    """, (LIMIT,)).fetchall()

    checked = 0
    dirty = []
    for did, payload in rows:
        payload = payload or {}
        urls = [str(x) for x in (payload.get("imgUrls") or [])]
        import re
        notes = str(payload.get("notes") or "")
        urls += re.findall(r"https?://[^\s\"'<>]+", notes)
        seen = set()
        for url in urls:
            if url in seen:
                continue
            seen.add(url)
            if "/auto-temp/store-" in url:
                continue  # 原图，跳过（另案处理）
            checked += 1
            try:
                res = image_review_service.analyze_one(url)
            except Exception:  # noqa: BLE001
                continue
            text = str(res.get("text") or "")
            cn = "".join(re.findall(r"[\u4e00-\u9fff]", text))
            if cn:
                dirty.append((did, url, cn[:24]))

    print(f"复查译图 {checked} 张")
    print(f"仍检出中文 {len(dirty)} 张")
    for did, url, cn in dirty:
        print(f"  {did}  [{cn}]  {url[-55:]}")