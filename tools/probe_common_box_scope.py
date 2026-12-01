"""验证：妙手「公共采集箱」是按账号隔离，还是所有账号共享同一个。

## 为什么查这个（2026-12-01）

我之前把「两个批次卡在 created=0」归因为「该账号公共箱里没有
status=success 的可复用商品，只能走链接池现采」。负责人当场质疑：

> 公共箱里没有现成可复用商品不是所有账号用同一个公共箱吗

这个质疑是对的必须先验证再下结论 —— 如果公共箱是所有账号共享的，
那「某个账号的公共箱里没有可复用商品」就不可能是卡住的原因。

## 判定方法

`common_box_list` 走的是 per-appKey 的 MiaoshouClient。分别用几个不同
账号的凭据调同一个接口：
  · 返回内容不同  → 按账号隔离（我原来的说法成立）
  · 返回内容相同  → 全局共享（我原来的说法错了）

只调用只读的列表接口，不改任何数据；走 pace=True，不绕过节流。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, "/opt/miaoshou-listing-v2/server")

from db.session import SessionLocal            # noqa: E402
from models.account import Account             # noqa: E402
from services import account_service           # noqa: E402

TARGET_NAMES = ("蒋新宇", "赖彩红", "奚佳玥")


def summarize(listing: dict) -> tuple[int, list[str]]:
    rows = (listing.get("data") or {}).get("detailList") or []
    statuses = [f"{r.get('commonCollectBoxDetailId')}:{r.get('status')}" for r in rows
                if isinstance(r, dict)]
    return len(rows), statuses


def main() -> None:
    db = SessionLocal()
    try:
        accounts = db.query(Account).all()
        picked = []
        for acc in accounts:
            name = str(acc.name or "")
            if any(t in name for t in TARGET_NAMES):
                picked.append(acc)
        # 再加两个对照账号
        others = [a for a in accounts if a not in picked][:2]
        all_acc = picked + others

        print(f"共 {len(accounts)} 个账号；本次探查 {len(all_acc)} 个：\n")

        fingerprints: dict[str, str] = {}
        for acc in all_acc:
            label = f"acc={acc.id} {str(acc.name or '')[:10]}"
            client = None
            try:
                # 走正规工厂：app_secret_enc 是加密存储的，直接读会拿到密文
                _, client = account_service.client_for(db, acc.id)
                listing = client.common_box_list(page_no=1, page_size=20)
                count, statuses = summarize(listing)
                fp = "|".join(statuses)
                fingerprints[label] = fp
                ok = sum(1 for s in statuses if s.split(":")[-1].lower()
                         in {"success", "collectsuccess"})
                print(f"{label:22} 行数={count:<3} 其中 success={ok:<3} "
                      f"指纹={hash(fp) & 0xffff:04x}")
                if statuses:
                    print(f"{'':22} 明细={statuses[:6]}")
            except Exception as exc:  # noqa: BLE001
                print(f"{label:22} 列表失败：{str(exc)[:110]}")
            finally:
                if client is not None:
                    client.close()

        print("\n=== 判定 ===")
        unique = set(fingerprints.values())
        if len(fingerprints) < 2:
            print("样本不足，无法判定")
        elif len(unique) == 1:
            print("所有账号返回**完全相同** → 公共箱是全局共享的")
        elif len(unique) == len(fingerprints):
            print("每个账号返回都不一样 → 公共箱按账号隔离")
        else:
            print(f"{len(fingerprints)} 个账号出现 {len(unique)} 种内容 "
                  f"→ 部分重叠（可能有共享的公共池 + 各自的部分）")
    finally:
        db.close()


if __name__ == "__main__":
    main()
