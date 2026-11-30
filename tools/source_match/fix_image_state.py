"""把「图片其实全 ready、只是被并发/超时误标成 failed」的商品状态修正。"""
import argparse
import json
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    u = os.environ["AOHUANG_DATABASE_URL"].replace(
        "postgresql+psycopg://", "postgresql://")
    with psycopg.connect(u) as conn:
        rows = conn.execute("""
            select id, detail_id, automation_images
            from products
            where deleted_at is null and automation_result = true
        """).fetchall()

        fixed = skipped = 0
        for pid, did, ai in rows:
            ai = ai or {}
            if ai.get("completed") is not True:
                continue
            bad = conn.execute("""
                select count(*) from image_jobs
                where product_id=%s and status not in ('ready')
            """, (pid,)).fetchone()[0]
            if bad:
                skipped += 1
                continue
            need = (int(ai.get("failed") or 0) > 0)
            if not need:
                continue
            print("  修 %-13s failed=%s -> 0（%d 张全部 ready）" % (
                did, ai.get("failed"),
                conn.execute("select count(*) from image_jobs where product_id=%s",
                             (pid,)).fetchone()[0]))
            if args.apply:
                new_ai = {**ai, "completed": True, "failed": 0,
                          "queued": False, "running": False, "reason": ""}
                conn.execute("""
                    update products set automation_images = cast(%s as json)
                     where id = %s
                """, (json.dumps(new_ai, ensure_ascii=False), pid))
            fixed += 1
        if args.apply:
            conn.commit()
            print(f"\n已修 {fixed} 件，跳过 {skipped} 件")
        else:
            print(f"\n可修 {fixed} 件（加 --apply 才改）")


if __name__ == "__main__":
    main()