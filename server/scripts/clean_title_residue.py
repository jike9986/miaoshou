"""清理存量标题里的跨境 / 区域风格残留词（2026-12-07）。

## 背景

负责人：「成品仓库为什么还有很多跨境、韩式的词翻译成英语了，
为什么自动化处理没有过滤这些词，我想要的是源码处理而不是补丁打补丁」。

## 根因（不是补词就能解决的那种）

自动化路径的标题清洗 `transform_service.run_transforms` 只吃**数据库词库**里
`remove` 动作的词。而「跨境 / 韩式 / 韩版 / ins风」这类**供应链身份与风格
模仿词**从来没进过内置种子库 `SEED_WORDS` —— 于是：
  · 原文是中文时没人删；
  · 翻译成马来文/英文后（`versi Korea`、`ins style`、`cross-border`）更没人删。

源码修复：把它们作为一整类「跨境身份 / 区域风格定位词」加进 `SEED_WORDS`
（中/英/马来三语），启动时自动写库，不再依赖人工逐条配置。
本脚本负责**存量数据的回扫**。

## 必须遵守的项目规则

  · 改任何商品字段都要走 `revision_guard`（乐观并发）；
  · `automation_result` 商品改完要同步 `draft_verified_revision`，
    否则它会从自动化结果页消失（CLAUDE.md 规则 4）。

## 用法

    python scripts/clean_title_residue.py           # dry-run，只报告
    python scripts/clean_title_residue.py --apply   # 真写库
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 只清理这一批「身份/风格」词，避免动到别的词库项造成大面积改标题。
RESIDUE_WORDS = (
    # 中文原文
    "跨境专供", "跨境款", "跨境", "外贸款", "外贸", "出口单", "出口",
    "内销", "韩式", "韩版", "韩国版", "韩国", "日式", "日版", "日本版",
    "欧美风", "欧美", "英伦风", "英伦", "ins风格", "ins风", "ins款",
    "网红同款", "网红款", "抖音同款", "快手同款", "小红书同款",
    "拼多多同款", "淘宝同款", "爆款同款", "直播同款",
    # 国家/区域风格整族（同 SEED_WORDS，2026-12-07 复检补全）
    "法式复古", "美式复古", "法式", "法国", "意式", "意大利", "德式", "德国",
    "美式", "美国", "英式", "英国", "泰式", "泰国", "越式", "越南",
    "西班牙", "葡萄牙", "荷兰", "瑞典", "瑞士", "北欧", "地中海",
    # 英文残留（长的在前，避免先删短的留下孤立词）
    "korean version", "korea version", "korean style", "korea style",
    "japanese style", "japan style", "instagram style", "ins style",
    "ins fashion", "european style", "american style", "british style",
    "yang popular",
    "english style", "foreign trade", "cross-border", "cross border",
    "export only", "domestic sales", "korean", "japanese", "european",
    "american", "british", "overseas", "japan",
    # 马来文残留（整词组在前，避免只删单词留下孤立的 gaya / versi）
    "gaya british", "gaya inggeris", "gaya eropah", "gaya amerika",
    "gaya korea", "gaya jepun", "versi korea", "versi jepun",
    "gaya perancis", "gaya itali", "gaya jerman", "gaya sepanyol",
    "gaya thai", "gaya vietnam", "gaya nordic", "gaya skandinavia",
    "rentas sempadan", "perancis", "itali", "jerman", "sepanyol",
    "french", "italian", "german", "spanish", "vietnamese", "nordic",
    "french style", "italian style", "german style", "spanish style",
    "thai style", "vietnamese style", "nordic style", "scandinavian style",
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真写库（默认 dry-run）")
    parser.add_argument("--all", action="store_true",
                        help="包含归档商品（默认只处理在用商品）")
    args = parser.parse_args()

    from db.session import SessionLocal
    from models.product import Product
    from services import warehouse_service, word_service

    # 2026-12-07：改为「生成的组合词 + 手写清单」合并，
    # 不再单独维护一份会和 SEED_WORDS 漂移的词表。
    combined = list(dict.fromkeys(
        list(RESIDUE_WORDS)
        + list(word_service._style_combinations())
        + list(word_service._REGION_NAMES)
        + ["ins", "kilang", "harga kilang", "keluaran kilang",
           "terus dari kilang", "borong", "stok borong", "jualan borong",
           "jualan terus", "dijual secara borong", "rentas sempadan",
           "merentas sempadan", "yang popular"]))
    pairs = [(word, "remove") for word in combined]

    db = SessionLocal()
    try:
        query = db.query(Product).order_by(Product.id)
        if not args.all:
            query = query.filter(Product.status != "archived")
        products = query.all()

        changed = []
        for product in products:
            title = str(product.title or "")
            if not title:
                continue
            cleaned, removed = word_service.clean_title(title, pairs)
            if not removed or cleaned == title:
                continue
            changed.append((product, title, cleaned, removed))

        print(f"扫描 {len(products)} 件，命中 {len(changed)} 件")
        for product, before, after, removed in changed[:40]:
            print(f"  pid={product.id} acc={product.account_id} "
                  f"status={product.status} 删={removed}")
            print(f"      前: {before[:78]}")
            print(f"      后: {after[:78]}")

        if not changed:
            print("没有需要清理的标题。")
            return 0
        if not args.apply:
            print("")
            print(f"dry-run，未写库。确认后加 --apply（共 {len(changed)} 件）。")
            return 0

        for product, _before, after, _removed in changed:
            # 走项目的乐观并发入口（它内部会 bump_revision）
            warehouse_service.revision_guard(
                db, product, None, action="清理标题残留词")
            product.title = after
            payload = product.payload
            if isinstance(payload, dict):
                from sqlalchemy.orm.attributes import flag_modified
                payload["title"] = after
                flag_modified(product, "payload")
            # 规则 4：自动化结果商品改完必须同步核验版本，否则从结果页消失
            if product.automation_result and product.draft_verified_revision is not None:
                product.draft_verified_revision = int(product.revision or 0)
        db.commit()
        print("")
        print(f"已写库 {len(changed)} 件。")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
