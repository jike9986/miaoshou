import json
import os
import warnings

import httpx

warnings.filterwarnings("ignore")

TOKEN = os.environ.get("AOHUANG_TEST_TOKEN", "script-4bfc132a7d57feaf966f20b1643c280f")
BASE = "https://aohuang888.com/miaoshou-platform/api/v1"

all_items = []
with httpx.Client(headers={"Authorization": f"Bearer {TOKEN}"}, timeout=300,
                  verify=False) as c:
    r = c.get(f"{BASE}/collect-box",
              params={"page": 1, "pageSize": 100, "accountId": "12", "refresh": True})
    print("HTTP", r.status_code)
    if r.status_code >= 400:
        print(r.text[:400])
        raise SystemExit(1)
    d = r.json()
    items = d.get("items") or []
    print("total=%s  第一页 %d 件" % (d.get("total"), len(items)))
    all_items = items
    for i, it in enumerate(items[:20], 1):
        print("  %2d %-13s %-10s %s" % (
            i, it.get("detailId"), it.get("shopId"),
            str(it.get("title") or "")[:34]))

with open("/tmp/box_items.json", "w", encoding="utf-8") as fh:
    json.dump([{"detailId": it.get("detailId"), "shopId": it.get("shopId")}
               for it in all_items], fh, ensure_ascii=False)
print("\n已存 /tmp/box_items.json  共", len(all_items), "件")