import glob
import os
import re
from collections import Counter

print("=== nginx 日志文件 ===")
logs = sorted(glob.glob("/var/log/nginx/*.log"))
for f in logs:
    print(f"  {f}  {os.path.getsize(f) / 1024 / 1024:.1f} MB")

# 找 products 图片请求的状态码分布
print("")
print("=== products/ 图片请求的状态码统计（access.log）===")
pat = re.compile(r'"(GET|HEAD) (/tk-product-automation/products/[^"]+) HTTP[^"]*" (\d{3})')
codes = Counter()
uip = Counter()
samples = {}
for f in ["/var/log/nginx/access.log"] + sorted(glob.glob("/var/log/nginx/*access*.log")):
    if not os.path.exists(f):
        continue
    try:
        with open(f, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = pat.search(line)
                if not m:
                    continue
                code = m.group(3)
                codes[code] += 1
                ip = line.split(" ")[0]
                uip[ip] += 1
                if code != "200":
                    samples.setdefault(code, line.strip()[:200])
    except Exception:
        pass

if not codes:
    print("  没有匹配到 products 图片请求")
else:
    for c, n in codes.most_common():
        print(f"  HTTP {c}: {n} 次")

print("")
print("=== 请求方 IP 前 10（谁在取图）===")
for ip, n in uip.most_common(10):
    print(f"  {ip}: {n} 次")

print("")
print("=== 非 200 的样本 ===")
for c, line in samples.items():
    print(f"  {c}: {line}")
