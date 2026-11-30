# 认领进度：从「0% 五分钟」到有预计时间（2026-11-30）

## 负责人反馈

截图里是「0% / 0 / 267 件 · 待处理 267 / 正在批量复制采集箱载体（第 1–100 件）」，
配文：

> 这个认领的时候最好有对应的预计时间啊什么的，因为一直是 0 其实很慢，
> 已经五分钟了还是显示这个为什么这么慢

## 真因（三层，都不是「卡住」）

### 第一层：复制阶段根本没有进度源

认领分两个阶段：

| 阶段 | 在做什么 | 有无进度 |
|---|---|---|
| ① 复制 | 用公共箱的空草稿复制出 N 份 | 只有 `created` 在涨 |
| ② 写入 | 逐件覆盖内容，6~10 秒/件 | `processed` 在涨 |

`claim_job_service.report()` 的白名单**只放行 processed/verified/saved/failed**，
`carrier_created` 事件里的 `created` 被直接丢掉。于是复制期间 UI 读到的
`processed` 恒为 0 → 进度条 0%。

而复制并不快：100 个空草稿要 3~5 分钟（每次复制约 2~3 秒）。这就是
「五分钟还是 0%」的直接原因。

### 第二层：一条脏数据让重试空转 77 分钟

`clm_051734c20ebd`（480 件）跑了 **77.3 分钟**才失败，日志是：

    WARNING [aohuang.carrier] 载体货源链接覆盖失败 commonId=4162332451
    url=https://detail.1688.com/offer/...html：写入货源链接失败：妙手接口失败
    [fail]：editCommonCollectBoxDetail.sourceAttrs[21].value 长度不能超过255个字符

**今天这条报了 102 次。** 那件商品的公共箱载体是历史上采集的，某条规格值
超长。`override_common_box_source` 是整份回写，上游对**所有**字段校验，
于是「只想改 sourceList」也被这条脏数据拦死。

更要命的是 `_is_retryable_copy_error` 只看 `kind`，这个错误是
`kind="unknown"` → 判定可重试 → 3 轮 × 熔断退避（30~300 秒）× 外层重试
3 次 = 白等 77 分钟。而重试一万次也不会让它变合法。

### 第三层：没有任何时间预期

界面只有百分比。10 秒/件 × 267 件 ≈ 45 分钟，用户看到 0% 完全无法判断
是「慢」还是「死了」。

## 修法

### 1. 夹住超长规格值（`server/services/source_link.py`）

新增 `_clamp_attr_values()`：写入前把 `sourceAttrs[*].value`、
`skuMap[*]` 的字符串值、`skuMap[*].attrs[*].value` 夹到 255 字符。

夹而不是拒绝：商品标题/图/价都是对的，链接写不进去只是缺货源对齐，
不该让整件认领失败。夹住时打一条 warning 说明截断了几处。

### 2. 字段错误不许重试（`carrier_service._is_retryable_copy_error`）

先按文案排除「商品字段本身不合法」：`长度不能超过` / `不能为空` /
`格式不正确` / `不存在` / `已被删除` / `不能大于` / `不能小于`。

这些重试不会变好，必须立刻抛。真正的抖动（gateway/timeout/rate_limit/
unreachable）照旧重试 —— 有测试钉住这个边界。

### 3. 进度白名单放行 `created`（`claim_job_service.py`）

`report()` 现在透传 `created` / `detailId`，进度记录里从组开始就带
`created: 0` 和 `startedAt`（速度计算的基准时间）。

`carrier_service` 的 `report_item_progress` 也带上 `created`，复制与写入
两个阶段的数字都能涨。

### 4. 前端算 ETA（`web/src/features/warehouse/claimEta.ts`）

纯函数，9 条用例，直接 `node --test`。

**速度用本批实测**，不拍常数。五个真实批次：

| 件数 | 总耗时 | 秒/件 |
|---|---|---|
| 7 | 7.0 分 | 60.1（首件含建仓预热） |
| 16 | 1.3 分 | 5.0 |
| 50 | 14.7 分 | 17.7（撞抖动） |
| 267 | 16.8 分 | 10.1 |
| 480 | 52.5 分 | 6.6 |

规则：

- 完成 ≥3 件才算速度；少于 3 件说「再几件就能估算」；
- 速度 > 120 秒/件视为撞抖动，**拒绝估算**（否则会把预估拉到几小时）；
- 复制阶段（processed=0 且 created>0）显示「已建出 37 / 267 个空草稿」；
- 在跑时百分比封顶 99%，完成态才 100%；
- 一件都没完成时说「正在建空草稿并写入第一件，通常每件 5~15 秒」。

用那批 267 件的真实节奏回代：

```
  2分 |   0% | 已建出 30 / 267 个空草稿，建成后开始逐件写入
  5分 |   7% | 还剩约 1 小时 1 分 · 当前 15.0 秒/件
 17分 |  34% | 还剩约 31 分 57 秒 · 当前 11.0 秒/件
 30分 |  56% | 还剩约 23 分 24 秒 · 当前 12.0 秒/件
```

### 5. 阶段文案补齐（`ClaimJobsPanel.tsx`）

`stageLabels` 原来只有 `copying`，逐件事件（`carrier_created`、
`copy_deferred`、`copy_retry_round`、`source_override`）全落到兜底的
「正在处理当前组」。现在各有各的说法。

## 测试

```bash
cd server && python -m pytest tests/test_gateway_jitter_resilience.py \
                              tests/test_source_link_clamp.py -q
# 29 + 6 passed
cd web && node --test src/features/warehouse/claimEta.test.mjs
# 9 passed
```

回归：全量后端测试 **66 failed / 1041 passed**，stash 后基线
**66 failed / 1006 passed** —— 失败数一致，多出的 35 条正是新增用例。

## 别踩回去

- **不要**给「字段错误」加回重试。那 102 次 255 超长就是被重试拖成 77 分钟的。
- **不要**用固定常数（比如「10 秒/件」）算 ETA。同批实测在 5~60 秒/件之间摆，
  固定值会让预估一会儿很准一会儿离谱。
- **不要**在样本 <3 件时给预计时间。假估算比没有更糟 —— 用户会按它安排时间。
- **不要**把 `created` 从进度白名单里删掉。那是复制阶段唯一的进度信号。
