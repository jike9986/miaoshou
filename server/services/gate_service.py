"""保存前闸门：标题 review 词 / 主图 OCR 复核（老版两道硬阻断的移植）。

为什么需要这个模块：老版把这两件事做成**保存前的硬阻断**——
`shoe_workflow.prepare_shoe` 抛 "Title requires review before automated
processing"、`product_workflow.prepare_product` 抛「标题清理后仍需要人工复核，
已停止保存」、`shoe_workflow.review_main_images` 抛 "Image classification needs
review; no save performed"。新版只剩「只记录不拦」：`transform_service` 只往
report 里写 needsReview / reviewWords，`warehouse_service.update` 对 review 词
只提示，`save_from_collect_box` 两个都不看。

后果是闸门装错了地方：回写妙手那条路有 `reviewConfirmed` 硬闸
（title_save_service），入仓这条路一道都没有——含需复核词的标题、带中文或
厂家宣传语的主图可以直接进库。

本模块只回答「这件现在能不能过」，**不写任何数据**。阻断还是放行由调用方用
`allow_*` 决定，判定逻辑只有这一份，不会出现「回写有闸、入仓没闸」的分裂。

为什么不把判定塞进 `warehouse_service`：那个文件是入仓主流程，改它等于把闸门
和落库揉在一起，预览 / 批量 / 重试三条路都会被动到。闸门先独立成一层，
调用方在写库前问一次即可。
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from core import errors
from core.constants import MAIN_IMAGE_LIMIT
from core.utils import product_key
from models.product import Product

# 详情图闸门一次最多检查几张。
# 详情图在妙手里最多能挂几十张，OCR 是 CPU 密集的：一次入仓全跑一遍会明显
# 拖慢主流程。取 24 是实测的折中（绝大多数商品详情图 ≤ 20 张，能全覆盖）。
# 超出的部分仍由 `select_translatable_images` 的既有逻辑处理。
DETAIL_GATE_LIMIT = 24

from services import image_review_service, product_service, transform_service

# 三条消息照抄老版措辞：用户和客服都认这几句话，换一种说法等于让排障重新开始。
TITLE_REVIEW_MESSAGE = "标题清理后仍需要人工复核，已停止保存"
IMAGE_REVIEW_MESSAGE = "主图分类需要人工复核，已停止保存"
IMAGE_ALL_REMOVED_MESSAGE = "清理后主图会全部被删掉，已停止保存"
# 详情图没核验过就上架，是违规图混进店铺的主要通道（2026-12-08）。
DETAIL_IMAGE_REVIEW_MESSAGE = (
    "详情图没能完成 OCR 核验（OCR 不可用或部分图取不到），已停止保存；"
    "确认可以跳过核验请勾选「已确认图片」后重试")


def _as_item(info: Any) -> Mapping[str, Any]:
    """闸门只读 info，不接受 None：给它一个空映射比到处判 None 干净。"""
    return info if isinstance(info, Mapping) else {}


def _library(db: Any) -> dict[str, Any]:
    """取词库的 remove / review 两组原词。

    db 允许为 None：闸门在纯函数场景（单测、只读预览）也要能跑。
    那时自己开一个短会话用完就关——不要在模块级持有 Session，
    否则一次请求漏关就会把 SQLite 的写锁带到下一个人身上。
    """
    from services import word_service

    if db is not None:
        return word_service.library(db)
    from db.session import session_scope

    with session_scope() as session:
        return word_service.library(session)


def title_review_gate(info: Any, *, db: Any = None,
                      allow_review: bool = False) -> dict[str, Any]:
    """标题 review 词闸门。

    判定复用 `transform_service.transform_item` 的清理逻辑，不另写一套：
    老版抛错的就是它算出来的 `report["titleCheck"]["needsReview"]`，
    两边各写一份匹配规则迟早会出现「预览说有、入仓说没有」的分歧。

    返回 {blocked, reviewWords, message, cleanedTitle, removedWords,
          needsReview, warnings}

    注意 `needsReview` 与 `blocked` 不是一回事：前者还包含「清理后标题长度不在
    25–255」这一项，而长度由标题保存的硬闸（title_save_service）和 pre_save_check
    自己管。这里只按 review 词阻断，长度问题进 warnings，不重复拦。
    """
    item = _as_item(info)
    library = _library(db)
    _result, report = transform_service.transform_item(item, title_words=library)
    check = report.get("titleCheck") or {}
    review_words = [str(word) for word in (check.get("reviewWords") or []) if str(word)]
    warnings = [str(text) for text in (report.get("warnings") or [])]
    # 放行时消息留空：调用方拿 message 当「为什么被拦」用，放行还带一句话会误导
    blocked = bool(review_words) and not allow_review
    return {
        "blocked": blocked,
        "reviewWords": review_words,
        "message": TITLE_REVIEW_MESSAGE if blocked else "",
        "reason": "review" if blocked else "",
        "cleanedTitle": str(check.get("after") or ""),
        "removedWords": [str(word) for word in (check.get("removedWords") or [])],
        "needsReview": bool(check.get("needsReview")),
        "warnings": warnings,
    }


def main_image_gate(info: Any, *, allow_review: bool = False,
                    limit: int = MAIN_IMAGE_LIMIT,
                    retry: bool = False) -> dict[str, Any]:
    """主图 OCR 闸门（老版 `review_main_images`）。

    返回 {blocked, removeIndexes, needsReview, message, reason, imageCount,
          keptCount, rows, warnings}

    取图口径照抄 `product_service.main_images`：只认 http(s)、去重、截到 9 张。
    老版直接用 `item["imgUrls"]` 原数组，那样空串 / 非 URL 元素会让
    `len(rows) != min(len(images), 9)` 恒成立，整批商品都会被判「需复核」。
    """
    item = _as_item(info)
    images = product_service.main_images(item, limit=limit)
    expected = min(len(images), limit)
    if not images:
        # 没有主图不是这道闸门的事（pre_save_check 规则 5 已经拦了），
        # 这里再报一次「全部被删掉」只会让人以为图被 OCR 删没了。
        return {"blocked": False, "removeIndexes": [], "needsReview": [],
                "message": "", "reason": "", "imageCount": 0, "keptCount": 0,
                "rows": [],
                "warnings": ["商品没有可识别的主图（只认 http/https 地址），主图闸门跳过"]}

    rows = image_review_service.analyze(images, limit=limit, retry=retry)

    # 老版口径：行数对不上、任一行 error、任一行 action == "review" 都算分类不完整。
    # 行数对不上通常是 OCR 中途挂了或上游图取不到，那种结果不能当「没问题」。
    needs_review: list[dict[str, Any]] = []
    remove_indexes: list[int] = []
    for row in rows:
        action = str(row.get("action") or "review")
        index = int(row.get("index") or 0)
        if action == "remove":
            remove_indexes.append(index)
        # action 缺失按 review 处理，与 image_review_service.summarize 的口径一致
        if row.get("error") or action == "review":
            needs_review.append({
                "index": index,
                "url": str(row.get("url") or ""),
                "action": action,
                "reason": str(row.get("reason") or ""),
            })

    incomplete = len(rows) != expected
    warnings: list[str] = []
    if incomplete:
        warnings.append(f"主图识别只返回 {len(rows)} 行，应为 {expected} 行")
    for row in needs_review:
        warnings.append(f"第 {row['index']} 张主图待复核：{row['reason'] or row['action']}")

    removed = set(remove_indexes)
    kept = [url for index, url in enumerate(images, start=1) if index not in removed]

    if incomplete or needs_review:
        blocked = not allow_review
        message = IMAGE_REVIEW_MESSAGE if blocked else ""
        reason = "review" if blocked else ""
    elif not kept:
        # 「全部被删掉」不吃 allow_review：人工确认「这些复核项我看过了」不等于
        # 同意把主图清空。老版这里是无条件抛错，保持同样强度。
        blocked = True
        message = IMAGE_ALL_REMOVED_MESSAGE
        reason = "allRemoved"
    else:
        blocked, message, reason = False, "", ""

    return {
        "blocked": blocked,
        "removeIndexes": remove_indexes,
        "needsReview": needs_review,
        "message": message,
        "reason": reason,
        "imageCount": len(images),
        "keptCount": len(kept),
        "rows": rows,
        "warnings": warnings,
    }


def detail_image_gate(info: Any, *, limit: int = DETAIL_GATE_LIMIT,
                      retry: bool = False) -> dict[str, Any]:
    """详情图 OCR 闸门：把判为 remove 的详情图从 `notes` 里摘掉。

    ## 为什么需要这道闸（2026-12-08 实测）

    原来只有 `main_image_gate` 会真正删图（`_drop_main_images` 改 `imgUrls`），
    详情图虽然也在 `select_translatable_images` 里跑了 OCR，但那里的 `remove`
    **只表示「不提交翻译」**，原图仍留在商品里。

    现场证据（生产库 id=466 Csupershop，详情图 8 张）：

        🔴remove  疑似厂家宣传：ODM
        🔴remove  疑似厂家宣传：ODM

    这两张判了 remove 的图至今挂在商品上，会跟着上架。
    负责人「产品上架店铺一直违规」的直接原因之一就在这里。

    另外详情图里的中文图、1688 水印图同理 —— 判了 remove 却没人删。

    返回 {removeUrls, imageCount, warnings, rows}。`removeUrls` 由调用方
    从 `notes` HTML 里删（`warehouse_service._drop_detail_images`）。
    """
    from services import image_review_service, pre_save_check

    notes = ""
    if isinstance(info, dict):
        notes = str(info.get("notes") or "")
    elif hasattr(info, "get"):
        notes = str(info.get("notes") or "")
    urls = pre_save_check.extract_detail_image_urls(notes)
    if not urls:
        return {"removeUrls": [], "imageCount": 0, "rows": [], "warnings": []}

    # 详情图可能几十张，闸门只认前 limit 张：OCR 是 CPU 密集的，
    # 一次入仓把 50 张全跑一遍会拖慢主流程。超出的部分留给
    # select_translatable_images 的既有逻辑（那里本来就会跑）。
    target = urls[:limit]
    warnings: list[str] = []
    if len(urls) > limit:
        warnings.append(f"详情图共 {len(urls)} 张，闸门只检查前 {limit} 张")

    try:
        rows = image_review_service.analyze(target, limit=len(target), retry=retry)
    except Exception as exc:  # noqa: BLE001
        # ## OCR 失败必须阻断，不能静默放行（2026-12-08 负责人口径）
        #
        # 负责人原话：「OCR 一挂就不能处理啊」。
        #
        # 原来这里 return 空 removeUrls + 一条 warning，等于「没查出问题 = 没问题」
        # —— 图根本没被看过就上架了，这正是违规图混进去的通道之一。
        # 现在按 `error=True` 返回，由 `pre_save_gate` 转成 block，
        # 调用方可用 `allow_image_review=True` 显式放行（人工确认过）。
        return {"removeUrls": [], "imageCount": len(urls), "rows": [],
                "error": True,
                "warnings": [f"详情图 OCR 不可用，无法确认图是否合规：{exc}"]}

    # 任一行 error（单图取不到/超时）同样算「没确认过」：不能因为 9 张里
    # 8 张正常就认为第 9 张也没问题。
    failed = [row for row in rows if row.get("error")]
    if failed:
        return {"removeUrls": [], "imageCount": len(urls), "rows": rows,
                "error": True,
                "warnings": [f"详情图有 {len(failed)} 张 OCR 失败，无法确认是否合规"]}

    remove_urls = [str(row.get("url") or "") for row in rows
                   if str(row.get("action") or "") == "remove"]
    remove_urls = [u for u in remove_urls if u]
    if remove_urls:
        warnings.append(f"详情图检出 {len(remove_urls)} 张违规图，已自动剔除")
    return {"removeUrls": remove_urls, "imageCount": len(urls),
            "rows": rows, "warnings": warnings}


def pre_save_gate(db: Any, info: Any, *, allow_title_review: bool = False,
                  allow_image_review: bool = False, skip_images: bool = False,
                  retry_ocr: bool = False) -> dict[str, Any]:
    """合并三道闸门（标题 / 主图 / 详情图）。

    返回 {ok, blocks: [{gate, message}], warnings: [...], title, images, detail}

    blocks 只收真正阻断的项，调用方拿它决定「拒绝入仓」；warnings 收「放行了
    但你该知道」的项（比如 allow_* 放行后仍然存在的复核词、OCR 漏行）。
    两者分开是因为前端要能区分「红」和「黄」。
    """
    title = title_review_gate(info, db=db, allow_review=allow_title_review)
    if skip_images:
        images = {"blocked": False, "removeIndexes": [], "needsReview": [],
                  "message": "", "reason": "", "imageCount": 0, "keptCount": 0,
                  "rows": [], "warnings": [], "skipped": True}
        detail = {"removeUrls": [], "imageCount": 0, "rows": [], "warnings": [],
                  "skipped": True}
    else:
        images = main_image_gate(info, allow_review=allow_image_review, retry=retry_ocr)
        detail = detail_image_gate(info, retry=retry_ocr)


    blocks: list[dict[str, Any]] = []
    warnings: list[str] = []
    if title["blocked"]:
        blocks.append({"gate": "titleReview", "message": title["message"]})
    elif title["reviewWords"]:
        # 放行也要说清楚放了什么：这批商品是带着复核词进库的
        warnings.append("标题命中需复核词（已确认放行）：" + "、".join(title["reviewWords"]))
    if images["blocked"]:
        blocks.append({"gate": "imageReview" if images["reason"] != "allRemoved"
                       else "imageCleanup", "message": images["message"]})
    elif images["needsReview"]:
        warnings.append("主图 OCR 待复核（已确认放行）：第 "
                        + "、".join(str(row["index"]) for row in images["needsReview"])
                        + " 张")

    # 详情图 OCR 没确认过 → 阻断（除非调用方显式 allow_image_review）。
    # 理由同主图闸门：没看过不等于没问题。`allow_image_review=True` 是
    # 运营确认「这些我看过了」之后才用的放行开关。
    if (detail or {}).get("error"):
        if allow_image_review:
            warnings.append("详情图 OCR 不可用（已确认放行，图未核验）")
        else:
            blocks.append({"gate": "detailImageReview",
                           "message": DETAIL_IMAGE_REVIEW_MESSAGE})

    # transform_service 自己产出的告警已经是完整句子，有的还以「标题」开头；
    # 一律加前缀会得到「标题：标题命中需复核词」，看着像程序拼错了。
    def _tag(prefix: str, text: Any) -> str:
        body = str(text)
        return body if body.startswith(prefix) else f"{prefix}：{body}"

    warnings.extend(_tag("标题", text) for text in title.get("warnings") or [])
    warnings.extend(_tag("主图", text) for text in images.get("warnings") or [])
    warnings.extend(_tag("详情图", text) for text in (detail or {}).get("warnings") or [])

    return {"ok": not blocks, "blocks": blocks, "warnings": warnings,
            "title": title, "images": images, "detail": detail}


def load_info(db: Any, *, warehouse_id: Any = None, detail_id: Any = None,
              shop_id: Any = None,
              operator_id: int | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """取一件商品的 info（闸门的输入），返回 (info, identity)。

    先查仓库：已入仓的商品不必再调上游，一次闸门检查不该产生网络请求。
    仓库里没有才按 detailId + shopId 去妙手拉——那正是前端最需要它的场景
    （入仓前先问一次「这件能不能过」，此时商品还不在库里）。
    """
    ident = str(warehouse_id or "").strip()
    if ident:
        from services import warehouse_service

        product = warehouse_service.resolve_product(db, ident)
        warehouse_service._assert_member_product_access(db, product, operator_id)
        payload = product.payload if isinstance(product.payload, dict) else {}
        if not payload:
            # 老库 / 手工建的行可能只有展示字段，用它们拼一份够闸门用的最小 info
            payload = {"title": str(product.title or ""),
                       "imgUrls": list(product.images or [])}
        return dict(payload), {"source": "warehouse", "warehouseId": str(product.id),
                               "detailId": str(product.detail_id or ""),
                               "shopId": str(product.shop_id or "")}

    detail = str(detail_id or "").strip()
    shop = str(shop_id or "").strip()
    if not detail or not shop:
        raise errors.validation(
            "请给出 warehouseId，或同时给出 detailId 与 shopId", field="warehouseId")

    key = product_key(detail, shop)
    row = (db.query(Product)
           .filter(Product.warehouse_key == key, Product.deleted_at.is_(None))
           .one_or_none())
    if row is not None:
        from services import warehouse_service

        warehouse_service._assert_member_product_access(db, row, operator_id)
        if isinstance(row.payload, dict) and row.payload:
            return dict(row.payload), {"source": "warehouse", "warehouseId": str(row.id),
                                       "detailId": detail, "shopId": shop}

    from services import account_service
    from services.miaoshou import MiaoshouError

    account, client = account_service.client_for(db)
    try:
        response = client.shop_detail(detail, shop)
    except MiaoshouError as exc:
        raise account_service.map_upstream_error(exc) from None
    finally:
        client.close()
    info = product_service.detail_block(response)["info"]
    if not info:
        raise errors.not_found(f"上游查无明细 {detail}", detailId=detail, shopId=shop)
    return dict(info), {"source": "upstream", "warehouseId": "",
                        "detailId": detail, "shopId": shop,
                        "accountId": str(account.id)}
