"""定位 pid=853 里那几张原图到底在 payload 的哪个字段（2026-12-07）。"""
import sys
import json
import re
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.image_job import ImageJob
from models.product import Product

PID = int(sys.argv[1]) if len(sys.argv) > 1 else 853
URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)
HEX64 = re.compile(r"^[0-9a-f]{64}$", re.I)


def stem(u):
    return str(u).split("?")[0].rsplit("/", 1)[-1].rsplit(".", 1)[0]


db = SessionLocal()
try:
    p = db.get(Product, PID)
    print(f"=== pid={PID} ===")
    jobs = db.query(ImageJob).filter(ImageJob.product_id == PID).all()
    src_stems = {stem(j.source_url): j for j in jobs}
    print(f"  ImageJob {len(jobs)} 个，source stem 集合大小 {len(src_stems)}")

    pl = p.payload if isinstance(p.payload, dict) else {}
    print(f"\n  payload 顶层键: {list(pl.keys())}")

    # 逐字段扫描
    found = {}
    def walk(node, path="$"):
        if isinstance(node, str):
            for u in URL_RE.findall(node):
                s = stem(u)
                if not HEX64.match(s):
                    found.setdefault(path, []).append((s, u))
        elif isinstance(node, list):
            for i, x in enumerate(node):
                walk(x, f"{path}[{i}]")
        elif isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}.{k}")
    walk(pl)

    print(f"\n  payload 里的非哈希名（原图）地址，按字段:")
    for path, items in found.items():
        has_job = [s for s, _ in items if s in src_stems]
        print(f"    {path}: {len(items)} 个，其中有对应 job 的 {len(has_job)}")
        for s, u in items[:3]:
            j = src_stems.get(s)
            status = f"job={j.status if j else '无'} has_result={bool(j and (j.filename or j.result_url))}" if j else "无 job"
            print(f"        {s[:28]} {status}")

    # 列
    for field in ("images", "detail_images", "sku_properties", "cover"):
        v = getattr(p, field, None)
        if v is None:
            continue
        txt = json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v
        urls = URL_RE.findall(txt)
        orig = [u for u in urls if not HEX64.match(stem(u))]
        if orig:
            print(f"\n  列 {field}: {len(orig)} 个原图地址，例 {orig[0][:88]}")
finally:
    db.close()