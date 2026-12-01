"""`created=0` 到底意味着什么 —— 从数据库与日志交叉验证。

## 我前面两个判断都错了

1. 「该账号公共箱没有可复用商品」→ 实测三个账号都有 19~20 条 success
2. 「卡死十几分钟没动静」→ 实测这期间发了 542 / 1506 次上游请求

## 真正要看的是

`created` 字段只在 `carrier_created` 事件里赋值，而该事件由
`collect_carriers` 的 `on_carrier` 回调触发。如果第 3 组进来时
`progress` 被重置成 `created: 0`，但**这一组还没建出第一个草稿**，
那么 `created=0` 就是「刚开始」的正常值，不是卡住。

判定方法：看 `updated_at` 是否在推进 + 该批次窗口内的 httpx 请求数。
请求在发 = 在干活；请求停了 = 真卡住。
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta

import psycopg

LOG = "/var/lib/miaoshou-listing-v2/logs/server.log"
line_re = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \w+ \[httpx\]")

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

# 观测点：(批次, 观测时刻, 当时 DBA 里看到的 created)
SAMPLES = [
    ("clm_5cc27deca106", "acc=3 蒋新宇", datetime(2026, 12, 1, 11, 11, 0), "11:13:20→11:33"),
    ("clm_e1bbf49a9142", "acc=8 奚佳玥", datetime(2026, 12, 1, 11, 48, 0), "11:48:21→11:57"),
]


def http_times(lo: datetime, hi: datetime) -> list[datetime]:
    out: list[datetime] = []
    with open(LOG, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = line_re.match(line)
            if not m:
                continue
            try:
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if lo <= ts <= hi:
                out.append(ts)
    return out


with psycopg.connect(u) as c:
    print("=== 两个「卡住」批次的完整生命周期 ===\n")
    for bid, label, obs, known in SAMPLES:
        r = c.execute("""
            select status, current_index, created_at, updated_at, finished_at,
                   jsonb_array_length(detail_ids::jsonb),
                   settings->'progress'
            from batches where id=%s""", (bid,)).fetchone()
        if not r:
            print(f"{bid} 不存在")
            continue
        status, idx, created_at, updated_at, finished_at, tot, prog = r
        print(f"--- {label}  {bid} ---")
        print(f"    status={status}  idx={idx}/{tot}")
        print(f"    created_at={datetime.fromtimestamp(created_at):%H:%M:%S}"
              f"  updated_at={datetime.fromtimestamp(updated_at):%H:%M:%S}"
              f"  finished_at={datetime.fromtimestamp(finished_at):%H:%M:%S}"
              if finished_at else
              f"    created_at={datetime.fromtimestamp(created_at):%H:%M:%S}"
              f"  updated_at={datetime.fromtimestamp(updated_at):%H:%M:%S}")
        span = (updated_at or created_at) - created_at
        print(f"    总耗时 {span / 60:.1f} 分钟")
        p = prog or {}
        print(f"    最终 progress: stage={p.get('stage')} created={p.get('created')} "
              f"processed={p.get('processed')} verified={p.get('verified')}")

        # 观测窗口内的 httpx 请求节奏：每 60 秒一桶
        obs_lo, obs_hi = obs, obs + timedelta(minutes=12)
        times = http_times(obs_lo, obs_hi)
        print(f"    观测窗 {obs_lo:%H:%M:%S}–{obs_hi:%H:%M:%S}: "
              f"{len(times)} 次上游请求")
        if times:
            buckets: dict[str, int] = {}
            for t in times:
                buckets[f"{t:%H:%M}"] = buckets.get(f"{t:%H:%M}", 0) + 1
            print(f"    每分钟请求数: {buckets}")

        rows = c.execute("""select status, count(*) from batch_items
                            where batch_id=%s group by 1""", (bid,)).fetchall()
        print(f"    items: {dict(rows)}")
        print()
