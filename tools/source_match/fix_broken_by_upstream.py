"""修复「妙手里图片 404」：把本地 results 里的译文图补到图床目录。

## 根因

妙手草稿里的图片 URL 指向 `/tk-product-automation/auto-temp/<job文件名>`，
但该目录里的文件已经不存在（auto-temp 会定期清理）。于是妙手拿到 404，
编辑页显示一串裂图。

本地 `image-results/<同一文件名>` 还在 —— 图确实翻译过，只是图床上没了。

本脚本：从妙手取草稿真实 `notes`/`imgUrls`，逐个检查 URL 是否可访问，
不可访问的就按 URL 里的文件名从本地 results 复制到对应图床目录。
只补文件，**不改 payload、不重新保存草稿** —— URL 本来就对，
缺的只是磁盘上那个文件。
"""
import argparse
import os
import re
import shutil
import warnings

import httpx

warnings.filterwarnings("ignore")

from core.config import get_settings  # noqa: E402
from db.session import SessionLocal  # noqa: E402
from models import Account, Product  # noqa: E402
from services import account_service, product_service  # noqa: E402

WEB = "/var/www/tk-product-automation"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    results = str(get_settings().image_results_dir)
    db = SessionLocal()
    try:
        products = (db.query(Product)
                    .filter(Product.deleted_at.is_(None),
                            Product.automation_result.is_(True))
                    .order_by(Product.updated_at.desc()).all())
        if args.limit:
            products = products[:args.limit]

        checked = fixed_items = 0
        total_missing = total_copied = total_lost = 0

        with httpx.Client(timeout=15, verify=False, follow_redirects=True) as c:
            for p in products:
                acc = db.get(Account, p.account_id)
                if acc is None:
                    continue
                client = account_service.account_client(acc)
                try:
                    info = product_service.detail_block(
                        client.shop_detail(p.detail_id, p.shop_id))["info"]
                except Exception as exc:  # noqa: BLE001
                    continue
                finally:
                    client.close()

                notes = str(info.get("notes") or info.get("description") or "")
                urls = [str(x) for x in (info.get("imgUrls") or [])]
                urls += re.findall(r"https?://[^\s\"'<>]+", notes)
                uniq = list(dict.fromkeys(urls))
                if not uniq:
                    continue
                checked += 1

                missing = []
                for u in uniq:
                    try:
                        r = c.head(u)
                        if r.status_code == 200:
                            continue
                    except Exception:  # noqa: BLE001
                        pass
                    missing.append(u)
                if not missing:
                    continue

                total_missing += len(missing)
                print(f"  {p.detail_id} 坏 {len(missing)}/{len(uniq)} 张", end="  ")
                copied = lost = 0
                for u in missing:
                    rel = u.split("/tk-product-automation/", 1)[-1]
                    name = rel.rsplit("/", 1)[-1]
                    src = os.path.join(results, name)
                    if not os.path.isfile(src):
                        lost += 1
                        continue
                    if args.apply:
                        dst = os.path.join(WEB, rel)
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        shutil.copyfile(src, dst)
                        try:
                            shutil.chown(dst, "miaoshou-listing-v2",
                                         "miaoshou-listing-v2")
                        except (LookupError, PermissionError):
                            pass
                        os.chmod(dst, 0o644)
                    copied += 1
                total_copied += copied
                total_lost += lost
                fixed_items += 1
                print(f"补 {copied} 缺源 {lost}")

        print(f"\n检查 {checked} 件，有坏图 {fixed_items} 件")
        print(f"坏图 {total_missing} 张：可补 {total_copied}，本地也无 {total_lost}")
        if not args.apply:
            print("（加 --apply 才真的复制）")
    finally:
        db.close()


if __name__ == "__main__":
    main()