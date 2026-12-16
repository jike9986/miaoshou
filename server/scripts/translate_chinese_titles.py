"""给标题仍是中文的 3 件商品补翻译（2026-12-07）。"""
import sys
import json
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.account import Account
from models.product import Product
from services import account_service, product_service, word_service

TARGETS = [452, 744, 1019]
APPLY = "--apply" in sys.argv

db = SessionLocal()
try:
    for pid in TARGETS:
        p = db.get(Product, pid)
        if not p:
            print(f"pid={pid} 不存在")
            continue
        acc = db.get(Account, p.account_id)
        print(f"=== pid={pid} 账号={acc.name} site={p.site} lang={p.language} ===")
        print(f"  当前标题: {str(p.title)[:70]}")

        client = account_service.account_client(acc)
        pl = p.payload if isinstance(p.payload, dict) else {}
        info = {
            "detailId": str(p.detail_id),
            "shopId": str(p.shop_id or ""),
            "title": str(p.title or ""),
            "notes": str(pl.get("notes") or ""),
            "skuPropertyList": pl.get("skuPropertyList") or [],
        }
        try:
            merged, report = product_service.translated_info(client, info, language="ms")
        except Exception as exc:  # noqa: BLE001
            print(f"  翻译失败: {type(exc).__name__}: {str(exc)[:150]}")
            continue

        print(f"  翻译 report: {json.dumps(report, ensure_ascii=False)[:150]}")
        new_title = str(merged.get("title") or "").strip()
        if not new_title or new_title == str(p.title or ""):
            print("  未拿到新标题，跳过")
            continue
        # 再走一遍词库清洗
        cleaned, removed = word_service.clean_title(
            new_title, [(w, "remove") for w in word_service.SEED_WORDS])
        print(f"  新标题: {cleaned[:80]}")
        if removed:
            print(f"  清洗删词: {removed[:6]}")

        if APPLY:
            p.title = cleaned
            if isinstance(p.payload, dict):
                from sqlalchemy.orm.attributes import flag_modified
                p.payload["title"] = cleaned
                flag_modified(p, "payload")
            if p.automation_result and p.draft_verified_revision is not None:
                p.draft_verified_revision = int(p.revision or 0)
        print("")
    if APPLY:
        db.commit()
        print("已写库")
    else:
        print("dry-run，未写库（加 --apply）")
finally:
    db.close()