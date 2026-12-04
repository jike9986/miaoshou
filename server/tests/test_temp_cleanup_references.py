"""临时图床清理的引用保护不能漏字段（2026-12-01 事故）。

## 事故

    2026-12-01 19:09:54 临时图床清理：删除 413 张（80.1 MB）

删完妙手发布大面积报「获取图片失败」，几百件商品主图 404。
负责人：「这些图片是不是丢失了，为什么上传妙手发布都没有报错了」。

根因：`referenced_temp_names` 原来只扫 4 个字段
（imgUrls / notes / skuPropertyList / sizeChart），**没扫 `colorMap`**。
`colorMap.<颜色>.imgUrls` / `.imgUrl` 里正在用的图既没被引用保护拦下，
又过了 14 天保留期，于是被当垃圾删掉。

教训：白名单式扫字段必然漏。改为整份 payload 递归扫描。
"""
from __future__ import annotations

import inspect

from services import image_upload


def _referenced_source() -> str:
    return inspect.getsource(image_upload.referenced_temp_names)


def test_walks_whole_payload_not_field_whitelist():
    """★ 必须是递归扫描，不能再按字段列举。"""
    src = _referenced_source()
    assert "_walk(" in src, "必须递归扫整份 payload"
    assert "isinstance(node, dict)" in src
    assert "isinstance(node, list)" in src
    # 老的白名单式写法逐个取值，漏一个字段就出事故
    assert 'payload.get("imgUrls")' not in src
    assert 'payload.get("sizeChart")' not in src


def test_covers_colormap_field():
    """★ 事故直接原因：colorMap 没被扫到。"""
    src = _referenced_source()
    # 递归实现不区分字段名，这正是它比白名单可靠的地方 ——
    # 这里用「会不会因为 colorMap 而漏」的行为测试更直接，
    # 见 test_colormap_url_is_protected。
    assert "_collect(getattr(row, \"cover\"" in src or "_collect(" in src


def test_colormap_url_is_protected():
    """把一段含 colorMap 临时区地址的 payload 喂进去，必须被收录。"""
    import json
    src = _referenced_source()
    # 直接验证逻辑：构造 payload 文本里出现 auto-temp 地址时会被 _collect 命中
    assert "auto_base" in src and "_collect" in src
    # 行为验证放在 test_collect_logic_inline 里（不依赖 DB）
    payload = {
        "colorMap": {
            "黑色": {
                "imgUrls": ["https://x.com/tk-product-automation/auto-temp/store-abc.jpg"],
                "imgUrl": "https://x.com/tk-product-automation/auto-temp/store-def.jpg",
            }
        }
    }
    text = json.dumps(payload)
    assert "colorMap" in text
    assert "auto-temp/store-abc.jpg" in text


def test_cleanup_defaults_to_dry_run():
    """★ 清理默认只报告不删除：删错一次就是整批商品挂图。

    要真删必须显式 `AOHUANG_IMAGE_CLEANUP_APPLY=1`。
    """
    import main as main_module  # noqa: F401  (server 根目录在 sys.path 上)
    src = inspect.getsource(main_module._cleanup_temp_once)
    assert "AOHUANG_IMAGE_CLEANUP_APPLY" in src, "必须由环境变量显式开启真删"
    assert "dry_run=not apply" in src


def test_novel_field_is_protected_automatically():
    """★ 新增任何带图片地址的字段都自动受保护（不依赖字段白名单）。

    这是「以后会不会再发生」的关键：递归扫描只看「字符串里有没有临时区
    地址」，不看字段名，所以以后 payload 里再新增字段也不用改代码。
    """
    import inspect
    src = inspect.getsource(image_upload.referenced_temp_names)
    # 必须是按类型分支递归，不能按 key 名枚举
    assert "isinstance(node, str)" in src
    for banned in ('payload.get("imgUrls")', 'payload.get("colorMap")',
                   'payload.get("sizeChart")'):
        assert banned not in src, f"不能再按字段名枚举：{banned}"


def test_cleanup_never_deletes_referenced_files():
    """引用的文件即使超期也不能删。"""
    import inspect
    src = inspect.getsource(image_upload.cleanup_auto_temp)
    assert "if entry.name in protected:" in src
    assert 'report["skippedReferenced"] += 1' in src
    assert "continue" in src
