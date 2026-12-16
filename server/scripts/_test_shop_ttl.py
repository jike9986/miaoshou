"""测试店铺缓存 TTL 自动回源（2026-12-07）。

不连妙手：只验证「缓存过期 → 会去回源」这个分支真的被走到。
用伪造的 client 抛异常来代替回源，异常类型决定分支。
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import errors
from db.session import SessionLocal, init_db
from models.account import Account
from services import account_service

init_db()
db = SessionLocal()
ok = 0
fail = 0


def chk(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name} {extra}")
    else:
        fail += 1
        print(f"  [FAIL] {name} {extra}")


try:
    acc = Account(id=9001, name="ttl-test", app_key="k", app_secret_enc="x")
    db.add(acc)
    db.commit()

    print("=== 1. 缓存新鲜时不回源 ===")
    account_service.stash_shops(acc, [{"shopId": "1", "name": "老店铺"}])
    db.commit()
    import time
    # 把时间戳设成「刚刚」
    acc.shops_synced_at = time.time()
    db.commit()
    shops, degraded = account_service.fetch_shops(db, acc, refresh=False)
    chk("返回缓存", len(shops) == 1 and shops[0]["name"] == "老店铺",
        f"{len(shops)} 个, degraded={degraded}")
    chk("未标记降级", degraded is False)

    print("")
    print("=== 2. 缓存过期时尝试回源 ===")
    # 把时间戳设成 1 小时前
    acc.shops_synced_at = time.time() - 3600
    db.commit()
    before = acc.shops_synced_at
    # 回源必然失败（fake 凭据），但关键是它**尝试**了 ——
    # 失败后应降级回旧缓存并且 degraded=True
    shops2, degraded2 = account_service.fetch_shops(db, acc, refresh=False)
    chk("过期后走了回源分支（degraded=True 说明打过上游）", degraded2 is True,
        f"degraded={degraded2}")
    chk("回源失败仍保留旧缓存", len(shops2) == 1,
        f"{len(shops2)} 个")
    print(f"      店铺: {[s.get('name') for s in shops2]}")

    print("")
    print("=== 3. TTL 常量合理 ===")
    ttl = account_service.SHOPS_CACHE_TTL_SECONDS
    chk("TTL 在 1~30 分钟之间", 60 <= ttl <= 1800, f"{ttl} 秒 = {ttl//60} 分钟")

    print("")
    print("=== 4. 新店铺能进入缓存（模拟回源成功）===")
    account_service.stash_shops(acc, [
        {"shopId": "1", "name": "老店铺"},
        {"shopId": "2", "name": "新开店铺"},
    ])
    db.commit()
    acc.shops_synced_at = time.time()
    db.commit()
    shops3, _ = account_service.fetch_shops(db, acc, refresh=False)
    names = {s.get("name") for s in shops3}
    chk("新店铺出现在列表里", "新开店铺" in names, f"{sorted(names)}")
finally:
    try:
        db.query(Account).filter(Account.id == 9001).delete()
        db.commit()
    except Exception:
        db.rollback()
    db.close()

print(f"\n{'='*46}\n结果: {ok} 通过 / {fail} 失败")
sys.exit(0 if fail == 0 else 1)