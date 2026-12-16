import sys
import re
from collections import Counter
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

PATTERNS = {
    "korean": r"\bkorean?\b|\bkorea\b|versi korea|gaya korea",
    "japanese": r"\bjapanese\b|\bjapan\b|gaya jepun|versi jepun",
    "cross-border": r"cross[\s-]?border|rentas sempadan",
    "ins style": r"\bins\b|instagram style",
    "french": r"\bfrench\b|gaya perancis|perancis",
    "italian": r"\bitalian\b|gaya itali|\bitali\b",
    "german": r"\bgerman\b|gaya jerman|\bjerman\b",
    "american": r"\bamerican\b|gaya amerika",
    "european": r"\beuropean\b|gaya eropah",
    "british": r"\bbritish\b|gaya british",
    "wholesale": r"\bwholesale\b|borong",
    "factory": r"\bfactory\b|kilang",
}

db = SessionLocal()
try:
    print("=== 在用商品标题残留扫描（清理后）===")
    hits = Counter()
    samples = {}
    n = 0
    for p in db.query(Product).filter(Product.status != "archived").all():
        t = str(p.title or "")
        if not t:
            continue
        n += 1
        low = t.casefold()
        for label, pat in PATTERNS.items():
            if re.search(pat, low):
                hits[label] += 1
                samples.setdefault(label, (p.id, t[:90]))
    print(f"  扫描 {n} 件在用商品")
    if not hits:
        print("  ✓ 全部干净，无残留")
    for label, c in hits.most_common():
        pid, ex = samples[label]
        print(f"  {label}: {c} 件  例 pid={pid}: {ex}")
finally:
    db.close()
