"""多店铺账号为什么卡住、单店铺能上。

## 负责人反馈（2026-12-01）

> 我这几个采集到多个店铺的账号里面为什么一直卡住，单店铺就能上

## 要区分三种「卡住」

1. 载体绑定失败：妙手报「店铺ID【xxx】未设置为预发布店铺」
   （日志里 0 次，暂时排除）
2. 读载体拿不到 ossMd5：`_carrier_snapshot` 先 shop 维度后 site 维度都失败
3. 写入被拒：save_shop_collect_item_info 返回业务错误

这个脚本按账号统计店铺数 + 近期该账号的载体/写入失败原因。
"""
from __future__ import annotations

import json
import os
from collections import Counter, defaultdict

import psycopg

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

with psycopg.connect(u) as c:
    print("=== 各账号的店铺数与近期批次结果 ===")
    rows = c.execute("""
        select a.id, a.name, a.shops,
               (select count(*) from batches b
                 where b.account_id = a.id
                   and b.settings->>'kind' = 'warehouse_claim') as claims
        from accounts a order by a.id
    """).fetchall()

    multi = []
    for aid, name, shops, claims in rows:
        try:
            shop_list = json.loads(shops) if isinstance(shops, str) else (shops or [])
            n = len(shop_list) if isinstance(shop_list, list) else 0
        except Exception:
            n = 0
        if n >= 2:
            multi.append((aid, name, n, claims))
            print(f"  acc={aid:3} {str(name or '')[:14]:14} 店铺数={n:<3} 认领批次={claims}")

    print(f"\n多店铺账号共 {len(multi)} 个")

    print("\n=== 多店铺账号的认领批次明细（最近各 3 条）===")
    for aid, name, n, _ in multi:
        print(f"\n  --- acc={aid} {str(name or '')[:14]} ({n} 店铺) ---")
        bs = c.execute("""
            select id, status, shop_id, current_index,
                   jsonb_array_length(detail_ids::jsonb) as tot,
                   created_at, updated_at, errors
            from batches
            where account_id = %s and settings->>'kind' = 'warehouse_claim'
            order by created_at desc limit 3
        """, (aid,)).fetchall()
        for b in bs:
            print(f"    {b[0]} {b[1]:8} shop={b[2]} idx={b[3]}/{b[4]}")
            if b[7]:
                print(f"      errors={str(b[7])[:160]}")

        # 失败件原因
        reasons = c.execute("""
            select bi.message, count(*) from batch_items bi
            join batches b on b.id = bi.batch_id
            where b.account_id = %s and bi.status = 'failed'
            group by 1 order by 2 desc limit 5
        """, (aid,)).fetchall()
        if reasons:
            print("      失败原因 TOP:")
            for msg, cnt in reasons:
                print(f"        {cnt:3}x {str(msg)[:120]}")

    print("\n=== 全库失败原因 TOP 12（分不出账号也算）===")
    for msg, cnt in c.execute("""
        select message, count(*) from batch_items
        where status = 'failed' and coalesce(message, '') <> ''
        group by 1 order by 2 desc limit 12
    """).fetchall():
        print(f"  {cnt:4}x {str(msg)[:130]}")
