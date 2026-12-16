import sys
from collections import Counter
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

db = SessionLocal()
try:
    print("=== 286 件归档商品是什么 ===")
    rows = db.query(Product).filter(Product.status == "archived").all()
    print(f"  总数: {len(rows)}")
    by_acc = Counter(p.account_id for p in rows)
    for a, n in by_acc.most_common():
        print(f"    account {a}: {n} 件")
    by_op = Counter(p.operator_id for p in rows)
    for o, n in by_op.most_common():
        print(f"    operator {o}: {n} 件")
    if rows:
        print("  样本:")
        for p in rows[:5]:
            print(f"    pid={p.id} acc={p.account_id} detail={p.detail_id} "
                  f"claimed={p.claimed} 标题={str(p.title)[:34]}")
    # 归档时间
    import datetime
    times = sorted(p.updated_at for p in rows if p.updated_at)
    if times:
        print(f"  最后更新范围: {datetime.datetime.fromtimestamp(times[0]):%Y-%m-%d} ~ "
              f"{datetime.datetime.fromtimestamp(times[-1]):%Y-%m-%d}")

    print("")
    print("=== 当前成品仓库（只看这个）===")
    ready = db.query(Product).filter(Product.status == "ready").all()
    print(f"  ready: {len(ready)} 件")
    by_acc2 = Counter(p.account_id for p in ready)
    for a, n in by_acc2.most_common():
        print(f"    account {a}: {n} 件")

    print("")
    print("=== 挑一个可认领的测试目标（account 12）===")
    cands = db.query(Product).filter(
        Product.status == "ready",
        Product.account_id == 12,
        Product.claimed.is_(False),
    ).order_by(Product.id.desc()).limit(6).all()
    for p in cands:
        imgs = p.images if isinstance(p.images, list) else []
        print(f"  pid={p.id} detail={p.detail_id} 图{len(imgs)} claimed={p.claimed} "
              f"shop={p.shop_id} 标题={str(p.title)[:30]}")
finally:
    db.close()