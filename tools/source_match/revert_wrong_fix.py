"""撤回误修：把「0 张图任务却标成 failed=0」的商品恢复。

`fix_image_state.py` 对 `3533608868` / `3533608378` 误判了 ——
它们 image_jobs 一条都没有，实际是图片根本没提交过，不该算成功。
这里把这类商品的 failed 恢复成 1 并清掉 completed。
"""
import argparse
import json
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")

TARGETS = ("3533608868", "3533608378")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    u = os.environ["AOHUANG_DATABASE_URL"].replace(
        "postgresql+psycopg://", "postgresql://")
    with psycopg.connect(u) as conn:
        for did in TARGETS:
            row = conn.execute("""
                select id, automation_images from products
                where detail_id=%s and deleted_at is null
            """, (did,)).fetchone()
            if not row:
                print("  没有", did)
                continue
            pid, ai = row[0], (row[1] or {})
            n_jobs = conn.execute(
                "select count(*) from image_jobs where product_id=%s", (pid,)).fetchone()[0]
            print("  %-13s 图任务 %d 个, 当前 failed=%s completed=%s" % (
                did, n_jobs, ai.get("failed"), ai.get("completed")))
            if n_jobs == 0:
                new_ai = {**ai, "completed": False, "failed": 1,
                          "queued": False, "running": False,
                          "reason": "图片未提交（无任务记录），需重新处理"}
                print("      -> 恢复成 failed=1, completed=False")
                if args.apply:
                    conn.execute("""
                        update products
                           set automation_images = cast(%s as json),
                               draft_verified_revision = null
                         where id = %s
                    """, (json.dumps(new_ai, ensure_ascii=False), pid))
        if args.apply:
            conn.commit()
            print("\n已恢复")


if __name__ == "__main__":
    main()