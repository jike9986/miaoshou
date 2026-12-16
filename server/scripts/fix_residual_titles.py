"""修 627 件标题里的剩余残留（instagram）+ 定位未翻译的中文标题（2026-12-07）。"""
import sys
import re
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product
from services import word_service

EXTRA = ("instagram", "ins", "influencer", "yang popular", "viral")

db = SessionLocal()
try:
    prods = (db.query(Product)
             .filter(Product.claimed.is_(True), Product.deleted_at.is_(None),
                     Product.status != "archived")
             .order_by(Product.id).all())

    print("=== 1. 含 instagram 等平台词的标题 ===")
    pairs = [(w, "remove") for w in EXTRA]
    fixed = []
    for p in prods:
        t = str(p.title or "")
        if not t:
            continue
        cleaned, removed = word_service.clean_title(t, pairs)
        if removed and cleaned != t:
            fixed.append((p, t, cleaned, removed))
    for p, before, after, rm in fixed:
        print(f"  pid={p.id} 删={rm}")
        print(f"    前: {before[:78]}")
        print(f"    后: {after[:78]}")

    print("\n=== 2. 标题仍是中文（完全没翻译）的商品 ===")
    cn = []
    for p in prods:
        t = str(p.title or "")
        if not t:
            continue
        chinese = len(re.findall(r"[\u4e00-\u9fff]", t))
        if chinese >= 4:
            cn.append((p, chinese, t))
    for p, n, t in cn:
        pl = p.payload if isinstance(p.payload, dict) else {}
        print(f"  pid={p.id} acc={p.account_id} {p.status} 中文{n}字 lang={p.language}")
        print(f"    标题: {t[:80]}")
        print(f"    payload.title: {str(pl.get('title'))[:80]}")
        print(f"    site={p.site} shop={p.shop_id}")

    print("\n=== 3. 应用 instagram 清理 ===")
    if not fixed:
        print("  无需清理")
    else:
        for p, _b, after, _r in fixed:
            p.title = after
            pl = p.payload
            if isinstance(pl, dict):
                from sqlalchemy.orm.attributes import flag_modified
                pl["title"] = after
                flag_modified(p, "payload")
            if p.automation_result and p.draft_verified_revision is not None:
                p.draft_verified_revision = int(p.revision or 0)
        db.commit()
        print(f"  已写库 {len(fixed)} 件")
finally:
    db.close()