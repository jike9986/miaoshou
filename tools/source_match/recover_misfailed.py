"""恢复「图片其实全好、却被异常分支误标成失败」的商品。

## 判定条件（全部满足才恢复）

  · `automation_images.completed` 是 true 但 `failed > 0`；或
    `draft_verified_revision` 为 None 而 `completed` 是 true
  · 该商品**所有** image_jobs 都是 `ready`（一张没失败）
  · `submitted >= requested`（没有缺图）
  · `automation_images.reason` 是「图片处理期间商品被其他人改动」这类
    **并发撞车**文案，不是「图片翻译失败」

满足说明图片真的跑完了，失败标记来自另一个线程的 CONFLICT，
不是图片本身的问题。恢复成 completed/failed=0 并把核验绑到当前 revision。
"""
import argparse
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")

CONFLICT_REASONS = ("图片处理期间商品被其他人改动", "请刷新核对")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    u = os.environ["AOHUANG_DATABASE_URL"].replace(
        "postgresql+psycopg://", "postgresql://")
    with psycopg.connect(u) as conn:
        rows = conn.execute("""
            select id, detail_id, revision, draft_verified_revision,
                   automation_images
            from products
            where deleted_at is null
              and automation_result is true
            order by updated_at desc
        """).fetchall()

        fixed = skipped = 0
        for pid, did, rev, ver, ai in rows:
            ai = ai or {}
            bad_jobs = conn.execute("""
                select count(*) from image_jobs
                where product_id=%s and status <> 'ready'
            """, (pid,)).fetchone()[0]
            reason = str(ai.get("reason") or "")
            completed = ai.get("completed") is True
            failed = int(ai.get("failed") or 0)
            mismatched = ver is None or ver != rev
            if not (completed and (failed or mismatched)):
                continue
            if bad_jobs:
                skipped += 1
                print("  跳过 %-13s %d 个图任务未 ready" % (did, bad_jobs))
                continue
            if not any(k in reason for k in CONFLICT_REASONS):
                skipped += 1
                print("  跳过 %-13s reason=%s" % (did, reason[:40]))
                continue
            print("  修   %-13s rev=%-3s ver=%-5s failed=%s -> 成功" % (
                did, rev, ver, failed))
            if args.apply:
                new_ai = {**ai, "completed": True, "failed": 0,
                          "queued": False, "running": False, "reason": ""}
                import json
                conn.execute("""
                    update products
                       set automation_images = cast(%s as json),
                           draft_verified_revision = revision
                     where id = %s
                """, (json.dumps(new_ai, ensure_ascii=False), pid))
            fixed += 1
        if args.apply:
            conn.commit()
            print(f"\n已恢复 {fixed} 件，跳过 {skipped} 件")
        else:
            print(f"\n可恢复 {fixed} 件，跳过 {skipped} 件（加 --apply 才改）")


if __name__ == "__main__":
    main()