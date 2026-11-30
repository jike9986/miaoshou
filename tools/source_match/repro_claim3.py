"""真实复现：把一件「还在采集箱」的商品认领到 19758309。

分三种来源各试一次：
  A. 采集箱未发布列表里的 site 维度商品（标准认领路径）
  B. 采集箱里任意商品
  C. 若都没有，说明认领失败是「无货可领」而不是店铺问题
"""
import sys
import warnings

warnings.filterwarnings("ignore")

sys.path.insert(0, "/opt/miaoshou-listing-v2/server")

from db.session import SessionLocal  # noqa: E402
from models import Account  # noqa: E402
from services import account_service  # noqa: E402

SHOP = "19758309"
ACC = 18

db = SessionLocal()
try:
    account = db.get(Account, ACC)
    print(f"账号 {ACC} {account.name} → 店铺 {SHOP}\n")
    client = account_service.account_client(account)
    try:
        print("=== 采集箱现状（notPublished）===")
        resp = client.collect_box_list(status="notPublished", keyword="",
                                       page_no=1, page_size=100)
        rows = []
        for key in ("detailList", "list", "records", "data", "items"):
            node = resp.get(key) if isinstance(resp, dict) else None
            if isinstance(node, list):
                rows = node
                break
        print(f"  返回 {len(rows)} 条")
        if rows:
            models = {}
            for r in rows:
                models[str(r.get("editModel"))] = models.get(str(r.get("editModel")), 0) + 1
            print(f"  维度分布: {models}")
            for r in rows[:3]:
                print(f"   {r.get('detailId')} [{r.get('editModel')}] "
                      f"{str(r.get('title'))[:40]}")

        print()
        print("=== 采集箱全部（不筛选状态）===")
        resp2 = client.collect_box_list(status=None, keyword="",
                                        page_no=1, page_size=100)
        rows2 = []
        for key in ("detailList", "list", "records", "data", "items"):
            node = resp2.get(key) if isinstance(resp2, dict) else None
            if isinstance(node, list):
                rows2 = node
                break
        print(f"  返回 {len(rows2)} 条")

        candidates = rows + rows2
        if not candidates:
            print()
            print("采集箱一件都没有 —— 认领无处可领，不是店铺问题")
            sys.exit()

        target = candidates[0]
        did = target.get("detailId")
        print()
        print(f"=== 拿 {did} 认领到 {SHOP} ===")
        try:
            client.claim_to_shop([int(did)], [int(SHOP)])
            print("  claim_to_shop 成功")
        except Exception as exc:  # noqa: BLE001
            print(f"  {type(exc).__name__}: {exc}")

        print()
        print("=== 读回 ===")
        for label, fn in (("shop", lambda: client.shop_detail(did, SHOP)),
                          ("site", lambda: client.site_detail(did, "MY"))):
            try:
                block = fn()
                info = (block.get("shopCollectItemInfo")
                        or block.get("collectItemInfo") or block)
                print(f"  [{label}] ossMd5={str(info.get('ossMd5'))[:16]} "
                      f"shopList={info.get('collectBoxDetailShopList')}")
            except Exception as exc:  # noqa: BLE001
                print(f"  [{label}] {type(exc).__name__}: {str(exc)[:110]}")
    finally:
        client.close()
finally:
    db.close()