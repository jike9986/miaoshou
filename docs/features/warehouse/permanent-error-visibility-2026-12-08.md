# 永久错误必须立刻停 + 直接上屏（2026-12-08）

> 版本：0.1.99　　交付人：小寒　　状态：已部署验证

## 一句话

妙手账号没授权「阿里1688」采集源，属于**重试一万次也不会变好**的错误。
现在它会在 **3.8 秒**内停下，并把「去哪个后台、授权哪个采集源」直接显示在
任务卡片上 —— 之前是空转 24~30 秒、界面上一句原因都没有。

---

## 现场

负责人的原话：**「货源链接采集失败」**，以及
**「这种各种各样的报错都要显示出来，这种没绑1688的也显示出来啊」**。

服务器实调账号 `liuhaihua`（id=34）：

```
=== 直接调 fetch_items（采集到公共箱）===
  MiaoshouError: 妙手接口失败 [fail]：未授权【阿里1688】，请先授权

=== 公共箱列表 ===  0 行
=== 采集箱列表 ===  0 行
```

妙手账号本身是好的（其他接口正常），**缺的是「阿里1688」采集源授权**。
两个批次各自把链接挨个试了一遍、每条还要 `fetch_items`（≤90 秒）+
`wait_until_collected`（12×3 秒），白转 24~30 秒后判失败，报出来的还是
一句「请稍后重试」。

---

## 根因（四层，逐层都会把错误弄丢）

| # | 位置 | 原来 | 后果 |
|---|---|---|---|
| 1 | `collect_carriers` 的 `fetch_items` 分支 | 所有 `MiaoshouError` 一律 `failures += 1` 然后换下一条链接 | 8 条链接白试，24~30 秒 |
| 2 | `find_in_common_box` | `except MiaoshouError: return None` | 「未授权」被当成「公共箱里没有」，静默吞掉 |
| 3 | `wait_until_collected` | 等满 12 轮 × 3 秒 | 36 秒白等 |
| 4 | `collect_and_fill_carriers` | 把 `CarrierError` 折成一条 `failures` 字符串 | **`permanent` 标志蒸发**，上层照常重试 3×5 块 |

第 4 条是端到端实测才抓出来的：生产库上跑 608 件批次，明明
`collect_carriers` 已经 3.8 秒正确抛错，整批却白跑了 **119.7 秒**。

另外 `Batch.errors` 长期是空的 —— 授权类错误只落在 `BatchItem.message`，
必须点「查看明细」逐件翻才看得到，卡片上什么都没有。

---

## 修法

### 1. 识别：`_is_credential_error`

补上采集渠道级的说法（原来只认 `appNotFound` / `invalidToken`）：

```
未授权 / 请先授权 / 没有授权 / 采集源未绑定 / 未绑定采集源 / 授权后采集
```

### 2. 分诊：`_credential_guidance(text) -> (结论, 该做什么, 采集渠道)`

按原文把渠道认出来（`阿里1688` / `淘宝/天猫` / `拼多多` / `抖店` / `TikTok`），
再给出**具体到点哪一项**的动作，而不是笼统的「去妙手开放平台」：

```
结论：该妙手账号还没有授权「阿里1688」采集源，所以货源链接一律采集失败。
动作：用这个账号登录妙手后台 →「采集/商品采集」→ 授权并绑定「阿里1688」
      采集源；授权后重新认领即可（不用重装、重试也没用）。
```

应用被禁用（`appNotFound`）仍走开放平台那套说法 —— 两种病因动作不同，不能混。

### 3. 立刻停：三处早退

- `collect_carriers` 的 `fetch_items` 分支：**先判凭据，再记失败**
- `find_in_common_box`：凭据错误往上抛，其余异常才当「没找到」
- `wait_until_collected`：凭据错误立刻抛，不等 36 秒

### 4. 不降级：`collect_and_fill_carriers` 重抛

```python
if isinstance(exc, CarrierError) and (exc.details or {}).get("permanent"):
    raise exc          # 不能折成 failures 字符串，否则标志蒸发
```

`publish_service` 的三次重试遇到 `permanent` 直接上抛，并转成
`CARRIER_UNAVAILABLE`（而不是 `unprocessable` —— 后者会套一句
「认领需要新建载体并写入商品，但失败了：」把可执行的话埋掉）。

### 5. 立刻停整条流水线：`claim_job_service`

`_is_permanent_error()` 读 `details.permanent` / `details.accountReauth`。
命中后：置 `unknown_outcome_stop = True`（不再跑后续每一块）、
写 `Batch.errors`、写 `progress.stage = "blocked"`。

### 6. 上屏：`Batch.errors` 结构化 + 前端卡片

后端 `_permanent_error_record()` 输出：

```json
{
  "kind": "permanent",
  "code": "fail",
  "message": "该妙手账号还没有授权「阿里1688」采集源，所以货源链接一律采集失败。",
  "action": "用这个账号登录妙手后台 →「采集/商品采集」→ 授权并绑定「阿里1688」采集源；…",
  "channel": "阿里1688",
  "needAuth": true,
  "upstream": "妙手接口失败 [fail]：未授权【阿里1688】，请先授权",
  "at": 1796793522.834
}
```

前端新增 `web/src/features/warehouse/batchErrors.ts`：

- `normalizeBatchError()` 兼容**老批次的纯字符串**和 `{detailId, message}`，
  历史任务不会白屏
- `displayableBatchErrors()` 去重：500 件同一原因 → 1 条文案
- `batchErrorTone()` 区分语气：授权类（黄，可修）vs 逐件失败（红）
- `batchErrorAdvice()` 授权类明说「重试不会自己好」

`ClaimJobsPanel` 在任何状态都渲染最多 3 条（不再只在 `status === "failed"`
时显示），多出来的提示「另行 N 条，展开明细」。

`_ensure_failure_reason()` 兜底：**有失败件就一定至少有一条可读原因**，
不会出现「失败 3 件」但一个字都没有的卡片。

---

## 验证（生产库实测）

### 单个链路

```
=== 真机：账号 34 实调 fetch_items ===
  MiaoshouError: 妙手接口失败 [fail]：未授权【阿里1688】，请先授权
  _is_credential_error: True
  channel: 阿里1688
  [卡片标题] 该妙手账号还没有授权「阿里1688」采集源，所以货源链接一律采集失败。
  [卡片动作] 用这个账号登录妙手后台 →「采集/商品采集」→ 授权并绑定…

=== collect_carriers（原来 24~30 秒）===
  CarrierError 在 3.8 秒抛出
  permanent=True needAuth=True channel='阿里1688'
```

### 整批端到端（608 件批次 `clm_0e0da4d78890`）

| | 修复前 | 修复后 |
|---|---|---|
| 耗时 | 119.7 秒（跑完 5 块） | **7.6 秒**（第 1 块即停） |
| errors | `[{kind: "failure", message: "处理失败或结果未知…"}]` | `[{kind: "permanent", needAuth: true, channel: "阿里1688", …}]` |
| 进度 | `stage: failed`，无原因 | `stage: failed, permanent: true, reason: …, action: …` |

### 测试

```
server: 25 passed
  tests/test_permanent_error_visible.py（新增 18 条）
  tests/test_credential_error.py（8 条，1 条断言目标随文案提层调整）
web: 10 passed（batchErrors.test.mjs）
```

---

## 踩过的坑

- **一层的修复会被上一层吃掉**：`collect_carriers` 抛对了没用，
  `collect_and_fill_carriers` 折成 `failures` 字符串，`permanent` 就没了。
  只跑单元测试发现不了 —— 必须在生产库上跑整批才看得见 119.7 秒。
- **`MiaoshouError.kind` 是 `gateway` 不代表能重试**：中文原文里
  「未授权」和「下游服务响应超时」都可能是 `result=fail`，必须看原文。
- **`except MiaoshouError: return None` 是静默失败温床**：写「查不到」
  的兜底之前，先问一句「这个异常是不是说明整条路都不通」。
- 生产库要用服务的 `EnvironmentFile`（`/etc/aohuang-listing-v2.env`），
  否则脚本连到的是 SQLite，`Account` 表 0 行 —— 会误判成「账号不存在」。

---

## 相关文件

| 层 | 文件 |
|---|---|
| 识别 / 分诊 / 立刻停 | `server/services/carrier_service.py`（`_is_credential_error`、`_credential_guidance`、`_raise_permanent_collect_error`、`collect_carriers`、`find_in_common_box`、`wait_until_collected`、`collect_and_fill_carriers`） |
| 不降级 | `server/services/publish_service.py` |
| 批次记录 / 整批停 | `server/services/claim_job_service.py`（`_is_permanent_error`、`_permanent_error_record`、`_ensure_failure_reason`、`run`） |
| 前端显示 | `web/src/features/warehouse/batchErrors.ts`、`ClaimJobsPanel.tsx`、`web/src/lib/types.ts` |
| 测试 | `server/tests/test_permanent_error_visible.py`、`web/src/features/warehouse/batchErrors.test.mjs` |
