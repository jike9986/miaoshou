"""凭据失效必须立刻失败并说人话（2026-12-03）。

## 现场

负责人：「为什么我刚刚认领的又还是进度是0」。

两个卡住的批次 `clm_d5990ddf1050` / `clm_d942183cc133`：

    account_id=18（刘海华）  shop_id=18776500  operator_id=79
    created=0   processed=0   elapsed=0   errors=[]

一件都没建出来，错误列表还是空的。

真因（实测）：

    妙手接口失败 [appNotFound]：应用不存在或已禁用

账号 18 在妙手侧的应用被禁用/删除了。

## 为什么表现成「进度 0」而不是报错

`collect_carriers` 里原来把所有 `MiaoshouError` 统一裹成：

    读取当前账号的公共采集箱失败，请稍后重试

「应用被禁用」是**不可恢复**的错误，重试一万次也一样。但提示说「稍后
重试」，用户就一直点重试、一直 0 进度。同时 `errors` 为空是因为这个
异常在更外层被当成「本组失败」吞掉了。

现在：凭据类错误原样抛出，并明确说「去妙手开放平台恢复应用」。

## 第二个问题：进度白名单丢了错误信息

`claim_job_service` 的 `_progress` 更新只放行 13 个 key，
`error` / `reason` / `link` 全被丢掉，于是即使有失败原因也写不进库、
界面看不到。现在放行。
"""
from __future__ import annotations

from services import carrier_service
from services.miaoshou import MiaoshouError


def _err(code: str, message: str) -> MiaoshouError:
    exc = MiaoshouError(message)
    exc.code = code
    return exc


def test_app_not_found_is_credential_error():
    """实测原文：妙手接口失败 [appNotFound]：应用不存在或已禁用"""
    exc = _err("appNotFound", "妙手接口失败 [appNotFound]：应用不存在或已禁用")
    assert carrier_service._is_credential_error(exc) is True


def test_token_errors_are_credential_errors():
    for code in ("invalidToken", "tokenExpired", "appUnauthorized",
                 "unauthorized", "invalidAppKey"):
        assert carrier_service._is_credential_error(_err(code, "x")) is True, code


def test_chinese_only_message_still_detected():
    """妙手有些接口只给中文，没有 code。"""
    assert carrier_service._is_credential_error(_err("", "应用已禁用")) is True
    assert carrier_service._is_credential_error(_err("", "令牌已失效")) is True


def test_business_errors_are_not_credential_errors():
    """这些是数据问题，重试有意义，不能误判成凭据失效。"""
    for message in (
        "editCommonCollectBoxDetail.imgUrls 数组元素个数不能超过15个",
        "editCommonCollectBoxDetail.weight 小数位数不能超过2位",
        "下游服务响应超时",
        "存在未采集成功的产品",
    ):
        assert carrier_service._is_credential_error(_err("fail", message)) is False, message


def test_credential_error_message_tells_where_to_fix():
    """报错必须能据以行动：说清是妙手后台、恢复后重新授权。

    2026-12-08 调整：文案从 `collect_carriers` 内联字符串提成了
    `_credential_guidance()`（要按「未授权【阿里1688】」这类原文分诊，
    见 tests/test_permanent_error_visible.py）。断言目标跟着挪，
    语义不变：**结论必须指出去哪里修**。
    """
    import inspect
    src = inspect.getsource(carrier_service.collect_carriers)
    assert "accountReauth" in src

    from tests.test_permanent_error_visible import UNAUTHORIZED_1688
    message, action, channel = carrier_service._credential_guidance(UNAUTHORIZED_1688)
    assert channel == "阿里1688"
    assert "妙手后台" in action and "阿里1688" in action

    app_message, app_action, _ = carrier_service._credential_guidance(
        "妙手接口失败 [appNotFound]：应用不存在或已禁用")
    assert "妙手开放平台" in app_action
    assert "恢复后重新授权" in app_action



def test_progress_whitelist_keeps_error_fields():
    """进度白名单必须放行 error/reason/link，否则界面看不到失败原因。"""
    import inspect

    from services import claim_job_service
    src = inspect.getsource(claim_job_service)
    for field in ('"error"', '"reason"', '"link"', '"deferred"'):
        assert field in src, f"进度白名单缺少 {field}"