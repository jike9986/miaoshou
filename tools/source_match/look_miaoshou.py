"""直接看妙手草稿里的图片地址，并逐个验证能不能打开。

这是「看妙手」而不是「看本地库」：取的是上游 `shop_detail` 返回的真实
`notes` 与 `imgUrls`，把里面的每个图片 URL 拿去请求，看妙手拿到的是什么。
"""
import json
import re
import sys
import warnings

import httpx

warnings.filterwarnings("ignore")

from db.session import SessionLocal  # noqa: E402
from models import Account, Product  # noqa: E402
from services import account_service, product_service  # noqa: E402

LIMIT = int(sys.argv[1]) if len(sys.argv) > 1 else 6
ids = [x["detailId"] for x in json.load(open("/tmp/box_items.json"))][:LIMIT]

db = SessionLocal()
try:
    with httpx.Client(timeout=20, verify=False, follow_redirects=True) as c:
        for did in ids:
            p = (db.query(Product)
                 .filter(Product.detail_id == did, Product.deleted_at.is_(None))
                 .one_or_none())
            if p is None:
                print(f"{did} 本地没有")
                continue
            account = db.get(Account, p.account_id)
            client = account_service.account_client(account)
            try:
                info = product_service.detail_block(
                    client.shop_detail(did, p.shop_id))["info"]
            except Exception as exc:  # noqa: BLE001
                print(f"{did} 取妙手失败：{type(exc).__name__} {str(exc)[:50]}")
                client.close()
                continue
            client.close()

            notes = str(info.get("notes") or info.get("description") or "")
            mains = [str(x) for x in (info.get("imgUrls") or [])]
            urls = mains + re.findall(r"https?://[^\s\"'<>]+", notes)

            print(f"=== {did} ===")
            print(f"  妙手主图 {len(mains)} 张, 描述里 {len(re.findall(r'<img', notes))} 个 <img>")
            seen = set()
            bad = 0
            for u in urls:
                if u in seen:
                    continue
                seen.add(u)
                try:
                    r = c.get(u)
                    code = r.status_code
                    size = len(r.content)
                    head = r.content[:3]
                    is_img = head == b"\xff\xd8\xff" or r.content[:4] == b"RIFF"
                except Exception as exc:  # noqa: BLE001
                    code, size, is_img = type(exc).__name__, 0, False
                flag = "OK" if (code == 200 and is_img and size > 3000) else "坏!"
                if flag == "坏!":
                    bad += 1
                print(f"    {flag} {code} {size:>8}B {u[-62:]}")
            print(f"  -> 坏图 {bad} / {len(seen)}")
            print()
finally:
    db.close()