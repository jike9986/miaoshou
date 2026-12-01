# 三客户并发认领：不是排队，是准备阶段没上限（2026-12-01）

## 负责人反馈

> 我同时给三个客户同时从成品仓库采集四百多个产品，一个系嘉悦，一个赖彩虹
> 一个蒋新余好像就蒋新余的在弄，其他的要等这个弄完吗还是什么

外加一张截图（认领进度 75%、200/267、`正在进行中 店铺 18749000`）：

> 还有像这个一批就200的为什么不能一批多少个就多少个，弄成200 超过了
> 那不是又要从头开始很慢啊

## 结论先说：三个都在跑，没有排队

Pacer 按 `{base}|{appKey}` 分组（`miaoshou.py: pacer_for(...)`），
三个客户是三个不同的妙手账号、三个不同 appKey，**互不影响**。
`claim_job_service.run()` 也没有全局锁。现场实测：

```
clm_5cc27deca106  acc=3 蒋新宇  shop=18749000  200/267
clm_34f37c07387d  acc=4 赖彩红  shop=19567258  100/480
clm_e1bbf49a9142  acc=8 奚佳玥  shop=19974446    0/480
```

三条认领线程同时在 `do_poll` 里等上游响应 —— 是真并发。

「好像只有蒋新宇的在弄」是因为他的批次刚好在刷新数字；赖彩红那个也在跑，
奚佳玥那个卡住了。**观感问题，不是排队问题。**

## 真问题一：准备无货源商品时没有时间上限

两个批次卡在 `stage=copying`、`created=0` 十几分钟（奚佳玥 296 秒、
蒋新宇 1158 秒）。失败链：

```
common_box_list() 拿不到 status=success 的公共箱载体
  → common_id=None
  → 走链接池 take_link() 现采
  → fetch_items(url)            ≤90s（单次读超时）
  → wait_until_collected(...)   12 轮 × 3s = 36s
  每条链接失败 ≈ 126 秒
  max_rounds=8 → 一圈 ≈ 17 分钟
```

而且**中途不写数据库**，界面上一直是「0% + 正在批量复制采集箱载体」，
完全分不清是在跑还是死了。

### `request_timeout` 为什么没兜住

`httpx.Client(timeout=90.0)` 展开成 `Timeout(connect=90, read=90,
write=90, pool=90)` —— **每个阶段各自 90 秒，没有整体截止时间**。
上游只要每几十秒吐一点数据，read 超时永远不触发，连接可以挂很久。

httpx 本身不支持端到端超时；强行用线程看门狗会破坏连接池状态。所以：

- `connect` 压到 30 秒（建连不该等 90 秒）；
- 真正的兜底放在 `collect_carriers` 的**整体时间预算**上。

### 修法

```python
COLLECT_TOTAL_BUDGET_SECONDS = 360.0     # 建载体整段 6 分钟硬上限
COLLECT_PER_LINK_BUDGET_SECONDS = 90.0   # 单条链接最多等 90 秒
```

超预算时报可执行的错，而不是干等：

```
准备商品资料超时（已用 6 分钟，已建出 0 / 100 件），请稍后重试这 100 件
```

### 顺带把「卡住时能看的东西」补上

进度事件新增 `built / need / attempt / rounds / elapsed`，前端
`claimStageHint()` 把它们说成人话：

| 场景 | 显示 |
|---|---|
| 第 3 次尝试、已用 250 秒 | 第 3 次尝试准备货源 · 已建出 0 / 还缺 100 件 · 已用 4 分 10 秒 |
| 等妙手采集 | 正在等妙手采集（第 4 / 12 次） |
| 这条货源失败 | 这条货源准备失败，正在换下一条 |

细节：`attempt=1` 不显示（正常路径不该被噪音填满）；`elapsed < 90` 秒不显示。

## 真问题二：每组重建类目树

`category_trees` 原来是 `collect_and_fill_carriers()` 的局部变量，
每进一组重建一次。267 件分 3 组 = 多查 2 次，每次 3~5 个上游调用
（Pacer 0.9 秒/次）。

负责人问的「200 超过那不是又要从头开始很慢啊」就是这一类：
**分组本身是上游硬限制**（`if len(items) > 100: raise MiaoshouError
("一次最多认领 100 个商品")`），改不了；但组间可以共享状态，不该重做。

修法：`claim_job_service.run()` 在分组循环外建一次 `category_trees`，
透传给 `publish_service.publish(_category_trees=...)`
→ `collect_and_fill_carriers(category_trees=...)`。

## 现场结果

蒋新宇那批最终 **266 成功 / 1 失败**，失败原因：

```
结果未知，请先核对采集箱：妙手接口失败：下游服务响应超时
```

那 19 分钟「空闲」不是卡死，是在等这一件的上游响应 —— 也正是本次
加上预算要防的情况。失败件按现有规则不自动重试（结果未知），
留给人工核对，这是对的。

## 测试

```bash
cd server && python -m pytest tests/test_collect_budget.py -q
# 5 passed
cd web && node --test src/features/warehouse/claimEta.test.mjs
# 19 passed（新增 6 条采集阶段）
```

回归：`test_carrier_copy.py` 仍是那 11 个基线失败，无新增。

## 别踩回去

- **不要**以为「只有某一个在跑」就是排队。Pacer 按 appKey 分组，
  先查 `accounts.app_key` 和批次 `account_id` 再下结论。
- **不要**用 `httpx.Client(timeout=90.0)` 当端到端超时。它是分阶段超时，
  上游慢慢吐字节时永不触发。
- **不要**把 `COLLECT_TOTAL_BUDGET_SECONDS` 设得比「一条链接最坏情况」
  还小（90 + 12×3 = 126 秒），否则一条都试不完就报错。
- **不要**为了「一批到底」去掉 100 件分组。那是妙手硬限制。
  能省的是组间重复准备（类目树、仓库 ID），不是分组本身。
