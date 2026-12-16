import os, sys, json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from services import collect_box_service, account_service

db = SessionLocal()
try:
    # 找账号 12（截图里的 黄映明 是 op=64，账号 12）
    from models.account import Account
    acc = db.get(Account, 12)
    print(f"账号: {acc.id} {acc.name}")
    client = account_service.account_client(acc)
    resp = client.collect_box_list(status="all", page_no=1, page_size=20)
    rows = collect_box_service.listing_rows(resp)
    print(f"拉到 {len(rows)} 行\n")
    empty = 0
    for r in rows[:20]:
        img = str(r.get("imageUrl") or "")
        mark = "  <== 空图!" if not img else ""
        if not img:
            empty += 1
        print(f"  detail={str(r.get('detailId')):<13} img={'空' if not img else img[:70]}{mark}")
    print(f"\n空图: {empty}/{len(rows[:20])}")

    # 看原始行里到底有没有图字段
    print("\n=== 原始行有哪些图相关字段 ===")
    raw = (resp.get("data") or {}).get("detailList") or []
    if raw:
        keys = [k for k in raw[0].keys() if any(x in k.lower() for x in ("img", "image", "cover", "pic", "thumb"))]
        print("  字段名:", keys)
        for k in keys[:6]:
            print(f"    {k} = {str(raw[0].get(k))[:80]}")
finally:
    db.close()
