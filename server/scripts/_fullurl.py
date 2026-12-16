import os, sys, json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from services import account_service, collect_box_service

db = SessionLocal()
try:
    acc = db.get(Account, 12)
    client = account_service.account_client(acc)
    resp = client.collect_box_list(status="all", page_no=1, page_size=10)
    rows = collect_box_service.listing_rows(resp)
    print("=== 完整图片 URL（不截断）===")
    urls = []
    for r in rows[:5]:
        u = str(r.get("imageUrl") or "")
        urls.append(u)
        print(f"  detail={r.get('detailId')}")
        print(f"    {u}")
    # 落盘给外部 curl 用
    with open("/tmp/imgurls.txt", "w") as fh:
        fh.write("\n".join(urls))
    print(f"\n已写 {len(urls)} 条到 /tmp/imgurls.txt")

    # 检查 editModel 分布：site 模式的图可能不同
    print("\n=== editModel 与图片情况 ===")
    for r in rows[:10]:
        print(f"  detail={str(r.get('detailId')):<13} model={str(r.get('editModel')):<6} "
              f"shop={str(r.get('shopId')):<12} img={'有' if r.get('imageUrl') else '无'}")
finally:
    db.close()
