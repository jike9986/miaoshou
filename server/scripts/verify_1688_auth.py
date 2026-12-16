import sys
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from services import account_service
from services.miaoshou import MiaoshouError

URL = "http://detail.1688.com/offer/1087463188241.html"

db = SessionLocal()
try:
    acc = db.get(Account, 34)
    print(f"账号: {acc.id} {acc.name}")
    client = account_service.account_client(acc)

    print("")
    print("=== 直接调 fetch_items（采集到公共箱）===")
    try:
        r = client.fetch_items([URL])
        print(f"  成功: {str(r)[:300]}")
    except MiaoshouError as exc:
        print(f"  MiaoshouError: {exc}")
        print(f"    kind={getattr(exc,'kind',None)} code={getattr(exc,'code',None)}")

    print("")
    print("=== 试公共箱列表（看有没有可复用的载体）===")
    try:
        box = client.common_box_list(page_no=1, page_size=5)
        rows = (box.get("data") or {}).get("detailList") or []
        print(f"  公共箱 {len(rows)} 行")
        for row in rows[:3]:
            print(f"    commonId={row.get('commonCollectBoxDetailId')} "
                  f"标题={str(row.get('title'))[:30]}")
    except MiaoshouError as exc:
        print(f"  失败: {exc}")

    print("")
    print("=== 试采集箱列表 ===")
    try:
        cb = client.collect_box_list(status="all", page_no=1, page_size=5)
        rows = (cb.get("data") or {}).get("detailList") or []
        print(f"  采集箱 {len(rows)} 行")
    except MiaoshouError as exc:
        print(f"  失败: {exc}")
finally:
    db.close()