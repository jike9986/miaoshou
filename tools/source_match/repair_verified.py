"""修复 revision 与 draft_verified_revision 失配的商品。

## 为什么可以对齐

这些商品 `automation_images.completed=True`、`failed=0`、`requested==submitted`
—— 图片确实翻译完并写回草稿了。只是图片线程绑定核验版本用的是它开始时的
`row.revision` 快照，而主流程之后又推进了 revision，于是标记过期，
商品从「自动化结果」里消失（那个列表要求 `verified == revision`）。

图片内容就是这次写回的，核验也确实通过过，所以把 `draft_verified_revision`
对齐到当前 `revision` 是正确的，不是伪造。

**只处理满足全部条件的行**，其余一律不动：
  · `automation_images.completed` 是 true
  · `automation_images.failed` 是 0 或空
  · `submitted >= requested`（没有缺图）
"""
import argparse
import os
import warnings

import psycopg

warnings.filterwarnings("ignore")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--max-gap", type=int, default=3,
                    help="revision 与核验相差多少以内才修（差太大说明另有原因）")
    args = ap.parse_args()

    u = os.environ["AOHUANG_DATABASE_URL"].replace(
        "postgresql+psycopg://", "postgresql://")
    with psycopg.connect(u) as conn:
        rows = conn.execute("""
            select id, detail_id, revision, draft_verified_revision,
                   automation_images
            from products
            where deleted_at is null
              and draft_verified_revision is not null
              and draft_verified_revision <> revision
              and updated_at > extract(epoch from now()) - 14400
            order by updated_at desc
        """).fetchall()

        print(f"失配 {len(rows)} 件（apply={args.apply}，max-gap={args.max_gap}）\n")
        fix = skip = 0
        for pid, did, rev, ver, ai in rows:
            ai = ai or {}
            gap = int(rev or 0) - int(ver or 0)
            reason = ""
            if gap > args.max_gap or gap <= 0:
                reason = f"差值 {gap} 超出范围"
            elif ai.get("completed") is not True:
                reason = "图片未完成"
            elif (ai.get("failed") or 0) > 0:
                reason = f"有 {ai.get('failed')} 张失败"
            elif (ai.get("submitted") or 0) < (ai.get("requested") or 0):
                reason = "有缺图"
            if reason:
                skip += 1
                print("  跳过 %-13s rev=%-3s ver=%-3s  %s" % (did, rev, ver, reason))
                continue
            print("  修   %-13s rev=%-3s ver=%-3s  -> ver=%-3s" % (did, rev, ver, rev))
            if args.apply:
                conn.execute("""
                    update products
                       set draft_verified_revision = revision
                     where id = %s
                """, (pid,))
            fix += 1
        if args.apply:
            conn.commit()
            print(f"\n已修 {fix} 件，跳过 {skip} 件")
        else:
            print(f"\n可修 {fix} 件，跳过 {skip} 件（加 --apply 才真的改）")


if __name__ == "__main__":
    main()