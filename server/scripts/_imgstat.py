import sys
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from services import account_service, collect_box_service

db = SessionLocal()
try:
    acc = db.get(Account, 21)
    client = account_service.account_client(acc)

    print("=== 列表接口返回的 imageUrl 为空的比例（真实调用）===")
    total = 0
    empty = 0
    samples = []
    for page in range(1, 4):
        resp = client.collect_box_list(status="notPublish", page_no=page, page_size=60)
        rows = collect_box_service.listing_rows(resp)
        for r in rows:
            total += 1
            img = str(r.get("imageUrl") or "")
            if not img:
                empty += 1
                if len(samples) < 5:
                    samples.append(r)
    print(f"  共 {total} 行，imageUrl 为空 {empty} 行")
    if samples:
        print("\n  空图行详情:")
        for s in samples:
            print(f"    detailId={s.get('detailId')} model={s.get('editModel')} "
                  f"title={str(s.get('title'))[:36]}")

    print("\n=== 关键：listing_rows 是否给 site 模式的行丢了图 ===")
    resp = client.collect_box_list(status="all", page_no=1, page_size=60)
    rows = collect_box_service.listing_rows(resp)
    by_model = {}
    for r in rows:
        m = str(r.get("editModel") or "?")
        has = bool(r.get("imageUrl"))
        by_model.setdefault(m, [0, 0])
        by_model[m][0] += 1
        if has:
            by_model[m][1] += 1
    for m, (n, has) in by_model.items():
        print(f"  editModel={m}: {n} 行，有图 {has} 行")
finally:
    db.close()