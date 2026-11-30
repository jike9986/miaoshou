"""检查写进妙手的图片 URL 是否真的能访问。

## 为什么要查

妙手编辑页的产品描述里图片全是裂图 —— 说明我们写进 `notes` 的地址
拿不到。常见原因：
  · nginx 没把 `/tk-product-automation/products/` 暴露出去（只配了 auto-temp）；
  · 文件确实不在那个目录（promote 时改名或没搬）；
  · URL 里带了本地 `/api/v1/images/jobs/...` 前缀，外网够不到。
"""
import json
import os
import re
import sys
import warnings

import httpx
import psycopg

warnings.filterwarnings("ignore")

DID = sys.argv[1]
u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

with psycopg.connect(u) as conn:
    row = conn.execute("""
        select payload from products where detail_id=%s and deleted_at is null
    """, (DID,)).fetchone()
    if not row:
        print("没找到")
        sys.exit()
    payload = row[0] or {}

mains = [str(x) for x in (payload.get("imgUrls") or [])]
notes = str(payload.get("notes") or "")
details = re.findall(r"https?://[^\s\"'<>]+", notes)

print(f"主图 {len(mains)} 张，详情图 {len(details)} 张\n")

with httpx.Client(timeout=20, follow_redirects=True, verify=False) as c:
    for label, urls in (("主图", mains), ("详情图", details)):
        for i, url in enumerate(urls[:4], 1):
            try:
                r = c.head(url)
                code = r.status_code
                ctype = r.headers.get("content-type", "")
                size = r.headers.get("content-length", "?")
            except Exception as exc:  # noqa: BLE001
                code = f"{type(exc).__name__}"
                ctype = size = ""
            print("%s%d %-3s %-22s %8s  %s" % (
                label, i, code, ctype, size, url[-70:]))

print("\n=== notes HTML 片段 ===")
m = re.search(r"<img[^>]*>", notes)
if m:
    print(m.group(0)[:300])
else:
    print("(没有 <img> 标签)")
print("\nnotes 前 300 字:")
print(notes[:300])