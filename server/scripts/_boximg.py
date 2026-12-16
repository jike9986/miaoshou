import sys
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from services import account_service, collect_box_service

db = SessionLocal()
try:
    acc = db.get(Account, 21)
    print(f"账号: {acc.id} {acc.name}")
    client = account_service.account_client(acc)

    target = ['955','954','953','951','950','949','948','947','952']
    print(f"\n=== 查妙手采集箱里这些商品的图片 ===")

    found = {}
    for page in range(1, 10):
        try:
            resp = client.collect_box_list(status="all", page_no=page, page_size=60)
        except Exception as e:
            print(f"  第{page}页失败: {type(e).__name__} {e}")
            break
        raw = (resp.get("data") or {}).get("detailList") or []
        if not raw:
            break
        for row in raw:
            did = str(row.get("detailId") or "")
            if did in target:
                found[did] = row
        if len(raw) < 60:
            break

    print(f"\n  找到 {len(found)}/{len(target)}")
    for did in target:
        row = found.get(did)
        if not row:
            print(f"    {did}: 不在采集箱")
            continue
        # 看所有图相关字段
        keys = [k for k in row.keys() if any(x in k.lower() for x in ("img","image","cover","pic","thumb"))]
        print(f"\n    {did}: 标题={str(row.get('title'))[:30]}")
        for k in keys:
            v = row.get(k)
            if isinstance(v, list):
                print(f"      {k} = [{len(v)} 张] {str(v[:2])[:100]}")
            else:
                print(f"      {k} = {str(v)[:80]}")
        if not keys:
            print(f"      没有任何图字段！全部字段: {list(row.keys())}")
finally:
    db.close()