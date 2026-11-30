import os
import warnings

import httpx

warnings.filterwarnings("ignore")

TOKEN = os.environ.get("AOHUANG_TEST_TOKEN", "script-4bfc132a7d57feaf966f20b1643c280f")
BASE = "http://127.0.0.1:8813/api/v1"

with httpx.Client(headers={"Authorization": f"Bearer {TOKEN}"}, timeout=180) as c:
    r = c.get(f"{BASE}/collect-box", params={"page": 1, "pageSize": 200, "accountId": "12"})
    d = r.json()
    items = d.get("items") or []
    print("total=%s  返回 %d 件" % (d.get("total"), len(items)))
    for i, it in enumerate(items[:15], 1):
        print("  %2d %-13s %-10s %s" % (
            i, it.get("detailId"), it.get("shopId"),
            str(it.get("title") or "")[:34]))