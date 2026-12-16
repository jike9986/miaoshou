import sys
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from services import word_service

db = SessionLocal()
try:
    pairs = word_service.title_words(db) if hasattr(word_service, "title_words") else None
    print("=== 词库现有内容 ===")
    if pairs:
        for action in ("remove", "review"):
            items = pairs.get(action) or []
            if items:
                print(f"  {action}（{len(items)} 个）:")
                print("   " + "、".join(items[:60]))
    else:
        print("  title_words 不可用，换方式查")

    print("")
    print("=== 标题里是否还有这些词（全库扫描）===")
    from models.product import Product
    bad = ["跨境", "韩式", "韩版", "外贸", "ins风", "网红", "厂家", "工厂直发",
           "一件代发", "批发", "原单", "出口", "日式", "欧美", "英伦"]
    hits = {}
    for p in db.query(Product).all():
        t = str(p.title or "")
        for w in bad:
            if w in t:
                hits.setdefault(w, []).append((p.id, t[:40]))
    if not hits:
        print("  标题里没有这些中文词（可能已翻译成外语）")
    for w, lst in sorted(hits.items(), key=lambda x: -len(x[1])):
        print(f"  「{w}」: {len(lst)} 件  例: pid={lst[0][0]} {lst[0][1]}")
finally:
    db.close()