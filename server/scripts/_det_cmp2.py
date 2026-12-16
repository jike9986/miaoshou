"""det-only 与全流程的耗时/判定对比（修正版：用生产同一函数取结果）。"""
import os, sys, time, glob
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from pathlib import Path
from rapidocr import RapidOCR
from services import image_review_service as irs

cands = []
for d in ["/var/www/tk-product-automation/products"]:
    cands += glob.glob(d + "/**/*.jpg", recursive=True)
cands = [c for c in cands if os.path.getsize(c) > 20000][:12]

eng = RapidOCR()
CH = lambda s: any("\u4e00" <= ch <= "\u9fff" for ch in str(s))

print(f"{'图':<26} {'det':>6} {'全流程':>7} {'det框':>6} {'有中文字':>7} {'判定一致':>8}")
td = tf = 0.0
miss = 0          # det有框但无中文 → 该跳过（省时间）
false_skip = 0    # det无框但实际有中文 → 漏翻（危险）
for p in cands:
    t = time.time()
    d = eng(p, use_det=True, use_cls=False, use_rec=False)
    dp = time.time() - t
    td += dp
    dbox = 0 if d is None or getattr(d, "boxes", None) is None else len(d.boxes)

    t = time.time()
    res = irs._run_ocr_rapidocr(Path(p))
    fp = time.time() - t
    tf += fp
    text = str(res.get("text") or "")
    has_cn = CH(text)
    # 安全性判据：det 说没框，但全流程识别出中文 = 会漏翻
    dangerous = (dbox == 0 and has_cn)
    if dangerous:
        false_skip += 1
    if dbox > 0 and not has_cn:
        miss += 1
    print(f"{os.path.basename(p)[:26]:<26} {dp:>5.2f}s {fp:>6.2f}s {dbox:>6} "
          f"{str(has_cn):>7} {'危险!' if dangerous else 'ok':>8}")

n = len(cands)
print(f"\n平均 det {td/n:.2f}s/张   全流程 {tf/n:.2f}s/张   提速 {tf/max(td,0.001):.1f}倍")
print(f"det有框但无中文（可跳过）: {miss}/{n}")
print(f"det无框但有中文（会漏翻，危险）: {false_skip}/{n}")