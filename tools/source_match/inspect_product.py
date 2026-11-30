"""按标题片段找商品，列出详情图与图片任务，看哪些图没翻。"""
import os
import sys
import warnings

import psycopg

warnings.filterwarnings("ignore")

NEEDLE = sys.argv[1] if len(sys.argv) > 1 else "Kasut Panama"
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

with psycopg.connect(u) as conn:
    rows = conn.execute("""
        select id, detail_id, title, revision, draft_verified_revision,
               automation_images, payload
        from products
        where deleted_at is null and title ilike %s
        order by updated_at desc limit 3
    """, (f"%{NEEDLE}%",)).fetchall()

    if not rows:
        print("没找到")
        sys.exit()

    for pid, did, title, rev, ver, ai, payload in rows:
        ai = ai or {}
        print("=" * 78)
        print(f"productId={pid} detailId={did} rev={rev} ver={ver}")
        print(f"标题: {str(title)[:90]}")
        print(f"images: queued={ai.get('queued')} completed={ai.get('completed')} "
              f"failed={ai.get('failed')} req={ai.get('requested')} sub={ai.get('submitted')}")

        payload = payload or {}
        detail_imgs = payload.get("detailImages") or []
        main_imgs = payload.get("images") or []
        print(f"详情图 {len(detail_imgs)} 张, 主图 {len(main_imgs)} 张")

        jobs = conn.execute("""
            select source, source_url, status, message, filename
            from image_jobs where product_id=%s order by created_at
        """, (pid,)).fetchall()
        print(f"图片任务 {len(jobs)} 条:")
        for src, url, st, msg, fn in jobs:
            kind = "已译" if fn else "   "
            print("   %-7s %-10s %s %s" % (src, st, kind, str(url)[-58:]))

        # 详情图里哪些还是 auto-temp 原图（未替换成译文图）
        print("\n详情图 URL：")
        for i, u2 in enumerate(detail_imgs, 1):
            u2 = str(u2)
            mark = "原图" if "/auto-temp/" in u2 and "store-" in u2 else "译图"
            print("  %2d. [%s] %s" % (i, mark, u2[-70:]))