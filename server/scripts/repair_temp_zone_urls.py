"""修复「文件已搬到成品区、URL 还指着临时区」的商品图片地址（2026-12-07）。

## 事故

负责人：「成品仓库采集到妙手采集箱，为什么里面的图片全部是裂图」
「这明明就是图片丢失了」「你之前保证说不会丢失为什么又没有了」。

## 实测数据（不是推测）

nginx 日志里 98 个不同路径的图片 404，请求方是阿里云 IP（妙手的抓图机）：

    /tk-product-automation/auto-temp/cdd6f0557...png   56 次

而这些文件在 `/var/www/tk-product-automation/products/` 里**都存在**
（入库时 `promote_to_product_zone` 优化成 JPEG 搬过去了，源文件删掉）。

全库审计（只查磁盘，不发网络）：

    products 区引用 14795，存在 11905，真缺 2890
    auto-temp 引用  5447，存在    15，缺 5432 —— **5432 全都在 products 里**

结论：**文件没丢，是数据库里的 URL 没跟着换。**

## ⚠️ 2026-12-07 第二版：必须 flag_modified

第一版写完日志「已写库」，重查却仍是 5432 处 —— 因为 `payload` 是
SQLAlchemy 的 JSON 列，**不会被原地修改触发脏检查**：

    value = product.payload          # 同一个 dict 对象
    repair_payload(value)            # 原地改里面的字符串
    product.payload = value          # 赋值同一个对象 → SQLAlchemy 认为没变
    db.commit()                      # 什么都没写

所以现在统一用 `flag_modified(product, field)` 显式标记脏字段。
这不是可选优化，是这类修复唯一能真正落库的方式。
"""

from __future__ import annotations

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

AUTO_DIR = os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", "").strip().rstrip("/")
PRODUCT_DIR = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip().rstrip("/")
AUTO_BASE = os.environ.get("AOHUANG_IMAGE_LOCAL_BASE", "").strip().rstrip("/")
PRODUCT_BASE = os.environ.get("AOHUANG_IMAGE_PRODUCT_BASE", "").strip().rstrip("/")

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.(?:jpg|jpeg|png|webp|gif)", re.I)


def _product_variants(name: str) -> list[str]:
    """成品区可能的文件名 —— 搬移时会把图片统一转成 JPEG，扩展名会变。"""
    stem = name.rsplit(".", 1)[0]
    return [name, f"{stem}.jpg", f"{stem}.png", f"{stem}.webp", f"{stem}.jpeg"]


def _resolve(name: str) -> tuple[str, str]:
    """返回 (状态, 成品区文件名)。状态: product / auto / lost"""
    if AUTO_DIR and os.path.isfile(os.path.join(AUTO_DIR, name)):
        return "auto", ""
    if PRODUCT_DIR:
        for candidate in _product_variants(name):
            if os.path.isfile(os.path.join(PRODUCT_DIR, candidate)):
                return "product", candidate
    return "lost", ""


def repair_value(value, stats: dict[str, int], *, depth: int = 0):
    """递归把 auto-temp 地址改成 products 地址，返回新值。"""
    if depth > 24:
        return value
    if isinstance(value, str):
        if AUTO_BASE not in value:
            return value
        out = value
        prefix = AUTO_BASE + "/"
        for chunk in value.split(prefix)[1:]:
            name = NAME_RE.match(chunk)
            if not name:
                continue
            filename = name.group(0)
            status, target = _resolve(filename)
            stats[status] = stats.get(status, 0) + 1
            if status == "product":
                out = out.replace(prefix + filename, PRODUCT_BASE + "/" + target)
                stats["rewritten"] = stats.get("rewritten", 0) + 1
        return out
    if isinstance(value, list):
        return [repair_value(item, stats, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        return {k: repair_value(v, stats, depth=depth + 1) for k, v in value.items()}
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description="修复指向临时区但文件已在成品区的图片地址")
    parser.add_argument("--apply", action="store_true", help="真写数据库（默认只报告）")
    args = parser.parse_args()

    for label, val in (("AOHUANG_IMAGE_LOCAL_DIR", AUTO_DIR),
                       ("AOHUANG_IMAGE_PRODUCT_DIR", PRODUCT_DIR),
                       ("AOHUANG_IMAGE_LOCAL_BASE", AUTO_BASE),
                       ("AOHUANG_IMAGE_PRODUCT_BASE", PRODUCT_BASE)):
        if not val:
            print(f"缺少环境变量 {label}", file=sys.stderr)
            return 2

    from sqlalchemy.orm.attributes import flag_modified

    from db.session import SessionLocal
    from models.product import Product

    dry_run = not args.apply
    db = SessionLocal()
    try:
        products = db.query(Product).order_by(Product.id).all()
        total = {"product": 0, "auto": 0, "lost": 0, "rewritten": 0}
        touched = 0
        lost_products: set[int] = set()

        for product in products:
            changed_fields = []
            # cover 也要修（2026-12-07 补）：它是单独的列，
            # 不跟着 payload 走。漏掉它，625 件里有 75 件的 cover 一直指着
            # 已被删掉的 auto-temp 文件（界面看不出，但数据是错的）。
            for field in ("payload", "images", "detail_images",
                          "sku_properties", "cover"):
                original = getattr(product, field, None)
                if original is None:
                    continue
                if AUTO_BASE not in str(original):
                    continue
                stats: dict[str, int] = {}
                repaired = repair_value(original, stats)
                if stats.get("rewritten"):
                    for key in total:
                        total[key] += stats.get(key, 0)
                    if not dry_run:
                        setattr(product, field, repaired)
                        # JSON 列不吃原地修改，必须显式标脏（见模块头注释）
                        flag_modified(product, field)
                    changed_fields.append((field, stats["rewritten"]))
                elif stats.get("lost"):
                    for key in total:
                        total[key] += stats.get(key, 0)
                    lost_products.add(product.id)

            if changed_fields:
                touched += 1
                print(f"  pid={product.id} acc={product.account_id} "
                      + ", ".join(f"{f}:{n}" for f, n in changed_fields))

        print("")
        print(f"受影响商品 {touched} 件")
        print(f"  改写为成品区地址: {total['rewritten']} 处")
        print(f"  仍在临时区（图还在，14 天内有效）: {total['auto']} 处")
        print(f"  两边都没有（真丢失，需重爬）: {total['lost']} 处")
        if lost_products:
            print(f"  真丢失商品 {len(lost_products)} 件: {sorted(lost_products)[:20]}")

        if dry_run:
            print("")
            print("dry-run，没有写库。确认后加 --apply。")
            return 0
        db.commit()
        print("")
        print("已提交写库。")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
