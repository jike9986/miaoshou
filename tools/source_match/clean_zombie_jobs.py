"""清理永远排不上的僵尸图片任务（status=queued 但没人会跑）。

## 判定

`queued` 只表示「已建任务、还没提交」。真实提交由后台线程在几十秒内完成。
排队超过 2 小时还没动的，一定是线程死了/进程重启，永远不会被拉起
（启动恢复只看商品的 `automation_images.queued`，不看 image_jobs 行）。

实测最老的排了 17636 分钟（12 天）。

## 处理

改成 `failed` 并写明原因，**不重提**（重提要再扣一次费）。
商品层面的 `automation_images` 由调用方另外修正。
"""
import argparse
import os
import time
import warnings

import psycopg

warnings.filterwarnings("ignore")

STALE_MINUTES = 120


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    u = os.environ["AOHUANG_DATABASE_URL"].replace(
        "postgresql+psycopg://", "postgresql://")
    now = time.time()

    with psycopg.connect(u) as conn:
        rows = conn.execute("""
            select id, product_id, created_at, source_url
            from image_jobs where status = 'queued'
            order by created_at
        """).fetchall()

        stale = [r for r in rows if (now - float(r[2] or 0)) / 60 > STALE_MINUTES]
        print(f"queued 共 {len(rows)} 个，其中超过 {STALE_MINUTES} 分钟的 {len(stale)} 个\n")
        for jid, pid, created, url in stale:
            age = (now - float(created or 0)) / 60
            print("  %s pid=%-4s 排队 %.0f 分钟  %s" % (
                jid[:10], pid, age, str(url)[-42:]))
        if args.apply and stale:
            conn.execute("""
                update image_jobs
                   set status = 'failed',
                       message = '排队超时未提交（线程已中断），未产生费用'
                 where id = any(%s)
            """, ([r[0] for r in stale],))
            conn.commit()
            print(f"\n已清理 {len(stale)} 个")
        elif not args.apply:
            print(f"\n可清理 {len(stale)} 个（加 --apply 才改）")


if __name__ == "__main__":
    main()