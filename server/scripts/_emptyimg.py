import os, sys, json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from services import collect_box_service
from models.account import Account
from services import account_service

db = SessionLocal()
try:
    acc = db.get(Account, 12)
    client = account_service.account_client(acc)
    # 翻多页，找 imageUrl 为空的
    empties = []
    total = 0
    for page in range(1, 6):
        resp = client.collect_box_list(status="all", page_no=page, page_size=60)
        rows = collect_box_service.listing_rows(resp)
        total += len(rows)
        for r in rows:
            if not str(r.get("imageUrl") or ""):
                empties.append({
                    "detailId": r.get("detailId"),
                    "title": str(r.get("title") or "")[:40],
                    "editModel": r.get("editModel"),
                    "shopId": r.get("shopId"),
                    "status": r.get("status"),
                })
        if len(rows) < 60:
            break
    print(f"共扫描 {total} 行，imageUrl 为空 {len(empties)} 行")
    for e in empties[:15]:
        print(f"  detail={e['detailId']:<13} model={str(e['editModel']):<6} "
              f"shop={str(e['shopId']):<12} status={e['status']:<12} {e['title']}")

    # 对空的看原始行有什么
    if empties:
        print("\n=== 空图那行的原始字段 ===")
        resp = client.collect_box_list(status="all", page_no=1, page_size=60)
        raw = (resp.get("data") or {}).get("detailList") or []
        target = str(empties[0]["detailId"])
        for row in raw:
            if str(row.get("detailId")) == target:
                keys = [k for k in row.keys()]
                print("  全部字段:", keys)
                for k in keys:
                    v = str(row.get(k))
                    if len(v) > 100:
                        v = v[:100] + "..."
                    print(f"    {k} = {v}")
                break
finally:
    db.close()