"""验证受限分组过滤的方向与数字（修正版）。

## 上一版我把方向算反了

`group_access.visible_group_ids()` 返回的是**受限**分组 ID（学员**看不到**的），
所以正确用法是 `notin_`。我上一版探针写成 `in_`，算出「list 口径 = 19 件」，
把结论讲反了。

## 正确口径（负责人 2026-12-01 纠正）

> 不是学员是这三个隐藏的看不到应该是480能看到

    受限分组 group 1/2/3 = 3 + 6 + 10 = 19 件   ← 学员看不到
    其余商品                              = 480 件  ← 学员应该能看到

界面显示「全部 499」= 480 + 19，多算了受限那 19 件。
"""
from __future__ import annotations

import os

import psycopg
from sqlalchemy import text

from db.session import SessionLocal  # noqa: E402
from models.operator import Operator  # noqa: E402
from models.product import Product  # noqa: E402
from services import group_access, operator_service  # noqa: E402
from services.warehouse_service import (  # noqa: E402
    _apply_visible_groups, _scope_member_products, active_query, stats,
)

u = os.environ["AOHUANG_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

db = SessionLocal()
try:
    restricted = group_access.restricted_group_ids(db)
    print(f"受限分组（学员不可见） = {sorted(restricted)}")

    with psycopg.connect(u) as c:
        print("\n=== 各分组商品数 ===")
        rows = c.execute("""
            select group_id, count(*) from products
            where automation_result = false group by 1 order by 2 desc
        """).fetchall()
        hidden_total = 0
        shown_total = 0
        for gid, n in rows:
            hidden = gid in restricted
            if hidden:
                hidden_total += n
            else:
                shown_total += n
            print(f"  group={str(gid):5} {n:4} 件  {'← 受限，学员看不到' if hidden else ''}")
        print(f"\n  受限合计 = {hidden_total} 件")
        print(f"  可见合计 = {shown_total} 件")

    print("\n=== 学员视角 ===")
    for op in db.query(Operator).all():
        if operator_service.role_of(op) != operator_service.ROLE_MEMBER:
            continue
        scoped = _scope_member_products(
            db, active_query(db).filter(Product.automation_result.is_(False)), op.id)
        before = scoped.count()
        after = _apply_visible_groups(db, scoped, op.id).count()
        s = stats(db, operator_id=op.id)
        print(f"  op={op.id} {str(op.name or '')[:12]:12}")
        print(f"     修复前 stats = {before} 件")
        print(f"     修复后 stats = {s['totalProducts']} 件   (期望 {after})")
        ok = "OK" if s["totalProducts"] == after else "FAIL"
        print(f"     [{ok}] 与列表口径一致")
finally:
    db.close()
