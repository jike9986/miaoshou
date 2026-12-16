import os, sys, time, glob
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from rapidocr import RapidOCR

cands = []
for d in ["/var/www/tk-product-automation/products"]:
    cands += glob.glob(d + "/**/*.jpg", recursive=True)
    cands += glob.glob(d + "/**/*.png", recursive=True)
cands = [c for c in cands if os.path.getsize(c) > 20000][:14]

eng = RapidOCR()
print(f"{'图':<30} {'det':>6} {'全流程':>7} {'det框':>6} {'全字':>5}")
td = tr = 0.0
disagree = 0
for p in cands:
    t = time.time()
    d = eng(p, use_det=True, use_cls=False, use_rec=False)
    dp = time.time() - t
    td += dp
    dbox = 0 if d is None or getattr(d, "boxes", None) is None else len(d.boxes)

    t = time.time()
    f = eng(p)
    fp = time.time() - t
    tr += fp
    txts = getattr(f, "txts", None)
    ftxt = 0 if txts is None else len([x for x in txts if str(x).strip()])

    bad = (dbox > 0) != (ftxt > 0)
    if bad:
        disagree += 1
    mark = "  <== 不一致" if bad else ""
    print(f"{os.path.basename(p)[:30]:<30} {dp:>5.2f}s {fp:>6.2f}s {dbox:>6} {ftxt:>5}{mark}")

n = len(cands)
print(f"\n平均 det只检测 {td / n:.2f}s/张   全流程 {tr / n:.2f}s/张   提速 {tr / max(td, 0.001):.1f}倍")
print(f"判定不一致: {disagree}/{n} 张")
