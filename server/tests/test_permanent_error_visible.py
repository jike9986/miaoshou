"""「没绑 1688 采集源」这类永久错误必须**立刻停 + 直接上屏**（2026-12-08）。

## 现场

负责人：「货源链接采集失败」。服务器上实调账号 34（liuhaihua）：

    === 直接调 fetch_items（采集到公共箱）===
      MiaoshouError: 妙手接口失败 [fail]：未授权【阿里1688】，请先授权
    === 公共箱列表 ===  0 行
    === 采集箱列表 ===  0 行

妙手账号本身能用（别的接口正常），但它没有授权「阿里1688」采集源。
后果有两层，都要修：

  ① 空转：`collect_carriers` 会把链接池里的 8 条链接挨个试一遍，
     每条还要 `fetch_items`（≤90 秒）+ `wait_until_collected`（12×3 秒），
     两条批次各转 24~30 秒才判失败，最后只给一句「请稍后重试」。
     —— 重试不会好，正确动作是去妙手后台授权。

  ② 看不见：错误只落在 `BatchItem.message` 里，卡片上什么都没有。
     负责人：「这种各种各样的报错都要显示出来，这种没绑1688的也显示出来啊」。

本文件锁死这两条：
  · `_is_credential_error` 认得「未授权【阿里1688】，请先授权」
  · `_credential_guidance` 说清去哪个后台、授权哪个采集源
  · 采集遇到它**第一次**就抛 `permanent=True`，不按链接空转
  · 批次把它写进 `Batch.errors`（kind=permanent）+ 进度（stage=blocked）
  · 任何有失败件的批次都至少有一条可读原因
"""
from __future__ import annotations

import inspect

from core import errors
from services import carrier_service, claim_job_service
from services.miaoshou import MiaoshouError

UNAUTHORIZED_1688 = "妙手接口失败 [fail]：未授权【阿里1688】，请先授权"


def _err(message: str, *, code: str = "") -> MiaoshouError:
    return MiaoshouError(message, code=code, kind="error")


# --- ① 识别 ---------------------------------------------------------------
def test_unauthorized_1688_is_credential_error():
    """真正的那句原文必须被认出来，否则下面所有动作都不会触发。"""
    assert carrier_service._is_credential_error(_err(UNAUTHORIZED_1688)) is True


def test_other_channels_are_detected_too():
    """别的采集源缺失也是同一类问题（淘宝/拼多多/抖店）。"""
    for text in ("未授权【淘宝】", "未授权【拼多多】", "请先授权采集源",
                 "该采集源未绑定"):
        assert carrier_service._is_credential_error(_err(text)) is True, text


def test_business_errors_are_not_credential_errors():
    """数据问题不能误判成授权问题，否则会被立刻判死、不再重试。"""
    for text in ("下游服务响应超时",
                 "editCommonCollectBoxDetail.weight 小数位数不能超过2位",
                 "存在未采集成功的产品"):
        assert carrier_service._is_credential_error(_err(text)) is False, text


# --- ② 说人话 -------------------------------------------------------------
def test_guidance_names_the_channel_and_the_fix():
    """报错必须能据以行动：说清渠道 + 去妙手后台授权。"""
    message, action, channel = carrier_service._credential_guidance(UNAUTHORIZED_1688)
    assert channel == "阿里1688"
    assert "没有授权" in message and "阿里1688" in message
    assert "妙手后台" in action and "阿里1688" in action


def test_app_disabled_guidance_points_to_open_platform():
    message, action, channel = carrier_service._credential_guidance(
        "妙手接口失败 [appNotFound]：应用不存在或已禁用")
    assert channel == ""
    assert "已失效" in message
    assert "妙手开放平台" in action


# --- ③ 立刻停：不按链接空转 ----------------------------------------------
def test_permanent_error_stops_immediately():
    """`_raise_permanent_collect_error` 必须带 permanent/needAuth/action。"""
    try:
        carrier_service._raise_permanent_collect_error(_err(UNAUTHORIZED_1688), "u1")
    except carrier_service.CarrierError as exc:
        details = exc.details
        assert details["permanent"] is True
        assert details["needAuth"] is True
        assert details["channel"] == "阿里1688"
        assert "阿里1688" in details["action"]
        assert details["link"] == "u1"
    else:  # pragma: no cover - 没抛就是回归
        raise AssertionError("永久错误没有被抛出")


def test_fetch_items_checks_credential_before_counting_failure():
    """源码级断言：fetch_items 的 except 分支里必须先判凭据再 failures+=1。

    这一条是防回归的关键 —— 顺序错了就还是「试完 8 条链接才报错」。
    """
    src = inspect.getsource(carrier_service.collect_carriers)
    marker = src.index("fetched = client.fetch_items([url])")
    window = src[marker:marker + 1600]
    check = window.index("_is_credential_error(exc)")
    raise_at = window.index("_raise_permanent_collect_error(exc, url)")
    assert check < raise_at, "识别必须在抛出之前"
    # 识别分支不能落在 failures += 1 之后（那样已经算了一次失败）
    assert window.index("failures += 1") > check


def test_find_in_common_box_does_not_swallow_permanent_error():
    """老实现把「未授权」当成「公共箱里没有」，于是每条链接再失败一次。"""
    src = inspect.getsource(carrier_service.find_in_common_box)
    assert "_is_credential_error(exc)" in src
    assert "_raise_permanent_collect_error" in src


def test_wait_until_collected_stops_on_permanent_error():
    """等采集的 12 轮 × 3 秒也不能白等。"""
    src = inspect.getsource(carrier_service.wait_until_collected)
    assert "_is_credential_error(exc)" in src
    assert "_raise_permanent_collect_error" in src


# --- ④ 直接上屏 -----------------------------------------------------------
def test_permanent_record_is_ui_ready():
    """批次级记录要能直接显示：message + action + needAuth。"""
    exc = carrier_service.CarrierError(
        "该妙手账号还没有授权「阿里1688」采集源，所以货源链接一律采集失败。",
        accountReauth=True, permanent=True, needAuth=True,
        action="用这个账号登录妙手后台授权「阿里1688」采集源。",
        channel="阿里1688", upstream=UNAUTHORIZED_1688)
    record = claim_job_service._permanent_error_record(exc)
    assert record["kind"] == "permanent"
    assert record["needAuth"] is True
    assert record["channel"] == "阿里1688"
    assert "阿里1688" in record["message"]
    assert "妙手后台" in record["action"]
    assert record["at"]


def test_permanent_record_falls_back_to_channel_from_upstream():
    """message 里没渠道、upstream 里有 → 也要认出来。"""
    exc = carrier_service.CarrierError("采集失败", permanent=True,
                                       upstream=UNAUTHORIZED_1688)
    record = claim_job_service._permanent_error_record(exc)
    assert record["channel"] == "阿里1688"
    assert "阿里1688" in record["action"]


def test_is_permanent_error_reads_details():
    permanent = errors.AppError(errors.CARRIER_UNAVAILABLE, "x", status=422,
                                details={"permanent": True})
    reauth = errors.AppError(errors.CARRIER_UNAVAILABLE, "x", status=422,
                             details={"accountReauth": True})
    transient = errors.AppError(errors.UPSTREAM_TIMEOUT, "超时", status=504)
    assert claim_job_service._is_permanent_error(permanent) is True
    assert claim_job_service._is_permanent_error(reauth) is True
    assert claim_job_service._is_permanent_error(transient) is False
    assert claim_job_service._is_permanent_error(RuntimeError("x")) is False


def test_claim_job_writes_permanent_error_and_blocks():
    """批次要写 errors + 进度 stage=blocked，不能只记在件级。"""
    src = inspect.getsource(claim_job_service.run)
    assert "_permanent_error_record(exc)" in src
    assert '"stage": "blocked"' in src
    assert '"needAuth"' in src
    # 永久错误必须停下整条流水线（后面每块都会同样失败）
    assert "unknown_outcome_stop = True" in src


def test_progress_whitelist_keeps_permanent_fields():
    """进度白名单不放行就等于没写：界面还是空白。"""
    src = inspect.getsource(claim_job_service.run)
    for field in ('"permanent"', '"needAuth"', '"action"', '"channel"'):
        assert field in src, f"进度白名单缺少 {field}"


def test_failure_without_reason_gets_one():
    """有失败件却没有任何原因 → 至少补一条，卡片上不能只有数字。"""
    src = inspect.getsource(claim_job_service)
    assert "_ensure_failure_reason" in src
    assert "kind\": \"failure\"" in src or "'kind': 'failure'" in src


def test_publish_service_does_not_retry_permanent_errors():
    """publish_service 的三次重试遇到永久错误要立刻上抛，不能白等 3×3 秒。"""
    from services import publish_service
    src = inspect.getsource(publish_service)
    assert '(exc.details or {}).get("permanent")' in src


# --- ⑤ 别在半路把 permanent 标记弄丢（2026-12-08 端到端抓出来的）----------
def test_collect_and_fill_reraises_permanent_instead_of_downgrading():
    """永久错误不能在这里被折成 failures 字符串。

    端到端实测（生产库，账号 34，608 件批次）：`collect_carriers` 3.8 秒就
    正确抛了 `CarrierError(permanent=True)`，但 `collect_and_fill_carriers`
    把它降级成一条 `failures` 文字返回，`permanent` 标志蒸发了 ——
    publish_service 只看到「载体全部写入失败」，照常重试 3 次 × 5 块，
    整批白跑 **119.7 秒**，界面上还是一条通用错误。

    所以这里必须 `raise exc`，而不是 append 到 failures 继续往下走。
    """
    src = inspect.getsource(carrier_service.collect_and_fill_carriers)
    assert 'if isinstance(exc, CarrierError) and (exc.details or {}).get("permanent"):' in src
    marker = src.index('(exc.details or {}).get("permanent")')
    after = src[marker:marker + 200]
    assert "raise exc" in after, "永久错误必须重抛，不能被降级成 failures"


def test_publish_service_converts_permanent_to_carrier_unavailable():
    """到了 publish_service 要转成 CARRIER_UNAVAILABLE，别裹成 unprocessable。

    `unprocessable` 的文案是「认领需要新建载体并写入商品，但失败了：…」，
    会把「去妙手后台授权哪个采集源」这句可执行的话埋掉。
    """
    from services import publish_service
    src = inspect.getsource(publish_service.publish)
    assert "errors.CARRIER_UNAVAILABLE" in src
    assert 'details.get("permanent")' in src


def test_claim_job_stops_pipeline_on_permanent():
    """命中永久错误后整批停：后续每一块都会以同样方式失败。

    顺序是「先置停止标志，再写记录/进度」—— 所以断言要看**前面**那段，
    确认 `unknown_outcome_stop = True` 与 `_permanent_error_record` 在
    同一个 `if _is_permanent_error(exc):` 分支里。
    """
    src = inspect.getsource(claim_job_service.run)
    marker = src.index("_permanent_error_record(exc)")
    before = src[max(0, marker - 900):marker]
    assert "unknown_outcome_stop = True" in before
    assert "permanent_error = True" in before
    after = src[marker:marker + 1600]
    assert '"stage": "blocked"' in after
    assert "batch.errors = errors_log" in after
    assert '"needAuth"' in after

