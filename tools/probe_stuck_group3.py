"""从历史日志重建「第 3 组卡在 created=0」的现场。

## 两个卡住的批次

    clm_5cc27deca106  acc=3 蒋新宇  shop=18749000  idx=200/267  created=0
    clm_e1bbf49a9142  acc=8 奚佳玥  shop=19974446  idx=200/480  created=0

**共同点：都是 offset=200，即第 3 组。前两组都成功复制了。**
同样账号、同样公共箱、同样代码 —— 第 1、2 组能过，第 3 组卡住。

## 要找什么

第 3 组开始后，`collect_carriers` 会：
  1. `common_box_list` 取第一条 success 当模板
  2. `_collect_box_snapshot(client, page_size=200)` 取采集箱快照
  3. `claim_common_to_platform` 逐件复制

第 2 步是关键嫌疑：page_size=200，而前两组已经复制了 200 条草稿。
如果采集箱里已经有 200+ 条，这一页就**装不下新草稿**，或者
`before_ids` 里混进了旧 ID，导致回执校验 `returned_ids[0] in before_ids`
把每次复制都判成「回执无效」→ 排尾重试 → 3 轮 × 退避 = 卡死。
"""
from __future__ import annotations

import re
import sys
from datetime import datetime

LOG = "/var/lib/miaoshou-listing-v2/logs/server.log"

# 两个批次的卡住时间窗
WINDOWS = [
    ("蒋新宇 acc=3 shop=18749000", "18749000",
     datetime(2026, 12, 1, 11, 13, 20), datetime(2026, 12, 1, 11, 33, 0)),
    ("奚佳玥 acc=8 shop=19974446", "19974446",
     datetime(2026, 12, 1, 11, 48, 21), datetime(2026, 12, 1, 12, 5, 0)),
]

line_re = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (\w+) \[([^\]]+)\] (.*)$")


def classify(msg: str) -> str | None:
    if "claim_to_shop" in msg:
        return "bind"
    if "claimed" in msg:
        return "COPY(claimed)"
    if "get_shop_collect_item_info" in msg:
        return "read"
    if "save_shop_collect_item_info" in msg:
        return "save"
    if "search_collect_box_detail_list" in msg:
        return "SNAPSHOT(采集箱列表)"
    if "get_common_collect_box_list" in msg:
        return "commonList"
    if "edit_common_collect_box_detail" in msg:
        return "editSrc"
    if "回执" in msg or "重复商品 ID" in msg or "复制结果未确认" in msg:
        return "!!RECEIPT"
    if "整批" in msg and "绑定" in msg:
        return "bound"
    if "载体" in msg and ("失败" in msg or "中断" in msg):
        return "!!CARRIER-ERR"
    return None


def main() -> None:
    hits: dict[str, list[tuple[datetime, str, str]]] = {w[0]: [] for w in WINDOWS}
    with open(LOG, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = line_re.match(line)
            if not m:
                continue
            try:
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            msg = m.group(4)
            kind = classify(msg)
            if kind is None:
                continue
            for label, shop, lo, hi in WINDOWS:
                if lo <= ts <= hi and shop in line:
                    hits[label].append((ts, kind, msg[:150]))

    for label, _, lo, hi in WINDOWS:
        rows = hits[label]
        print(f"\n=== {label}  [{lo:%H:%M:%S} – {hi:%H:%M:%S}] ===")
        if not rows:
            print("  该窗口内没有匹配到店铺号的行（日志可能不含 shopId）")
            continue
        from collections import Counter
        print("  动作计数:", dict(Counter(k for _, k, _ in rows)))
        for ts, kind, msg in rows[:25]:
            print(f"  {ts:%H:%M:%S} [{kind:20}] {msg[:110]}")
        if len(rows) > 25:
            print(f"  ... 共 {len(rows)} 行")


if __name__ == "__main__":
    main()
