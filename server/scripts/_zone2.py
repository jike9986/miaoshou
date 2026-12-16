import os
import glob

zones = [
    "/var/www/tk-product-automation/products",
    "/var/www/tk-product-automation/auto-temp",
    "/var/www/tk-product-automation/translation-temp",
]
print("=== 图片分区实际文件 ===")
for z in zones:
    if not os.path.isdir(z):
        print(f"  {z}: 不存在")
        continue
    files = glob.glob(os.path.join(z, "*"))
    total = sum(os.path.getsize(f) for f in files if os.path.isfile(f))
    print(f"  {z}: {len(files)} 个, {total / 1024 / 1024:.1f} MB")

print("")
print("=== 定时清理任务 ===")
found = False
for pat in ["/etc/cron*", "/var/spool/cron/*"]:
    for f in glob.glob(pat):
        if not os.path.isfile(f):
            continue
        try:
            txt = open(f, encoding="utf-8", errors="replace").read()
        except Exception:
            continue
        if "tk-product-automation" in txt or "auto-temp" in txt:
            found = True
            print(f"  {f}: " + txt.strip()[:300])
if not found:
    print("  cron 里没有相关清理")

print("")
print("=== systemd timers ===")
os.system("systemctl list-timers --all --no-pager 2>/dev/null | head -10")
