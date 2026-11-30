# 认领失败文案：说清上游到底怎么了（2026-11-30）

## 负责人反馈

「载体创建中断：还有 1 件载体没能建成」看不出真因。
实际是妙手接口连续 20 分钟超时（`RemoteProtocolError` /
`下游服务响应超时`）。文案该直接说「妙手接口超时，请稍后重试」。

## 为什么原文案没用

那句话里的每个词都是我们内部流水线的说法：

| 原词 | 问题 |
|---|---|
| 载体 | 用户眼里的东西叫「空草稿」，不叫载体 |
| 中断 | 没说是谁中断、为什么中断 |
| 没能建成 | 没说上游回了什么、该不该重试 |

用户看完只能做两件事：截图问人，或者再点一次（可能重复建草稿）。

## 修法

### 1. 新增 `_upstream_failure_hint(exc)`（`server/services/carrier_service.py`）

把 `MiaoshouError.kind` 折成一句能照着做的话：

| kind | 触发条件 | 文案 |
|---|---|---|
| `timeout` | `httpx.TimeoutException` | 妙手接口超时 |
| `gateway` | HTTP 200 + result=fail（下游服务响应超时/繁忙） | 妙手接口响应超时 |
| `rate_limit` | 撞 QPS 限流 | 妙手接口限流 |
| `unreachable` | 连不上 / 熔断暂停 | 连不上妙手接口 |
| `unknown` | 其它传输异常（含 `RemoteProtocolError`） | 妙手接口超时 / 连接中断 |

`RemoteProtocolError` 落 `unknown`（连接建立了但中途断了）。用户端表现
就是「一直等、最后失败」，按超时说不误导。

### 2. 件级重试用尽时带上真因

`collect_carriers` 里记住最后一次**可重试**的上游错误
（`last_copy_error`），轮数用尽时：

```
妙手接口响应超时，请稍后重试（这次有 1 件没建成，已自动重试 3 轮）
```

技术原文写进 `details["upstream"]` 和 `details["upstreamKind"]`，
`journalctl` 和接口响应里都还拿得到，不影响排查。

### 3. 回执残缺**不能**劝「稍后重试」

这里有个容易做错的分支：复制回执没给 `detailId` 时，妙手可能
**已经把草稿建出来了**。劝用户「稍后重试」会让他多点几次，
采集箱里多出一堆重复草稿。

所以收手原因分两种，该做的事完全不同：

| 收手原因 | 文案 |
|---|---|
| 上游报错（超时/限流/连不上） | `<原因>，请稍后重试（…已自动重试 N 轮）` |
| 只拿到回执残缺 | `妙手没确认复制结果，请先到采集箱核对是否已经建出草稿，勿重复操作` |

### 4. `collect_and_fill_carriers` 不再套「载体创建中断：」

`CarrierError` 的 message 现在本身就是给用户看的那句，再包一层
「载体创建中断：」只会把结论淹掉。`details["upstream"]` 带上技术原文。

### 5. 载体数量不足的文案

- `妙手没建出足够的空草稿（建出 X 个，需要 Y 个），请先检查采集箱再重试`

原来写「只创建了 X 个载体，需要 Y 个」——用户不知道「载体」是什么，
也不知道下一步该做什么。

## 测试

`server/tests/test_gateway_jitter_resilience.py`：

- `test_deferred_copy_gives_up_after_round_limit` —— 断言文案含
  「妙手接口响应超时」「稍后重试」，且**不含**「中断」「没能建成」；
  同时断言 `details["upstream"]` / `details["upstreamKind"]` 有值。
- `test_timeout_copy_error_names_timeout` —— 传输层超时按超时说。
- `test_upstream_failure_hint_maps_every_kind` —— 六个 kind 全覆盖，
  不许落到内部术语。

```bash
cd server && python -m pytest tests/test_gateway_jitter_resilience.py -q
# 23 passed
```

## 别踩回去

- **不要**把技术原文（异常类名、kind、熔断秒数）塞进面向前端的
  `message`。排查要的东西放进 `details`，用户要的是一句话结论。
- **不要**给「回执残缺」也加「请稍后重试」。那条路径重试会造重复草稿。
- **不要**在 `_upstream_failure_hint` 里对未知 kind 抛异常。
  上游随时可能加新错误类型，兜底一句「妙手接口不稳定」也比 500 强。
