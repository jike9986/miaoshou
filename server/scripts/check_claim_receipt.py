"""查认领批次 clm_1cc80eb9a39e 的真实回执，定位商品在妙手的哪个位置（2026-12-07）。"""
import sys
import json
import subprocess
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from models.batch import Batch
from models.product import Product
from services import account_service

db = SessionLocal()
try:
    b = db.query(Batch).filter(Batch.id == "clm_1cc80eb9a39e").first()
    if not b:
        print("批次不存在")
        sys.exit(1)
    print(f"批次 {b.id} status={b.status} account={b.account_id} shop={b.shop_id}")
    print(f"结果: {json.dumps(b.results, ensure_ascii=False)[:400]}")
    print(f"错误: {b.errors}")
    st = b.settings or {}
    print(f"\nsettings 键: {list(st.keys())}")
    req = st.get("request") or {}
    print(f"request: {json.dumps(req, ensure_ascii=False)[:300]}")
    prog = st.get("progress") or {}
    print(f"\nprogress 全部字段:")
    for k, v in prog.items():
        if not isinstance(v, (list, dict)):
            print(f"  {k} = {v}")
    for k in ("carriers", "savedSources", "detailIds", "newDetailIds"):
        if k in prog:
            print(f"  {k} = {json.dumps(prog[k], ensure_ascii=False)[:300]}")

    # 商品现在的 claimed 状态
    p = db.get(Product, 723)
    print(f"\n商品 pid=723 claimed={p.claimed} claimed_shop_id={p.claimed_shop_id} "
          f"detail={p.detail_id}")

    # 试直接查妙手店铺详情：detail_id 是否已变化
    acc = db.get(Account, p.account_id)
    client = account_service.account_client(acc)
    for did in (str(p.detail_id),):
        try:
            d = client.shop_detail(did, str(b.shop_id))
            info = (d or {}).get("info") or {}
            imgs = info.get("imgUrls") or []
            print(f"\n=== shop_detail({did}, {b.shop_id}) ===")
            print(f"  标题: {str(info.get('title'))[:60]}")
            print(f"  图 {len(imgs)} 张:")
            bad = 0
            for u in imgs:
                c = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "12",
                                    "-w", "%{http_code}", str(u)],
                                   capture_output=True, text=True, timeout=20).stdout.strip()
                if c != "200":
                    bad += 1
                print(f"    [{c}] {str(u)[:92]}")
            print(f"  → {len(imgs)-bad}/{len(imgs)} 可访问")
        except Exception as exc:  # noqa: BLE001
            print(f"  shop_detail({did}) 失败: {type(exc).__name__}: {str(exc)[:110]}")
finally:
    db.close()