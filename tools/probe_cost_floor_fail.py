"""验证：抬价到成本线为什么在这 45 件上没生效。

## 现场（2026-12-01）

    acc=16 李小芳（2 店铺，PHP 菲律宾站）
    45x  产品设置的本地展示价18.71PHP，无法覆盖产品基础成本
         (跨境物流运费+关税+增值税)：225.50PHP，售卖可能导致亏损

## 假设

`_raise_price_to_reported_floor` 逐 SKU 循环，关键三行：

    purchase = sku.get("originPrice")
    if purchase in (None, ""):
        continue                      # ← 没有人民币拿货价就整件跳过

    if rate is not None and rate > 0:
        target = quoted_cny / rate    # ← 依赖站点汇率
    else:
        target = current * (quoted_cny / purchase_d)

如果 `originPrice` 缺失，或者 PHP 站点汇率拿不到（`_claim_site_rate` 返回
None 且 purchase 也算不出来），抬价就静默失效，于是妙手每次都拒。

## 方法

读那两个批次里失败件的 payload 快照（存在 batch.settings.request.items），
统计 originPrice / price / site / 币种 的缺失情况。
"""
from __future__ import annotations

import json
import os
from collections import Counter

import psycopg

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

with psycopg.connect(u) as c:
    print("=== PHP 站失败件所在的批次 ===")
    rows = c.execute("""
        select distinct b.id, b.account_id, b.shop_id, b.status,
               jsonb_array_length(b.detail_ids::jsonb) as tot
        from batches b
        join batch_items bi on bi.batch_id = b.id
        where bi.status = 'failed'
          and bi.message like '%无法覆盖产品基础成本%'
        order by b.id
    """).fetchall()
    for r in rows:
        print(f"  {r[0]} acc={r[1]} shop={r[2]} {r[3]} {r[4]} 件")

    if not rows:
        print("  没有找到，改看 settings.request.items 的 site 分布")
    else:
        bid = rows[0][0]
        print(f"\n=== 批次 {bid} 的 payload 检查 ===")
        s = c.execute("select settings from batches where id=%s", (bid,)).fetchone()[0]
        if isinstance(s, str):
            s = json.loads(s)
        items = ((s or {}).get("request") or {}).get("items") or []
        print(f"  items 数 = {len(items)}")
        if items:
            print(f"  首件 keys = {sorted(items[0].keys())[:20]}")
            print(f"  site 分布 = {dict(Counter(str(i.get('site')) for i in items))}")
            print(f"  币种分布 = {dict(Counter(str(i.get('priceCurrency')) for i in items))}")

            miss_origin = 0
            miss_price = 0
            sku_total = 0
            for it in items:
                if it.get("originPrice") in (None, ""):
                    miss_origin += 1
                if it.get("price") in (None, ""):
                    miss_price += 1
                sku_map = it.get("skuMap") or {}
                if isinstance(sku_map, dict):
                    for sku in sku_map.values():
                        if isinstance(sku, dict):
                            sku_total += 1
            print(f"  缺 originPrice 的件 = {miss_origin} / {len(items)}")
            print(f"  缺 price 的件       = {miss_price} / {len(items)}")
            print(f"  skuMap 总 SKU 数    = {sku_total}")

            # 抽一件看 sku 内部字段
            for it in items[:1]:
                sku_map = it.get("skuMap") or {}
                print(f"\n  样本件 title={str(it.get('title'))[:30]}")
                print(f"    site={it.get('site')} currency={it.get('priceCurrency')} "
                      f"price={it.get('price')} originPrice={it.get('originPrice')}")
                for k, sku in list(sku_map.items())[:3]:
                    if isinstance(sku, dict):
                        print(f"    sku[{k}] keys={sorted(sku.keys())}")
                        print(f"      price={sku.get('price')} "
                              f"originPrice={sku.get('originPrice')}")

    print("\n=== 站点汇率表 _claim_site_rate ===")
    try:
        from services.carrier_service import _claim_site_rate
        for site in ("MY", "PH", "TH", "VN", "SG", "ID"):
            try:
                print(f"  {site}: rate={_claim_site_rate(site)}")
            except Exception as exc:  # noqa: BLE001
                print(f"  {site}: 取汇率失败 {exc}")
    except Exception as exc:  # noqa: BLE001
        print(f"  导入失败：{exc}")
