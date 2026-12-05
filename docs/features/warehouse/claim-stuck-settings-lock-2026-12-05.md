# 认领任务全部卡在 0%（settings 单行表行锁）— 2026-12-05

## 现象

负责人截图：三个认领任务同时在线，界面全是 **0%**。

| 任务 | 店铺 | 状态 | 创建 |
|---|---|---|---|
| `clm_1b3e01ea322d` | 马薇 / jinwang&shop | 进行中 0% | 11:07 |
| `clm_8b078fb2e534` | 裴薇 / peipei&shop | 进行中 0% | 10:56 |
| `clm_6f3dd308e968` | （第三个） | 进行中 0% | 11:07 |

其中两个 `updated_at` 已经 **47~58 分钟没动过**。

## 取证过程（不是猜的）

### 1. py-spy 抓线程栈

```
post (services/miaoshou.py:497)
  _post_once (services/miaoshou.py:404)
    read (ssl.py:1161)          ← 等妙手回响应头
```

同时另一条线程停在：

```
wait (psycopg/connection.py:495)
execute (psycopg/cursor.py:113)
```

→ 一半线程在等上游 HTTP，一半在等数据库。

### 2. pg_stat_activity 抓锁

```
pid=1668014  idle in transaction  1179s
             UPDATE settings SET updated_at=$1 WHERE settings.id = $2::INTEGER
pid=1670973  active wait=transactionid 177s
             UPDATE settings SET updated_at=$1 WHERE settings.id = $2::INTEGER
```

连续 40 秒采样，两个 pid 的计时**只增不减** —— 确认是真互等，不是慢。

### 3. pg_locks 定位表

```
pid=1670973 active mode=RowExclusiveLock granted=True 事务260s
pid=1668014 idle in transaction mode=RowExclusiveLock granted=True 事务1261s
relation = 'settings'
```

### 4. py-spy 再抓，拿到完整调用链

```
run (services/claim_job_service.py:655)          ← 认领主事务
  publish (services/publish_service.py:1353)
    harvest_from_payloads (services/carrier_service.py:423)
      add_links (services/carrier_service.py:360)
        put (services/setting_service.py:37)     ← flush → UPDATE settings
```

## 根因

`settings` 是 **单行 id=1 的全局键值表**（`Setting` 模型，`key` 唯一 + `id` 主键）。

链路上任何一次 `setting_service.put(db, ...)` 都会 `db.flush()` → `UPDATE settings SET ... WHERE settings.id = 1` → **持有这一行的行锁，直到主事务提交才释放**。

而认领任务的主事务是**横跨上游 HTTP 调用**的：

```
开事务 → 读商品 → 调妙手认领（网络，几秒~几分钟）
      → harvest_from_payloads 里 put() 拿 settings 行锁
      → 继续调妙手 → ... → 最后 commit
```

于是：**妙手慢多久，这把行锁就被捏多久。**

其他任务的 `put()` 排在同一个锁后面；更糟的是**进度写入也是 `UPDATE batches`（同一 DB，走同一个连接池）**，一样被堵。所以界面永远 0% —— 不是没在跑，是**进度根本写不进去**。

## 修复

原则：**货源池是附属数据，不该握着全局单行表的锁去堵主业务。**

### 新增两个函数（`server/services/setting_service.py`）

| 函数 | 用途 |
|---|---|
| `put_isolated(key, value, *, db=None)` | 独立会话 + 独立短事务写入，写完立刻 commit |
| `mutate_isolated(key, mutator, *, db=None)` | 独立会话里 `SELECT ... FOR UPDATE` 做**原子读-改-写** |

拿锁的时间从「上游多久」缩到「一条 UPDATE 多久」。

### 为什么要 `mutate_isolated` 而不是只用 `put_isolated`

`take_link` / `mark` 是**读-改-写**：

```
任务A 读 [1,2] → 取走1 → 写 [2]
任务B 读 [1,2] → 取走1 → 写 [2]      ← A 的取用被覆盖（丢失更新）
```

同一个货源会被重复取用。所以这两个必须用 `SELECT ... FOR UPDATE` 串行化。

### SQLite 分流（重要）

SQLite 只允许一个写者，开独立连接直接 `database is locked`（实测）。

```python
if db is not None and db.get_bind().dialect.name == "sqlite":
    _put(db, key, value)   # 退回调用方会话
    return True
```

SQLite 本来就没这个病（库级写锁、提交即放），所以本地单机模式保持老行为，只有 PostgreSQL（生产）走隔离连接。

### 改动清单

| 文件 | 改动 |
|---|---|
| `server/services/setting_service.py` | 新增 `_put` / `put_isolated` / `mutate_isolated` |
| `server/services/carrier_service.py` | 5 处写池 + `take_link` / `mark` 改为隔离事务 |
| `server/tests/test_link_pool_locking.py` | 6 条测试（3 条 PG 专属） |

## 验证

### 真实 PostgreSQL（生产库上跑）

```
方言: postgresql
1) put_isolated 返回: True
   回滚后仍存在: True 值: {'links': [{'url': 'a'}]}   ← 独立连接生效
2) 主事务持锁期间排队: True
   主事务结束后完成: True 结果: [{'n': 1}]           ← 行锁语义正确
```

### 部署后 40 秒连续采样

```
20 次采样（40秒）内，最长 idle-in-transaction: 0 秒
判定: 正常（无长事务捏锁）
```

### 回归防线

`test_carrier_pool_never_uses_shared_session_put` 是**源码级断言**：

```python
assert "setting_service.put(db, LINK_POOL_KEY" not in source
```

以后谁把它改回主会话 `put`，测试立刻失败 —— 这比运行时测试更能防住复发。

## 教训

**单行全局表 + 长事务 = 全局串行化。** 任何一张「只有一行」的配置表，都不该在横跨网络 IO 的事务里写。写附属数据就开独立短事务。

同类风险点（后续要查）：`share_service.probe_writable` 也在 `settings` 上做 INSERT/UPDATE/DELETE，虽然是自己开连接且立刻 rollback，但仍会短暂持有该表锁。

## 为什么之前「保证不会卡住」是错的

我之前的修复都在**上游超时/重试/协调**上（`_reconcile_claimed_draft`、BUSY 等待、启动恢复），方向是「妙手慢怎么办」。

这次的真因完全不在那条线上 —— 是**自己数据库里的行锁**，妙手一点问题没有（`clm_1b3e01ea322d` 就一直在正常推进）。

结论：下次说「保证」前必须先抓现场栈和锁，不能只顺着上一次的思路补。

---

# 同类问题排查（2026-12-05 第二轮）

修完 `settings` 后必须回答一个问题：**还有什么地方是「写库拿锁 → 跨上游 HTTP → 才提交」**？

逐个查了认领/发布链路上的 flush/commit 与 HTTP 调用顺序，又抓到 **2 处同源问题**：

## 第 2 处：价格重算后横跨认领 HTTP

`server/services/publish_service.py`（认领前）

```python
collect_box_service._reset_claim_prices_to_purchase(...)   # 改 products 行
carrier_service.harvest_from_payloads(db, payloads)
client.common_box_list(...)                                # ← HTTP
carrier_service.harvest_from_common_box(db, box_rows_)
db.flush()                                                 # ← 这里才落 products 行锁
...
collect_and_fill_carriers(...)                             # ← 又一段 HTTP（最慢）
```

`products` 行锁从 flush 一直持有到 `claim_job_service.run` 的最终 commit，
中间横跨两段上游调用。别的任务碰到同一件商品就卡住。

**修法**：价格重算后立刻 `db.commit()`，把锁缩到写库那一瞬间。

## 第 3 处：认领结果写入后横跨后续 HTTP

同一文件（认领结果落库处）原本：

```python
product.collected = state
product.claimed = True
product.claimed_shop_id = ...
warehouse_service.bump_revision(product)
db.flush()          # ← 行锁拿住
elif same_shop:     # 后面还有 delete_collect_box 等上游调用
```

**修法**：这里改成 `db.commit()`。

语义上为什么安全：`expire_on_commit=False`（见 `db/session.py:81`），
提交不会让内存对象过期，后续读不用回查；后面若上游失败，失败信息由
`_claim_chunk_outcome` 记到批次结果，不会因提前 commit 丢失——
「商品已认领」是既成事实，先落它比挂着锁等更正确。

## 已确认干净的地方

| 位置 | 结论 |
|---|---|
| `carrier_service.py` 内部 | 无 flush/commit，写库都在调用方 |
| `account_service.py:378` | 选账号，无上游调用夹在中间 |
| `share_service.py:531` | 切共享模式，同上 |
| `warehouse_service.py:1064` | 改自定义分类，同上 |
| `claim_job_service.report()` | 独立会话 + 立即 commit，本来就不跨 HTTP |

## 测试基线核对

改完跑全量测试并和改动前比对：

```
改动前失败数: 36
改动后失败数: 36     ← 完全一致，没有引入新失败
```

那 36 条是既有问题（`test_bulk_schedule_acceptance` / `test_automation_runs`
等），与本次改动无关——用 `git stash` 前后各跑一遍确认过。

`test_parity.py` 与 `test_automation_image_lifecycle.py` 的失败同样是改动前
就存在的（同样用 stash 验证过），不是本次引入。
