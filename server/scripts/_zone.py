import os, glob, json
zones = [
    "/var/www/tk-product-automation/products",
    "/var/www/tk-product-automation/auto-temp",
    "/var/www/tk-product-automation/translation-temp",
]
for z in zones:
    if not os.path.isdir(z):
        print(f"{z}: 不存在")
        continue
    files = glob.glob(os.path.join(z, "*"))
    total = sum(os.path.getsize(f) for f in files if os.path.isfile(f))
    print(f"{z}: {len(files)} 个文件, {total/1024/1024:.1f} MB")

print("
=== 清理脚本检查 ===")
for pat in ["/etc/cron*", "/var/spool/cron/*"]:
    for f in glob.glob(pat):
        if os.path.isfile(f):
            try:
                txt = open(f, encoding="utf-8", errors="replace").read()
                if "tk-product-automation" in txt or "auto-temp" in txt or "products" in txt:
                    print(f"  {f}:")
                    for line in txt.splitlines():
                        if line.strip() and not line.strip().startswith("#"):
                            print(f"    {line.strip()[:120]}")
            except Exception:
                pass

print("\n=== systemd timers ===")
os.system("systemctl list-timers --all --no-pager 2>/dev/null | head -12")