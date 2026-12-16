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

    # 失败批次的 50 件 detailId
    target = ['1019','1018','1017','1015','1014','952','871','870']
    print(f"\n=== 查这些 detailId 在妙手采集箱的实际状态 ===")

    found = {}
    for page in range(1, 8):
        try:
            resp = client.collect_box_list(status="all", page_no=page, page_size=60)
        except Exception as e:
            print(f"  第{page}页拉取失败: {type(e).__name__}")
            break
        rows = collect_box_service.listing_rows(resp)
        if not rows:
            break
        for r in rows:
            did = str(r.get("detailId") or "")
            if did in target:
                found[did] = r
        if len(rows) < 60:
            break

    print(f"\n  在采集箱找到 {len(found)} 个（共查 {len(target)} 个目标）")
    for did in target:
        if did in found:
            r = found[did]
            print(f"    {did}: status={r.get('status')} 标题={str(r.get('title'))[:35]}")
        else:
            print(f"    {did}: 不在采集箱")
finally:
    db.close()
