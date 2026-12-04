"""1688 货源链接：入仓保存 / 读回 / 有效性检查。

## 为什么需要这个模块（2026-11-20 负责人提出）

载体机制（`carrier_service.py`）会给每件待发布的商品造一个「空壳」，
空壳的 1688 采购链接来自**链接池轮换**（`take_link()` 挑最闲的一条）——
跟这件商品真实的货源毫无关系。用成品数据覆盖空壳后，标题/图/价/SKU 全对，
**但采购链接还是空壳自己那条**。店铺出单后采购员照着错误链接买货。

负责人原话：「店铺出单采购是最开始载体的链接而不是成品仓库的 1688 链接，
导致我需要去重新复制链接重新弄。」

## 实测出来的三个事实（决定了这个模块怎么写）

1. **成品 payload 里从来没有货源字段**。实测生产库 532 件商品，0 件有
   `sourceList` / `sourceItemId` / `oriItemId` —— 全是空。
2. **妙手接口也不返回链接**。调 `get_shop_collect_item_info`，返回里只有
   `originPrice`（采购价数字），没有任何 1688 链接字段。
3. **采集箱原件多数已删**。多件商品直接报「该产品在采集箱中已被删除」。

结论：**入仓那一刻是唯一能拿到链接的时机**，之后再无补救。所以
`capture_from_box_row()` 必须在 `save_from_collect_box` 里调用。

## 字段约定

存进 `Product.payload`，供后续载体生成直接取用：

    payload["sourceItemId"]   1688 offer id，纯数字（如 "620123456789"）
    payload["sourceUrl"]      标准商品页（https://detail.1688.com/offer/<id>.html）
    payload["sourceTitle"]    货源标题（人工核对时有用）
    payload["sourceCapturedAt"]  抓取时间戳

`sourceUrl` 是**用户可改**的（负责人要求「老师可以修改」），所以
`normalize_source_url()` 要能接受各种写法：裸 offer id、带参数的分享链接、
`m.1688.com` 移动端链接等。
"""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterable, Mapping
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger("aohuang.source_link")

# 标准商品页模板。1688 的 detail.1688.com/offer/<id>.html 是长期稳定的形式。
OFFER_URL_TEMPLATE = "https://detail.1688.com/offer/{offer}.html"

# 来源标记归一：上游 `source` 字段大小写不统一（1688 / 1688.com / 1688CN 混着来）
_SOURCE_1688 = {"1688", "1688.com", "1688cn", "alibaba1688", "alibaba"}

# offer id：1688 的是 9~15 位数字（实测都在 10~13 位）
_OFFER_ID_RE = re.compile(r"^\d{6,16}$")
# 从任意 URL 里抠 offer id：/offer/123456.html 是最常见形式
_URL_OFFER_RE = re.compile(r"/offer/(\d{6,16})(?:\.html|/|$)", re.IGNORECASE)
# 查询参数里的 offerId=（分享链接常见）
_QUERY_OFFER_RE = re.compile(r"[?&](?:offerId|offer_id|id)=(\d{6,16})", re.IGNORECASE)


def is_1688_source(value: Any) -> bool:
    """这个 `source` 标记算不算 1688。"""
    return str(value or "").strip().lower() in _SOURCE_1688


def extract_offer_id(value: Any) -> str:
    """从任意写法里抠出 1688 offer id；抠不到返回空串。

    接受：
        620123456789                          裸 id
        https://detail.1688.com/offer/620123456789.html
        https://m.1688.com/offer/620123456789.html?spm=...
        https://detail.1688.com/offer/620123456789.html?offerId=620123456789
        620123456789.html                     只有文件名
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if _OFFER_ID_RE.match(text):
        return text
    for pattern in (_URL_OFFER_RE, _QUERY_OFFER_RE):
        found = pattern.search(text)
        if found:
            return found.group(1)
    # 最后一个兜底：纯文件名形态的 "620123456789.html"
    head = text.split(".", 1)[0]
    if _OFFER_ID_RE.match(head):
        return head
    return ""


def normalize_source_url(value: Any) -> str:
    """把各种写法归一成标准商品页；认不出来返回空串（调用方据此拒绝保存）。"""
    offer = extract_offer_id(value)
    if offer:
        return OFFER_URL_TEMPLATE.format(offer=offer)
    # 不是 1688 的链接原样返回（负责人可能贴了别的采购渠道）
    text = str(value or "").strip()
    if text.startswith("https://") or text.startswith("http://"):
        return text
    return ""


def _is_1688_host(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host == "1688.com" or host.endswith(".1688.com")


def capture_from_box_row(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """从采集箱行（或 shop_detail 返回）里抽出货源信息。

    返回 `{}` 表示这行没有货源 —— 调用方**不要**写空字段进 payload，
    免得以后分不清「没抓到」和「抓到了但是空」。

    上游结构（实测 2026-11-21）：

        row = {
          "title": "…",
          "sourceList": [
            {"source": "1688", "sourceItemId": "717267894593",
             "sourceItemUrl": "http://detail.1688.com/offer/717267894593.html"}
          ],
        }

    ## `sourceItemUrl` 这个字段名是关键

    第一版只认 `sourceItemId` / `sourceUrl` / `url`，结果在真实数据上
    **永远抓不到链接** —— 妙手用的键是 `sourceItemUrl`。
    实测公共采集箱 `editCommonCollectBoxDetail.sourceList[0]`：

        sourceItemId  = 717267894593
        source        = 1688
        sourceItemUrl = http://detail.1688.com/offer/717267894593.html

    所以这里把 `sourceItemUrl` 放在候选里，并且**优先用它**（它才是 URL，
    `sourceItemId` 只是数字）。
    """
    if not isinstance(row, Mapping):
        return {}
    title = str(row.get("title") or "").strip()
    for source in (row.get("sourceList") or []):
        if not isinstance(source, Mapping):
            continue
        if not is_1688_source(source.get("source")):
            continue
        # sourceItemUrl 是妙手真实字段名，必须排在前面。
        raw = (source.get("sourceItemUrl") or source.get("sourceUrl")
               or source.get("url") or source.get("sourceItemId") or "")
        offer = extract_offer_id(raw)
        url = normalize_source_url(raw)
        if not url:
            continue
        captured: dict[str, Any] = {
            "sourceUrl": url,
            "sourceCapturedAt": time.time(),
        }
        if offer:
            captured["sourceItemId"] = offer
        if title:
            captured["sourceTitle"] = title
        return captured
    return {}


def capture_from_payload(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """从已有 payload 里回收货源（`sourceList` 等历史字段）。

    给「补录历史数据」用。注意这是最后手段 —— 实测 532 件全都没有，
    因为入仓时根本没存。真正的修复是让新入仓的商品存下来。
    """
    if not isinstance(payload, Mapping):
        return {}
    for source in (payload.get("sourceList") or []):
        if not isinstance(source, Mapping):
            continue
        if not is_1688_source(source.get("source")):
            continue
        raw = (source.get("sourceItemId") or source.get("sourceUrl")
               or source.get("url") or "")
        url = normalize_source_url(raw)
        if url:
            return {"sourceUrl": url,
                    **({"sourceItemId": extract_offer_id(raw)}
                       if extract_offer_id(raw) else {})}
    for key in ("sourceItemId", "oriItemId", "sourceUrl"):
        raw = str(payload.get(key) or "").strip()
        if not raw:
            continue
        url = normalize_source_url(raw)
        if url:
            return {"sourceUrl": url,
                    **({"sourceItemId": extract_offer_id(raw)}
                       if extract_offer_id(raw) else {})}
    return {}


def attach_source(payload: dict[str, Any], source: Mapping[str, Any]) -> bool:
    """把货源信息写进 payload（就地改）；返回是否写入了新东西。

    只补**缺的**字段：已有 `sourceUrl` 时不覆盖 —— 那是用户手动改过的，
    比采集箱里的自动抓取值可信。
    """
    if not isinstance(payload, dict) or not source:
        return False
    changed = False
    for key, value in source.items():
        if not value:
            continue
        if payload.get(key):
            continue
        payload[key] = value
        changed = True
    return changed


def capture_from_common_box(client: Any, common_detail_id: Any) -> dict[str, Any]:
    """从**公共采集箱**取一件商品的 1688 货源链接。

    ## 为什么必须走这条（2026-11-21 实测）

    店铺采集箱那侧**完全没有**货源信息：

      · `collect_box_list` 行里的 `sourceItemId`/`sourceId` —— 账号 8 的 49 条全是 None
      · `shop_detail` 返回 26 个字段，递归扫描 0 命中
        （`brandId brandName cid detailId editModel imgUrls notes oriTitle
          packageHeight packageLength packageWidth productAttributes
          productCertifications productIds shopId site sizeChart sizeChartType
          skuMap skuPropertyList title weight` …）

    但**公共采集箱**有，而且 100% 覆盖（账号 8 抽样 12/12 全中）：

        common_box_detail(commonCollectBoxDetailId)
          → editCommonCollectBoxDetail.sourceList[0]
              sourceItemId  = 717267894593
              source        = 1688
              sourceItemUrl = http://detail.1688.com/offer/717267894593.html

    而每条采集箱行里都有 `commonCollectBoxDetailId`，所以链路是通的。

    ## 成本

    每条一次上游请求。实测 12 条 13.2 秒 → 49 条约 54 秒。
    所以调用方必须**按需**调用（入仓时逐件补），不要在列表接口里批量拉。

    返回 `{}` 表示这件商品查不到货源；不要写空字段进 payload。
    """
    if client is None or not common_detail_id:
        return {}
    try:
        response = client.common_box_detail(common_detail_id)
    except Exception:  # noqa: BLE001
        # 公共采集箱取不到不该阻断入仓 —— 货源链接是附加信息
        return {}
    data = (response or {}).get("data") or {}
    edit = data.get("editCommonCollectBoxDetail") or {}
    if not isinstance(edit, Mapping):
        return {}
    captured = capture_from_box_row(edit)
    if captured:
        # 用公共采集箱里的标题兜底：店铺侧标题可能被机翻过，
        # 而货源信息里记的应当是原始中文标题。
        original = str(edit.get("title") or "").strip()
        if original:
            captured.setdefault("sourceTitle", original)
    return captured


def source_url_of(payload: Mapping[str, Any] | None) -> str:
    """取 payload 里的货源链接（没有就返回空串）。"""
    if not isinstance(payload, Mapping):
        return ""
    text = str(payload.get("sourceUrl") or "").strip()
    if text:
        return text
    return normalize_source_url(payload.get("sourceItemId"))


def source_urls_of(payloads: Iterable[Mapping[str, Any] | None]) -> list[str]:
    """批量取货源链接，去重保序。给载体重建用。"""
    seen: list[str] = []
    for payload in payloads:
        url = source_url_of(payload)
        if url and url not in seen:
            seen.append(url)
    return seen


# --- 公共采集箱：覆盖已认领商品的货源链接 -----------------------------------
#
# **2026-11-20 实测确认的唯一可行路径。**
#
# 负责人指出两件关键事实：
#   1. 载体是「生成一个然后一直复制」，不是每次重新采集；
#   2. 一个妙手账号**每天只能采集 10 个产品** —— 靠重新采集换链接根本不够用。
# 所以必须「覆盖链接」而不是「重新采集」。
#
# 实测结论（三处接口我都试过）：
#
#   公共采集箱 `edit_common_collect_box_detail`   → ✅ 能改 sourceList
#        写入 826406158136 后回读一致，且**不消耗采集配额**（不是 fetch_item）
#   店铺采集箱 `save_shop_collect_item_info`      → ❌ 传 sourceList 返回 success
#        但回读是 null，上游直接忽略
#   `get_shop_collect_item_info`                 → 根本没有 sourceList 字段
#
# 所以正确顺序是：**先在公共箱把链接改对，再复制/认领到店铺。**

# 公共箱 stock 上限（实测 99999，超过就整单被拒：
# 「editCommonCollectBoxDetail.stock 不能大于 99999」）
COMMON_BOX_STOCK_CAP = 99999
# 上游对 sourceAttrs[*].value 的硬上限。
#
# 2026-11-30 实测：`editCommonCollectBoxDetail.sourceAttrs[21].value 长度不能
# 超过255个字符` 一天报了 102 次，每次都让整件的货源链接覆盖失败。那件商品
# 的公共箱载体是**以前采集的**，某条规格值超长（拼色/拼款描述被塞了整段
# 话术）。我们只改 sourceList，根本不该碰 sourceAttrs —— 但 edit 是整份
# 回写，上游会把整份都校验一遍，于是老脏数据把新写入一起拦死。
#
# 夹到 255 而不是拒绝：商品本身的标题/图/价都还是对的，链接写不进去只是
# 缺货源对齐，不该让整件认领失败。
COMMON_BOX_ATTR_VALUE_MAX = 255

# 上游对 `editCommonCollectBoxDetail.imgUrls` 的硬上限（2026-12-03 实测）。
#
# 现场（负责人：「为什么会报错，这些报错的全部修好」）：
#
#     写入货源链接失败：妙手接口失败 [fail]：
#     editCommonCollectBoxDetail.imgUrls 数组元素个数不能超过15个
#
# 一天报了 **3703 次**，平均每件商品撞 15 次，认领一件就要 6 秒以上，
# 界面上进度一直是 0。
#
# 扫 50 个公共箱载体，**27 个（54%）超限**：
#     (4137753973, imgUrls=10, notes里29张图)
#     (4137744789, imgUrls=27, notes里16张图)
#     (4137236100, imgUrls=18, notes里23张图)
#
# 注意第一例：imgUrls 只有 10 张没超，但 notes 里的 29 张图也被上游
# 一起算进这个上限。所以**两个位置要一起管**。
COMMON_BOX_IMAGE_MAX = 15

# 上游对 `weight` 的精度上限：小数位不能超过 2 位。
# 2026-12-03 实测一天 100 次「editCommonCollectBoxDetail.weight
# 小数位数不能超过2位」，50 个载体里 8 个脏值（0.185 这种）。
COMMON_BOX_WEIGHT_DECIMALS = 2

# `notes` 是详情 HTML，里面每个 `<img ...>` 都占一个图片名额。
# 用非贪婪匹配到 `>`，不跨越标签边界。
_NOTES_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)


def _clamp_image_urls(edit: dict[str, Any]) -> int:
    """把 imgUrls 压到 15 张以内，返回砍掉的张数。

    为什么要砍而不是拒绝：这些载体是**以前采集的**，图片多是因为当年
    详情图被塞进主图位。我们只想改 `sourceList`（货源链接），但 edit 是
    整份回写、上游整份校验，老脏数据把新写入一起拦死了。

    保留前 15 张（顺序有意义：首图是封面），后面的丢掉。丢的是载体副本的
    主图位，商品本身在成品仓库里的图不受影响。
    """
    urls = edit.get("imgUrls")
    if not isinstance(urls, list) or len(urls) <= COMMON_BOX_IMAGE_MAX:
        return 0
    dropped = len(urls) - COMMON_BOX_IMAGE_MAX
    edit["imgUrls"] = urls[:COMMON_BOX_IMAGE_MAX]
    return dropped


def _clamp_notes_images(edit: dict[str, Any]) -> int:
    """把 notes 里的 `<img>` 压到 15 张以内，返回砍掉的张数。

    `notes` 是详情 HTML。上游把里面的图**也**计入 imgUrls 那个 15 张上限
    （实测：imgUrls=10 + notes=29 张 → 报「不能超过15个」）。

    只删多出来的 `<img>` 标签，标签之外的文案原样保留 —— 整段丢掉会变成
    另一种事故（描述页变空白）。
    """
    notes = edit.get("notes")
    if not isinstance(notes, str) or not notes:
        return 0
    tags = list(_NOTES_IMG_TAG.finditer(notes))
    if len(tags) <= COMMON_BOX_IMAGE_MAX:
        return 0
    dropped = len(tags) - COMMON_BOX_IMAGE_MAX
    # 从后往前删，避免前面的位移影响后面的位置
    for match in reversed(tags[COMMON_BOX_IMAGE_MAX:]):
        notes = notes[:match.start()] + notes[match.end():]
    edit["notes"] = notes
    return dropped


def _clamp_weight(edit: dict[str, Any]) -> bool:
    """把 weight 的小数位夹到 2 位，返回是否改动。

    `0.185` → `0.19`。

    用 Decimal + ROUND_HALF_UP 而不是 float 的 `f"{x:.2f}"`：
    float 是二进制浮点，0.185 存的是 0.18499999...，直接格式化会得到
    0.18（银行家舍入 + 表示误差），重量会系统性偏轻。称重类数据宁可
    四舍五入到 0.19，也不能让每件都少算。
    """
    weight = edit.get("weight")
    if not isinstance(weight, (int, float)) or isinstance(weight, bool):
        return False
    raw = Decimal(str(weight))
    quantum = Decimal(1).scaleb(-COMMON_BOX_WEIGHT_DECIMALS)
    rounded = raw.quantize(quantum, rounding=ROUND_HALF_UP)
    if rounded == raw:
        return False
    edit["weight"] = float(rounded)
    return True


def sanitize_common_box_edit(edit: dict[str, Any], *,
                             common_detail_id: Any = None) -> dict[str, int]:
    """把整份 `editCommonCollectBoxDetail` 收敛到上游能接受的范围。

    ## 为什么需要这个函数（2026-12-03）

    负责人：「为什么会报错，这些报错的全部修好」。

    一天之内三类校验错误：

        3703 次  imgUrls 数组元素个数不能超过15个
         102 次  sourceAttrs[21].value 长度不能超过255个字符
         100 次  weight 小数位数不能超过2位

    它们**都不是**我们这条链路产生的数据问题 —— 载体是以前采集进来的老
    脏数据。但我们改货源链接是「整份回写」，上游会把整份都校验一遍，
    于是老数据把新写入一起拦死，每件商品重试十几轮，认领慢到像卡死。

    之前只有 `_clamp_attr_values` 管了规格值，另外三类没人管。现在统一在
    这里收口，**任何回写公共箱的路径都必须先过这个函数**。

    返回各类改动的统计（用于日志），不抛异常 —— 收敛失败也要让调用方
    带着原始错误往上走，而不是在这里吞掉。
    """
    stats = {
        "imgUrls": _clamp_image_urls(edit),
        "notes": _clamp_notes_images(edit),
        "attrs": _clamp_attr_values(edit),
        "weight": 1 if _clamp_weight(edit) else 0,
    }
    if any(stats.values()):
        logger.warning(
            "公共箱 %s 载体字段超限已收敛：imgUrls砍%d张 notes砍%d张 "
            "超长规格%d处 weight修正%d处",
            common_detail_id, stats["imgUrls"], stats["notes"],
            stats["attrs"], stats["weight"])
    return stats


def _clamp_attr_values(edit: dict[str, Any]) -> int:
    """把 sourceAttrs / skuMap 里超长的规格值夹到上游上限，返回夹住条数。

    为什么在这里做：`override_common_box_source` 是整份回写，上游对**所有**
    字段一起校验。旧载体的脏值超长时，哪怕我们只想改 sourceList，整次 edit
    也会被拒，于是逐件重试 3 轮 × 熔断退避，一件能拖 25 分钟（2026-11-30
    `clm_051734c20ebd` 就是这么空转 77 分钟的）。
    """
    clamped = 0

    def _fix(value: Any) -> Any:
        nonlocal clamped
        if isinstance(value, str) and len(value) > COMMON_BOX_ATTR_VALUE_MAX:
            clamped += 1
            return value[:COMMON_BOX_ATTR_VALUE_MAX]
        return value

    for attr in edit.get("sourceAttrs") or []:
        if isinstance(attr, dict) and "value" in attr:
            attr["value"] = _fix(attr["value"])
    for entry in (edit.get("skuMap") or {}).values():
        if not isinstance(entry, dict):
            continue
        for key, value in list(entry.items()):
            if isinstance(value, str):
                entry[key] = _fix(value)
        for attr in entry.get("attrs") or []:
            if isinstance(attr, dict) and "value" in attr:
                attr["value"] = _fix(attr["value"])
    return clamped


def build_source_list(url: str) -> list[dict[str, Any]]:
    """构造公共箱可写的 sourceList 结构（实测上游接受的就是这五个字段）。"""
    normalized = normalize_source_url(url)
    if not normalized:
        return []
    offer = extract_offer_id(normalized)
    entry: dict[str, Any] = {
        "remark": None,
        "source": "1688",
        "sourceSite": "",
        "sourceItemUrl": normalized,
    }
    if offer:
        entry["sourceItemId"] = offer
    return [entry]


def override_common_box_source(client: Any, common_detail_id: int | str,
                               url: str, *,
                               cache: dict[str, Any] | None = None) -> dict[str, Any]:
    """把公共采集箱里某个商品的货源链接改成 `url`。

    **不消耗采集配额**（走 edit 接口，不是 fetch_item），这正是它比
    「重新采集」有价值的地方 —— 每天只有 10 个采集额度。

    流程：读详情拿 `editCommonCollectBoxDetail` + `ossMd5`
         → 替换 sourceList（夹住 stock）
         → 整份回写 → 回读校验

    ## `cache` 参数（2026-11-20 加的，专为「一批 N 件逐件改链接」）

    实测：`edit` 的返回里**每次都带新的 `ossMd5`**，可以直接用于下一次 edit，
    不必重读详情。

        read 一次      : 0.47s
        链式 edit #1   : 1.01s  → 新 ossMd5
        链式 edit #2   : 0.94s  → 新 ossMd5
        链式 edit #3   : 0.88s  → 新 ossMd5

    所以一批 50 件：原来 50×(读+写+校验)≈75s，现在 1 次读 + 50 次写 ≈48s。
    传同一个 `cache` dict 进来即可自动复用，跨调用保持 ossMd5 与编辑模板。

    返回 `{ok, changed, before, after, error}`。
    失败不抛异常：调用方（载体重建 / 批量修链接）应该继续跑，只记失败。
    """
    from copy import deepcopy

    from services.miaoshou import MiaoshouError

    fresh = cache if cache is not None else {}
    wanted = normalize_source_url(url)
    if not wanted:
        return {"ok": False, "changed": False, "error": "货源链接无法识别"}
    if not str(common_detail_id).isdigit():
        return {"ok": False, "changed": False, "error": "公共箱 detailId 不合法"}

    # 模板只在第一次拿；之后复用（含已夹住 stock 的 skuMap）
    if "edit" not in fresh or int(fresh.get("cid") or 0) != int(common_detail_id):
        try:
            detail = client.common_box_detail(int(common_detail_id))
        except MiaoshouError as exc:
            return {"ok": False, "changed": False, "error": f"读取公共箱失败：{exc}"}
        block = detail.get("data") or {}
        edit = block.get("editCommonCollectBoxDetail") or {}
        oss_md5 = block.get("ossMd5")
        if not isinstance(edit, dict) or not edit:
            return {"ok": False, "changed": False, "error": "公共箱详情缺少编辑结构"}
        if not oss_md5:
            return {"ok": False, "changed": False, "error": "公共箱详情缺少 ossMd5"}
        template = deepcopy(edit)
        # stock 必须在这里一次性夹住：上游原始数据常是 60 万，
        # 直接回写会被拒（「editCommonCollectBoxDetail.stock 不能大于 99999」）
        if isinstance(template.get("stock"), (int, float)) \
                and template["stock"] > COMMON_BOX_STOCK_CAP:
            template["stock"] = COMMON_BOX_STOCK_CAP
        for entry in (template.get("skuMap") or {}).values():
            if isinstance(entry, dict):
                stock = entry.get("stock")
                if isinstance(stock, (int, float)) and stock > COMMON_BOX_STOCK_CAP:
                    entry["stock"] = COMMON_BOX_STOCK_CAP
        # 老载体的脏值必须一起收敛，否则整份回写会被上游拒绝，
        # 我们明明只改 sourceList 却连带写不进去。
        #
        # 2026-12-03：原来这里只夹了规格值，图片数量 / notes 图片 /
        # weight 精度三类没人管，一天撞 3703 + 102 + 100 次把认领拖成
        # 6 秒一件、进度不动。现在统一走 sanitize_common_box_edit。
        sanitize_common_box_edit(template, common_detail_id=common_detail_id)
        fresh["cid"] = int(common_detail_id)
        fresh["edit"] = template
        fresh["oss"] = oss_md5

    edit = fresh["edit"]
    oss_md5 = fresh["oss"]

    before_list = edit.get("sourceList") or []
    before = ""
    if before_list and isinstance(before_list[0], Mapping):
        before = str(before_list[0].get("sourceItemUrl")
                     or before_list[0].get("sourceItemId") or "")
    before_offer = extract_offer_id(before)
    wanted_offer = extract_offer_id(wanted)
    if before_offer and wanted_offer and before_offer == wanted_offer:
        return {"ok": True, "changed": False, "before": before, "after": wanted}

    body_edit = deepcopy(edit)
    body_edit["sourceList"] = build_source_list(wanted)
    # sourceMataInfo.oriItemNum 要与 sourceItemId 一致，否则上游认为货源没对齐
    if isinstance(body_edit.get("sourceMataInfo"), dict) and wanted_offer:
        body_edit["sourceMataInfo"]["oriItemNum"] = wanted_offer
    # 链式 edit 时 template 来自上一次的 body_edit，理论上已经收敛过了；
    # 这里再来一次是幂等的，防止调用方自己塞了超限值进来。
    sanitize_common_box_edit(body_edit, common_detail_id=common_detail_id)

    try:
        response = client.edit_common_box_detail({
            "commonCollectBoxDetailId": int(common_detail_id),
            "ossMd5": oss_md5,
            "editCommonCollectBoxDetail": body_edit,
        })
    except MiaoshouError as exc:
        # ossMd5 可能因为别处改动而失效 —— 丢掉缓存，下一次重新读
        fresh.pop("edit", None)
        fresh.pop("oss", None)
        return {"ok": False, "changed": False, "before": before,
                "error": f"写入货源链接失败：{exc}"}

    # 链式复用：把上游返回的新 ossMd5 与写进去的内容留作下次的模板
    returned_oss = (response.get("data") or {}).get("ossMd5") \
        if isinstance(response, dict) else None
    if returned_oss:
        fresh["oss"] = returned_oss
    else:
        # 没给新 ossMd5 就不能链式，下次重新读
        fresh.pop("edit", None)
        fresh.pop("oss", None)
    fresh["edit"] = body_edit

    if cache is not None:
        # 批量场景跳过逐次回读：调用方最后统一校验，省 0.5s/件
        return {"ok": True, "changed": True, "before": before, "after": wanted,
                "verified": False}

    # 单件场景回读校验：上游对不认识/不合法的字段是**静默忽略**
    # （店铺接口就是这样），只有回读才能证明真改上了。
    try:
        verify = client.common_box_detail(int(common_detail_id))
        verified = ((verify.get("data") or {})
                    .get("editCommonCollectBoxDetail") or {}).get("sourceList") or []
        after = ""
        if verified and isinstance(verified[0], Mapping):
            after = str(verified[0].get("sourceItemUrl")
                        or verified[0].get("sourceItemId") or "")
        after_offer = extract_offer_id(after)
        if wanted_offer and after_offer != wanted_offer:
            return {"ok": False, "changed": False, "before": before,
                    "after": after, "error": "回读校验不符，上游没有接受该链接"}
        return {"ok": True, "changed": True, "before": before, "after": after}
    except MiaoshouError as exc:
        # 写成功了但读不回来：不算彻底失败，如实报告
        return {"ok": True, "changed": True, "before": before,
                "after": wanted, "verified": False,
                "error": f"已写入但回读失败：{exc}"}


# --- 货源链接有效性检查 -----------------------------------------------------
#
# 妙手开放平台自己的警告（负责人 2026-11-20 截图）：
#
#   「高危：不存在的链接也会 success 并采到无关的真实商品。
#     采集前务必自行校验链接有效性。」
#
# 也就是说 fetch_item 不做校验 —— 传一条死链进去，它会随便返回一件商品，
# 于是载体带着一条假货源继续往下走。所以我们要自己检。
#
# 检查分两级，都不消耗采集配额：
#   check=row    查本地：payload 里有没有链接、格式对不对（零成本，先跑）
#   check=live   请求 1688 商品页：HTTP 200 且页面里有该 offer 的标题
#                （1 次 HTTP，不发妙手接口，不占每天 10 个采集额度）

# 1688 商品页提取标题（三种常见结构，任一命中即可）
_TITLE_PATTERNS = (
    re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL),
    re.compile(r'"subject":"(.*?)"'),
    re.compile(r'name="description"\s+content="(.*?)"', re.IGNORECASE),
)

STATUS_OK = "ok"
STATUS_MISSING = "missing"      # payload 里没有货源链接
STATUS_MALFORMED = "malformed"  # 有值但认不出 offer id
STATUS_DEAD = "dead"            # 明确失效
STATUS_VERIFIED = "verified"    # 妙手采集箱里确认存在
STATUS_UNKNOWN = "unknown"      # 查不到，但不能断定失效


def _clean_title(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", str(raw or ""))
    return re.sub(r"\s+", " ", text).strip()[:160]


def verify_offer_live(url: str, *, client: Any = None,
                      timeout: float = 12.0) -> dict[str, Any]:
    """校验一条 1688 货源链接是否有效。

    ## 为什么不能用 HTTP 请求判断（实测走过的弯路）

    直接 GET `detail.1688.com/offer/<id>.html` 对**存在和不存在**的 offer
    返回的是同一个 2739 字节反爬壳页面（含 `_____tmd_____` 跳转脚本）。
    移动端 `m.1688.com` 同理，也是 2039 字节壳页。
    也就是说：**从服务器侧 HTTP 无法区分死活链接** —— 拿它当判据会全部误判成有效。

    ## 现在用的是妙手公共采集箱反查

    `common_box_list(source_item_keyword=<offerId>)` 能按货源 id 搜索：

        717267894593（真实存在）→ 搜到 1 行，标题正确
        999999999999（乱造）    → 0 行

    不消耗采集配额（走 list 接口，不是 fetch_item）。

    **局限要说清楚**：这个检索只能验证「妙手采集箱里有过这个 offer」，
    搜不到**不等于**链接失效 —— 可能只是这个账号没采过它。
    所以：
      · 搜到了  → STATUS_VERIFIED，可信
      · 搜不到  → STATUS_UNKNOWN，界面显示「无法确认」而不是「无效」
                 （避免让老师误删好链接）
    """
    normalized = normalize_source_url(url)
    offer = extract_offer_id(normalized or url)
    if not offer:
        return {"status": STATUS_MALFORMED, "offerId": "", "httpStatus": 0,
                "title": "", "error": "无法从链接里识别 1688 offer id"}
    if client is None:
        return {"status": STATUS_UNKNOWN, "offerId": offer, "httpStatus": 0,
                "title": "", "error": "没有可用账号，无法联网校验"}

    from services.miaoshou import MiaoshouError

    try:
        listing = client.common_box_list(page_no=1, page_size=5,
                                         source_item_keyword=offer)
    except MiaoshouError as exc:
        return {"status": STATUS_UNKNOWN, "offerId": offer, "httpStatus": 0,
                "title": "", "error": f"查询失败：{exc}"}
    except Exception as exc:  # noqa: BLE001 - 网络/上游异常都算「无法确认」
        return {"status": STATUS_UNKNOWN, "offerId": offer, "httpStatus": 0,
                "title": "", "error": f"{type(exc).__name__}: {exc}"[:160]}

    rows = (listing.get("data") or {}).get("detailList") or []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        for source in (row.get("sourceList") or []):
            if not isinstance(source, Mapping):
                continue
            if extract_offer_id(source.get("sourceItemId")
                                or source.get("sourceItemUrl")) == offer:
                return {"status": STATUS_VERIFIED, "offerId": offer,
                        "httpStatus": 200,
                        "title": _clean_title(str(row.get("title") or "")),
                        "error": ""}
    return {"status": STATUS_UNKNOWN, "offerId": offer, "httpStatus": 0,
            "title": "", "error": "妙手采集箱里没有该货源，无法确认（不代表失效）"}


def check_payload_source(payload: Mapping[str, Any] | None, *, client: Any = None,
                         timeout: float = 12.0) -> dict[str, Any]:
    """检查一件商品的货源链接。

    `client=None` 时只做本地格式检查（零请求，批量扫全库用这个）；
    传了 client 再调妙手反查确认。
    """
    url = source_url_of(payload)
    if not url:
        return {"status": STATUS_MISSING, "url": "", "offerId": "",
                "httpStatus": 0, "title": "", "error": "未记录货源链接"}
    offer = extract_offer_id(url)
    if not offer:
        return {"status": STATUS_MALFORMED, "url": url, "offerId": "",
                "httpStatus": 0, "title": "", "error": "链接里没有 1688 offer id"}
    result: dict[str, Any] = {"status": STATUS_OK, "url": url, "offerId": offer,
                              "httpStatus": 0, "title": "", "error": ""}
    if client is not None:
        checked = verify_offer_live(url, client=client, timeout=timeout)
        result.update(checked)
        result["url"] = url
    return result
