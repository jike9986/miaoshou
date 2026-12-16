import sys, json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from services import account_service, collect_box_service

db = SessionLocal()
try:
    acc = db.get(Account, 21)
    client = account_service.account_client(acc)

    print("=== 采集箱到底有什么（不筛状态，全量看）===")
    for status in ["all", "notPublish", "published"]:
        try:
            resp = client.collect_box_list(status=status, page_no=1, page_size=20)
        except Exception as e:
            print(f"  status={status}: 失败 {type(e).__name__}: {e}")
            continue
        data = resp.get("data") or {}
        raw = data.get("detailList") or []
        total = data.get("total") or data.get("totalCount") or "?"
        print(f"\n  status={status}: 返回 {len(raw)} 行, total={total}")
        for row in raw[:5]:
            print(f"    detail={row.get('detailId')} shop={row.get('shopId')} "
                  f"status={row.get('status')} 标题={str(row.get('title'))[:28]}")
        if raw:
            print(f"    字段: {[k for k in raw[0].keys()][:14]}")

    print("\n\n=== 用 shop_detail 直接查一个 detailId ===")
    for did in ['955', '952', '951']:
        try:
            r = client.shop_detail(did, "19435690")
            info = (r or {}).get("info") or {}
            imgs = info.get("imgUrls") or []
            print(f"  {did}: 找到, 图 {len(imgs)} 张")
            for u in imgs[:3]:
                print(f"      {str(u)[:90]}")
        except Exception as e:
            print(f"  {did}: {type(e).__name__} {str(e)[:80]}")
finally:
    db.close()