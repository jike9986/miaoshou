"""专查当前成品仓库 627 件的标题：跨境/区域风格词删干净了吗（2026-12-07）。"""
import sys
import re
from collections import Counter
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

# 该删的词族（中文原文 + 译文残留 + 马来文）
PATTERNS = {
    "跨境/外贸": r"跨境|外贸|出口单|cross[\s-]?border|foreign\s+trade|rentas\s+sempadan|merentas\s+sempadan",
    "韩式/韩版": r"韩式|韩版|韩国|korean|korea|gaya\s+korea|versi\s+korea|bergaya\s+korea|rekaan\s+korea",
    "日式/日版": r"日式|日版|日本|japanese|\bjapan\b|\bjepun\b|gaya\s+jepun|versi\s+jepun",
    "欧美/英伦": r"欧美|英伦|european|american|british|inggeris|eropah|amerika|gaya\s+british|gaya\s+eropah",
    "法/意/德": r"法式|意式|德式|french|italian|german|perancis|itali|jerman|gaya\s+perancis|gaya\s+itali",
    "ins风/网红": r"ins风|ins款|网红同款|\bins\b|instagram|influencer",
    "厂家/批发": r"厂家|工厂直发|一件代发|批发|原单|kilang|borong|wholesale|factory",
    "极限词": r"最便宜|最低价|爆款|全网最低|cheapest|best\s+price|hot\s+sale",
    "残留中文": r"[\u4e00-\u9fff]",
}

db = SessionLocal()
try:
    prods = (db.query(Product)
             .filter(Product.claimed.is_(True), Product.deleted_at.is_(None),
                     Product.status != "archived")
             .order_by(Product.id).all())
    print(f"=== 当前成品仓库 {len(prods)} 件，标题残留扫描 ===")

    hits = Counter()
    samples = {}
    for p in prods:
        titles = []
        t = str(p.title or "")
        if t:
            titles.append(("title", t))
        pl = p.payload if isinstance(p.payload, dict) else {}
        pt = str(pl.get("title") or "")
        if pt and pt != t:
            titles.append(("payload.title", pt))
        for field, text in titles:
            low = text.casefold()
            for label, pat in PATTERNS.items():
                m = re.search(pat, low if label != "残留中文" else text, re.I)
                if m:
                    hits[label] += 1
                    samples.setdefault(label, (p.id, field, m.group(0), text[:80]))

    if not hits:
        print("  ✓ 全部干净，没有任何残留")
    for label, n in hits.most_common():
        pid, field, hit, ex = samples[label]
        print(f"\n  {label}: {n} 件")
        print(f"    例 pid={pid} [{field}] 命中「{hit}」")
        print(f"    {ex}")
finally:
    db.close()