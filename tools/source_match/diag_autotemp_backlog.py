"""盘点本地库里还指着 auto-temp 的商品（入库后没补推的那批）。

只读：不连妙手、不改库。
判定口径：
  · payload / images / detail_images / sku_properties 里出现 /auto-temp/ 地址；
  · 商品已入库（automation_result=False 或 status != ready）。
输出汇总 + 前 N 条明细，写成 /tmp/autotemp_backlog.json 给补推脚本用。
"""
import json
import os
import re
import sys

import psycopg

AUTO_TEMP = re.compile(r"/auto-temp/[^\s\"'<>\\]+")

url = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

with psycopg.connect(url) as conn:
    rows = conn.execute("""
        select id, detail_id, shop_id, account_id, status, automation_result,
               claimed, title, payload, images, detail_images, sku_properties
        from products
        where deleted_at is null
    """).fetchall()

items = []
total_refs = 0
for (pid, detail_id, shop_id, account_id, status, automation_result,
     claimed, title, payload, images, detail_images, sku_props) in rows:
    blob = json.dumps({
        "payload": payload, "images": images,
        "detail_images": detail_images, "sku_properties": sku_props,
    }, ensure_ascii=False)
    hits = AUTO_TEMP.findall(blob)
    if not hits:
        continue
    total_refs += len(hits)
    items.append({
        "productId": pid,
        "detailId": str(detail_id),
        "shopId": str(shop_id),
        "accountId": account_id,
        "status": status,
        "automationResult": bool(automation_result),
        "claimed": bool(claimed),
        "title": (title or "")[:40],
        "autoTempRefs": len(hits),
        "samples": sorted(set(hits))[:3],
    })

items.sort(key=lambda x: -x["autoTempRefs"])

print(f"商品总数 {len(rows)}；仍含 auto-temp 地址的商品 {len(items)} 件，"
      f"地址引用 {total_refs} 处")
if items:
    print("\n按状态分布：")
    dist = {}
    for it in items:
        key = f"status={it['status']} automationResult={it['automationResult']} claimed={it['claimed']}"
        dist[key] = dist.get(key, 0) + 1
    for key, n in sorted(dist.items(), key=lambda kv: -kv[1]):
        print(f"  {key}: {n}")
    print("\n前 10 条：")
    for it in items[:10]:
        print(f"  {it['detailId']} shop={it['shopId']} refs={it['autoTempRefs']} "
              f"status={it['status']} {it['title']}")
        for s in it["samples"]:
            print(f"      {s}")

out = "/tmp/autotemp_backlog.json"
with open(out, "w", encoding="utf-8") as fh:
    json.dump(items, fh, ensure_ascii=False, indent=1)
print(f"\n明细已写 {out}")
