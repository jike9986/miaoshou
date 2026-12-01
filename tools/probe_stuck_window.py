"""看卡住窗口内的全部日志（不限店铺号）。

奚佳玥那批：11:48:21 最后一次「绑定」→ 11:57:49 恢复，中间 568 秒全空。
蒋新宇那批：11:13:20 之后到 11:33 只有 1 条。

要回答：这 568 秒里进程在干什么？有没有发出上游请求？
"""
from __future__ import annotations

import re
import sys
from collections import Counter
from datetime import datetime

LOG = "/var/lib/miaoshou-listing-v2/logs/server.log"

line_re = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (\w+) \[([^\]]+)\] (.*)$")
http_re = re.compile(r"open/v1/product/(\S+?) ")

WINDOWS = [
    ("奚佳玥 acc=8", datetime(2026, 12, 1, 11, 48, 21), datetime(2026, 12, 1, 11, 57, 50)),
    ("蒋新宇 acc=3", datetime(2026, 12, 1, 11, 13, 20), datetime(2026, 12, 1, 11, 33, 0)),
]


def main() -> None:
    buckets: dict[str, list[tuple[datetime, str, str, str]]] = {w[0]: [] for w in WINDOWS}
    with open(LOG, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = line_re.match(line)
            if not m:
                continue
            try:
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            level, logger, msg = m.group(2), m.group(3), m.group(4)
            for label, lo, hi in WINDOWS:
                if lo <= ts <= hi:
                    buckets[label].append((ts, level, logger, msg))
                    break

    for label, lo, hi in WINDOWS:
        rows = buckets[label]
        print(f"\n{'=' * 70}\n=== {label}  {lo:%H:%M:%S} – {hi:%H:%M:%S} ===")
        print(f"  窗口内日志共 {len(rows)} 行")
        if not rows:
            print("  !! 完全空白 —— 说明这期间没有任何日志输出")
            continue

        loggers = Counter(r[2] for r in rows)
        print(f"  logger 分布: {dict(loggers)}")

        http = [r for r in rows if r[2] == "httpx"]
        print(f"  httpx 请求 {len(http)} 次")
        if http:
            paths = Counter()
            for _, _, _, msg in http:
                mm = http_re.search(msg)
                paths[mm.group(1).rsplit("/", 1)[-1] if mm else "?"] += 1
            print(f"    路径分布: {dict(paths)}")
            # 请求间隔
            times = sorted(r[0] for r in http)
            gaps = [(times[i + 1] - times[i]).total_seconds() for i in range(len(times) - 1)]
            if gaps:
                gaps.sort()
                print(f"    间隔: 中位 {gaps[len(gaps) // 2]:.1f}s  最大 {gaps[-1]:.1f}s")
            print(f"    首 {times[0]:%H:%M:%S}  末 {times[-1]:%H:%M:%S}")

        non_http = [r for r in rows if r[2] != "httpx"]
        print(f"  非 httpx {len(non_http)} 行，前 30 条：")
        for ts, level, logger, msg in non_http[:30]:
            print(f"    {ts:%H:%M:%S} {level:7} [{logger}] {msg[:110]}")


if __name__ == "__main__":
    main()
