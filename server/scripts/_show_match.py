import sys
import re
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.product import Product

PATTERNS = {
    "korean": r"\bkorean?\b|\bkorea\b|versi korea|gaya korea",
    "ins style": r"\bins\b|instagram style",
    "french": r"\bfrench\b|gaya perancis|\bperancis\b",
    "factory": r"\bfactory\b|\bkilang\b",
    "wholesale": r"\bwholesale\b|\bborong\b",
    "cross-border": r"cross[\s-]?border|rentas sempadan",
}

db = SessionLocal()
try:
    for label, pat in PATTERNS.items():
        print(f"=== {label} ===")
        rx = re.compile(pat, re.I)
        shown = 0
        for p in db.query(Product).filter(Product.status != "archived").all():
            t = str(p.title or "")
            if not t:
                continue
            m = rx.search(t)
            if not m:
                continue
            start = max(0, m.start() - 30)
            end = min(len(t), m.end() + 30)
            print(f"  pid={p.id} 命中「{m.group(0)}」 ... {t[start:end]} ...")
            shown += 1
            if shown >= 4:
                break
        if shown == 0:
            print("  无")
        print("")
finally:
    db.close()
