import sys
import os
import glob
sys.path.insert(0, "/opt/miaoshou-listing-v2/server")
from db.session import SessionLocal
from services import image_upload

db = SessionLocal()
try:
    print("=== 1. referenced_temp_names 到底返回多少 ===")
    names = image_upload.referenced_temp_names(db)
    print(f"  返回 {len(names)} 个文件名")
    for n in list(names)[:5]:
        print(f"    {n}")

    print("")
    print("=== 2. 分区路径解析 ===")
    auto_dir, auto_base, prod_dir, prod_base = image_upload._zone_paths("auto")
    print(f"  auto  dir={auto_dir}")
    print(f"  auto  base={auto_base}")
    print(f"  prod  dir={prod_dir}")
    print(f"  prod  base={prod_base}")

    print("")
    print("=== 3. 那 97 个缺失的 auto-temp 文件，是不是被搬到 products 了 ===")
    missing = [
        "cdd6f0557aef5305c45957fe67069e7440a5dcf3fcc89824e89fb7c5e84dc5c6.png",
        "738624c5042352e1d99b3a37671a07871d574a90fc7bb78299b39a00bac8a1b8.png",
        "store-75767c594a4e4204385585c3ed64c7e7.jpg",
        "store-b324adb50dec53c43ab2de56ed94120c.jpg",
        "store-b2913f7928228dcdca605990e1aa37f3.jpg",
    ]
    for name in missing:
        in_auto = os.path.isfile(os.path.join(auto_dir, name))
        in_prod = os.path.isfile(os.path.join(prod_dir, name))
        print(f"  {name[:38]}")
        print(f"      auto={in_auto}  products={in_prod}")

    print("")
    print("=== 4. 全量统计：缺失文件在 products 里能找到几个 ===")
    import re
    pat = re.compile(r'"(?:GET|HEAD) /tk-product-automation/(?:auto-temp|products)/([^"?]+) HTTP[^"]*" 404')
    miss_names = set()
    for f in ["/var/log/nginx/access.log"] + glob.glob("/var/log/nginx/*access*.log"):
        if not os.path.exists(f):
            continue
        for line in open(f, encoding="utf-8", errors="replace"):
            m = pat.search(line)
            if m:
                miss_names.add(m.group(1).split("/")[-1])
    in_prod = sum(1 for n in miss_names if os.path.isfile(os.path.join(prod_dir, n)))
    in_auto = sum(1 for n in miss_names if os.path.isfile(os.path.join(auto_dir, n)))
    print(f"  404 文件名 {len(miss_names)} 个")
    print(f"    在 products/ 里存在: {in_prod}")
    print(f"    在 auto-temp/ 里存在: {in_auto}")
    print(f"    两边都没有（真丢了）: {len(miss_names) - in_prod - in_auto}")
finally:
    db.close()