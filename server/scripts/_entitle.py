import sys
import re
from collections import Counter
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product
from services import word_service

db = SessionLocal()
try:
    print("=== word_service 可用函数 ===")
    print("  " + ", ".join(n for n in dir(word_service) if not n.startswith("_"))[:300])

    print("")
    print("=== 标题里的跨境/韩式类英文词扫描 ===")
    pats = {
        "cross-border": r"cross[\s-]?border",
        "korean": r"\bkorean?\b|\bkorea\b",
        "japanese": r"\bjapanese\b|\bjapan\b",
        "overseas": r"\boverseas\b",
        "foreign trade": r"foreign\s+trade",
        "export": r"\bexport\b",
        "wholesale": r"\bwholesale\b",
        "dropship": r"drop\s?ship",
        "factory": r"\bfactory\b",
        "original": r"\boriginal\b",
        "hot sale": r"hot\s?sale",
        "ins style": r"\bins\b",
        "european": r"\beuropean\b|\bamerican\b",
        "new style": r"new\s+style",
    }
    hits = Counter()
    samples = {}
    total = 0
    for p in db.query(Product).all():
        t = str(p.title or "")
        if not t:
            continue
        total += 1
        low = t.casefold()
        for label, pat in pats.items():
            if re.search(pat, low):
                hits[label] += 1
                samples.setdefault(label, (p.id, t[:70]))
    print(f"  扫描 {total} 个标题")
    for label, n in hits.most_common():
        pid, ex = samples[label]
        print(f"  {label}: {n} 件  例 pid={pid}: {ex}")

    print("")
    print("=== 成品仓（automation_result=true 且非归档）标题里的这类词 ===")
    hits2 = Counter()
    samples2 = {}
    n_prod = 0
    for p in db.query(Product).filter(Product.status != "archived").all():
        t = str(p.title or "")
        if not t:
            continue
        n_prod += 1
        low = t.casefold()
        for label, pat in pats.items():
            if re.search(pat, low):
                hits2[label] += 1
                samples2.setdefault(label, (p.id, t[:80]))
    print(f"  在用商品 {n_prod} 件")
    for label, n in hits2.most_common():
        pid, ex = samples2[label]
        print(f"  {label}: {n} 件  例 pid={pid}: {ex}")
finally:
    db.close()