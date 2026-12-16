import inspect
from rapidocr import RapidOCR

print("=== RapidOCR.__init__ 签名 ===")
try:
    print(inspect.signature(RapidOCR.__init__))
except Exception as e:
    print("err", e)

print("\n=== 配置文件里的线程相关键 ===")
try:
    from rapidocr.utils.load_image import LoadImage  # noqa
except Exception:
    pass

import rapidocr, os
root = os.path.dirname(rapidocr.__file__)
for dirpath, _, files in os.walk(root):
    for f in files:
        if f.endswith((".yaml", ".yml")):
            p = os.path.join(dirpath, f)
            txt = open(p, encoding="utf-8", errors="replace").read()
            if "intra_op" in txt or "num_threads" in txt or "cpu_threads" in txt:
                print(f"--- {p}")
                for line in txt.splitlines():
                    if any(k in line for k in ("intra_op", "inter_op", "num_threads", "cpu_threads", "use_cuda", "engine_name")):
                        print("   ", line.strip())
                break