"""精确回答：当前成品仓库 626 件，图片到底有多少是译文、多少是原图（2026-12-07）。

626 = 已认领（claimed=True）且非归档的商品。
对每件分别统计：
  · 译文图：文件名是 64 位十六进制（ImageJob 结果的哈希名）
  · 原图：文件名形如 store-xxxx / 40 位 hash（固化时按源图命名）
并区分「原图有没有对应译文任务」——这决定它是漏修还是本来就没翻。
"""
import sys
import re
from collections import Counter
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from models.image_job import ImageJob
from models.product import Product

URL_RE = re.compile(r"https?://[^\s\"'<>)]+\.(?:jpg|jpeg|png|webp)", re.I)
HEX64 = re.compile(r"^[0-9a-f]{64}$", re.I)


def stem(u):
    return str(u).split("?")[0].rsplit("/", 1)[-1].rsplit(".", 1)[0]


db = SessionLocal()
try:
    prods = (db.query(Product)
             .filter(Product.claimed.is_(True),
                     Product.deleted_at.is_(None),
                     Product.status != "archived")
             .order_by(Product.id).all())
    print(f"=== 当前成品仓库（已认领、非归档）: {len(prods)} 件 ===")

    ready_jobs = {}
    for j in db.query(ImageJob).filter(ImageJob.status == "ready").all():
        if j.filename or str(j.result_url or "").startswith("https://"):
            ready_jobs.setdefault(j.product_id, set()).add(stem(j.source_url))

    cat = Counter()
    rows = []
    for p in prods:
        urls = set()
        for f in ("payload", "images", "detail_images", "sku_properties"):
            v = getattr(p, f, None)
            if v is not None:
                urls.update(URL_RE.findall(str(v)))
        translate_targets = {u for u in urls
                             if "size-chart" not in u and stem(u) != "size-chart"}
        trans = [u for u in translate_targets if HEX64.match(stem(u))]
        orig = [u for u in translate_targets if not HEX64.match(stem(u))]
        ready_src = ready_jobs.get(p.id, set())
        orig_with_translation = [u for u in orig if stem(u) in ready_src]
        orig_without = [u for u in orig if stem(u) not in ready_src]

        if trans and not orig:
            k = "全译文"
        elif trans and orig_with_translation:
            k = "混合·仍有可换的译文未应用"
        elif trans and orig_without and not orig_with_translation:
            k = "混合·剩余原图无译文"
        elif not trans and orig_with_translation:
            k = "全原图·但译文已就绪（漏修）"
        elif not trans and orig_without:
            k = "全原图·无译文任务"
        else:
            k = "无图"
        cat[k] += 1
        rows.append((p, k, len(trans), len(orig), len(orig_with_translation)))

    print("")
    print("=== 分类 ===")
    for k, n in cat.most_common():
        print(f"  {k}: {n} 件")

    print("")
    print("=== 前 15 件明细 ===")
    for p, k, nt, no, nf in rows[:15]:
        print(f"  pid={p.id:<5} {p.status:<9} 译文{nt:<3} 原图{no:<3} "
              f"可换未换{nf:<2} {k}")

    # 汇总图片张数
    tot_t = sum(r[2] for r in rows)
    tot_o = sum(r[3] for r in rows)
    tot_f = sum(r[4] for r in rows)
    print("")
    print("=== 图片张数汇总 ===")
    print(f"  译文图: {tot_t} 张")
    print(f"  原图:   {tot_o} 张")
    print(f"    其中『译文已就绪却没换』: {tot_f} 张  ← 这才是真漏修")
    print(f"    其中『本来就没有译文』:   {tot_o - tot_f} 张")
finally:
    db.close()