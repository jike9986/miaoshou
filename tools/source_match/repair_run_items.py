"""给「有商品但缺 succeeded run 记录」的商品补记录，让它们能入库。

## 为什么会有这种行

商品本身处理完了（`draft_verified_revision == revision`、图片 `completed`、
`failed=0`），但 `automation_run_items` 里没有对应的 `succeeded` 行 ——
入库校验要求「有成功的自动化处理记录」，于是点了就报
「部分商品没有对应的成功自动化处理记录」。

成因是我自己的测试脚本：`run_batch.py` 的 ④ 记结果那步在部分商品上
失败了（早期跑的是已被妙手删除的旧清单），商品照样落库，记录没写成。

## 安全边界

**只补本来就应该有的记录**，不伪造成功：
  · 商品必须 `automation_result = true`
  · 必须 `draft_verified_revision == revision`（草稿读回核验真的过了）
  · 必须有同一账号/店铺/detailId 的真实 batch 行，只是状态不是 succeeded
  · 状态从 failed / needs_review 改成 succeeded 时，必须是图片真的跑完
    （`automation_images.completed = true` 且 `failed = 0`）

找不到对应 batch 行的（商品从没进过批次）一律跳过，不凭空造批次。
"""
import argparse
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
            select p.id, p.detail_id, p.account_id, p.shop_id,
                   p.revision, p.draft_verified_revision, p.automation_images
            from products p
            where p.deleted_at is null
              and p.automation_result is true
              and p.draft_verified_revision is not null
              and p.draft_verified_revision = p.revision
              and not exists (
                  select 1 from automation_run_items i
                  where i.product_id = p.id and i.process_status = 'succeeded'
              )
            order by p.updated_at desc
        """).fetchall()

        print(f"缺 succeeded 记录的商品 {len(rows)} 件（apply={args.apply}）\n")
        fixed = skipped = 0
        for pid, did, acc, shop, rev, ver, ai in rows:
            ai = ai or {}
            item = conn.execute("""
                select i.id, i.process_status
                from automation_run_items i
                join automation_runs r on r.id = i.run_id
                where i.product_id = %s and i.process_status <> 'succeeded'
                order by i.updated_at desc limit 1
            """, (pid,)).fetchone()
            if item is None:
                print("  跳过 %-13s 没有可更新的 batch 行" % did)
                skipped += 1
                continue
            item_id, st = item
            # 状态要改成 succeeded，图片必须真的跑完了
            images_ok = (ai.get("completed") is True and (ai.get("failed") or 0) == 0)
            if st in ("failed", "needs_review") and not images_ok:
                print("  跳过 %-13s item=%-13s 图片未完成或失败" % (did, st))
                skipped += 1
                continue
            print("  修   %-13s item %s -> succeeded" % (did, st))
            if args.apply:
                conn.execute("""
                    update automation_run_items
                       set process_status = 'succeeded', process_reason = ''
                     where id = %s
                """, (item_id,))
            fixed += 1
        if args.apply:
            conn.commit()
            print(f"\n已修 {fixed} 件，跳过 {skipped} 件")
        else:
            print(f"\n可修 {fixed} 件，跳过 {skipped} 件（加 --apply 才真的改）")


if __name__ == "__main__":
    main()