"""入库判定：已经在成品仓库里的商品不能被当成「未处理完成」。

负责人 2026-12-01：「没有处理完成的为什么会出现在自动化结果这里，而且我看
都处理完成了啊为什么还是报错」。

查库实证（run=arun_b07f241df44bae07a88c6aa3，20 件）：

    automation_result        = False   （19 件）
    group_name              = '雨鞋'   （19 件）
    draft_verified_revision == revision
    automation_images      = {completed: true, submitted == requested, failed: 0}

也就是说这 19 件**上一批已经成功入库了**。

根因：`admit_automation_results` 用 `product.automation_result` 当「是否
处理完成」的判据，可这个字段在入库成功时会被置成 False（语义是「不再属于
待入库的自动化结果」）。同一个字段背了两个相反含义：

    入库成功 → automation_result=False → 再点入库 → 判「未处理完成」→ 整批 400

修法：把「已经入库」单独识别成 alreadyIn，不算失败、不重复入库，前端提示
「已经在成品仓库里了」。
"""
from __future__ import annotations

import inspect

from services import warehouse_service


def test_already_in_is_not_treated_as_unfinished():
    src = inspect.getsource(warehouse_service.admit_automation_results)
    # 必须先按 automation_result 拆出 already_in，再做「未核验」判定
    assert "already_in = [" in src
    assert "pending = [product for product in products if product.automation_result]" in src
    # 「未核验」只在 pending 里算，不能波及已入库的
    assert "invalid = [product.id for product in pending" in src
    assert "if not product.automation_result or product.id not in verified_items" not in src


def test_already_in_is_reported_back():
    src = inspect.getsource(warehouse_service.admit_automation_results)
    assert '"alreadyIn"' in src, "必须把已入库的 id 回报给前端，否则用户不知道发生了什么"


def test_all_already_in_returns_success_not_error():
    """全部都已入库时要正常返回，不能抛「都还没处理完成」。"""
    src = inspect.getsource(warehouse_service.admit_automation_results)
    marker = "if already_in:"
    assert marker in src
    # 该分支必须 return，而不是继续往下 raise
    after = src[src.index(marker):]
    assert "return {" in after.split("raise errors.validation")[0]
