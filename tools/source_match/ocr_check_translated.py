"""抽检译图里是否还残留中文（跑本地 OCR）。

对最近处理的一批商品，把 payload 里的译图 URL 下载下来跑 OCR，
统计每张图识别到的汉字数量。这是「译文图有没有真的清掉中文」的直接证据。
"""
import os
import sys
import warnings

import psycopg

warnings.filterwarnings("ignore")

from services import image_review_service  # noqa: E402

LIMIT = int(sys.argv[1]) if len(sys.argv) > 1 else 5
PER_ITEM = int(sys.argv[2]) if len(sys.argv) > 2 else 6

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
with psycopg.connect(u) as conn:
    rows = conn.execute("""
        select detail_id, payload from products
        where deleted_at is null and automation_result = true
          and (automation_images->>'completed') = 'true'
          and (automation_images->>'failed') in ('0', 'null')
        order by updated_at desc limit %s
    """, (LIMIT,)).fetchall()

    import re
    total_imgs = with_cn = 0
    for did, payload in rows:
        payload = payload or {}
        mains = [str(x) for x in (payload.get("imgUrls") or [])][:PER_ITEM]
        print(f"=== {did}  抽 {len(mains)} 张主图 ===")
        for url in mains:
            total_imgs += 1
            try:
                res = image_review_service.analyze_one(url)
                text = str(res.get("text") or "")
                cn = "".join(re.findall(r"[\u4e00-\u9fff]", text))
                if cn:
                    with_cn += 1
                    print(f"   [有中文 {len(cn)} 字] {''.join(cn[:20])}")
                else:
                    print(f"   [干净] {url[-42:]}")
            except Exception as exc:  # noqa: BLE001
                print(f"   [OCR失败] {type(exc).__name__}")
    print()
    print(f"抽检 {total_imgs} 张，其中 {with_cn} 张仍识别到中文")