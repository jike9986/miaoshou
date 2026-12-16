import os, sys, time, glob
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from rapidocr import RapidOCR

cands = []
for d in ["/var/www/tk-product-automation/products"]:
    cands += glob.glob(d + "/**/*.jpg", recursive=True)
cands = [c for c in cands if os.path.getsize(c) > 20000][:6]

eng = RapidOCR()
# 先看清返回对象长什么样
p = cands[0]
r = eng(p)
print("全流程返回类型:", type(r).__name__)
print("字段:", [a for a in dir(r) if not a.startswith("_")][:12])
print("txts:", getattr(r, "txts", "无此属性"))
print("boxes:", None if getattr(r, "boxes", None) is None else len(r.boxes))

d = eng(p, use_det=True, use_cls=False, use_rec=False)
print("\ndet返回类型:", type(d).__name__)
print("box数:", None if getattr(d, "boxes", None) is None else len(d.boxes))

# 直接调用当前生产代码用的函数，确认它实际拿到什么
from pathlib import Path
from services import image_review_service as irs
res = irs._run_ocr_rapidocr(Path(p))
print("\n生产函数返回:", {k: (v[:60] if isinstance(v, str) else v) for k, v in res.items()})