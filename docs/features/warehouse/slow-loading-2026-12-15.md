# 「软件加载特别慢」根因：pageSize=1000 把单进程事件循环卡 1 秒（2026-12-15）

> 上一轮交接时的状态是「没有结论，不要凭猜测下判断」。这一轮抓到了现场。

## 结论（一句话）

**0.1.88 客户端把「每页条数」选成了 1000**：`GET /api/v1/warehouse?pageSize=1000`
一个请求在单进程 uvicorn 里要 **0.93~1.0 秒**，期间 psycopg 的 `json.loads`
一直占着 GIL、事件循环拿不到执行权 → **同一秒所有其他请求一起 +1 秒**。
服务器 CPU 98% idle、load 0.4 完全对得上：这不是持续负载，是一次性的 GIL 独占。

## 证据链（全部实测，非推测）

### 1. py-spy 抓到 GIL 占用（17:59:15，正好是那条慢请求）

```
Thread 0x7F47077FF640 (active+gil): "AnyIO worker thread"
    raw_decode (json/decoder.py:353)
    load (psycopg/types/json.py:260)
    fetchall (psycopg/cursor.py:282)
    ...
    all (sqlalchemy/orm/query.py:2673)
    list_products (services/warehouse_service.py:954)      ← 就是它
    list_warehouse (api/warehouse.py:134)
    run (anyio/_backends/_asyncio.py:1100)
--- system ---
load average: 0.06, 0.15, 0.32        ← CPU 空闲
python  %CPU 2.3                       ← 但 GIL 被这根线程占着
```

同秒 nginx access log 里对应的是：

```
120.229.209.3 - - [15/Dec/2026:17:59:15 +0800]
"GET /miaoshou-platform/api/v1/warehouse?page=1&pageSize=1000&accountId=12&claimAccountId=12&sort=savedDesc"
200 350919   ← 350 KB 响应；同一秒发了两条（前端重复取了）
```

### 2. 按 pageSize 量延迟（服务端 TestClient，真实生产库）

| pageSize | 耗时 | 响应大小 |
|---|---|---|
| 20 | 0.06 ~ 0.15 s | 81 KB |
| 100 | 0.16 s | 323 KB |
| 200 | 0.25 ~ 0.48 s | 682 KB |
| 500 | 0.46 ~ 0.76 s | 1.68 MB |
| **1000** | **0.93 ~ 1.01 s** | 2.33 MB |

### 3. cProfile：pageSize=1000 的 1 秒花在哪

```
service=1.007s  encoder=0.155s  dumps=0.040s  bytes=2428641

psycopg json.loads   4278 次  0.30 s   ← 706 行 × 6 个 JSON 列，C 层解码不释放 GIL
serialize            706 次  0.27 s   （derived_values 0.22 s）
sqlalchemy all()     8 次    0.60 s
```

### 4. 为什么「服务器很干净」却慢

- /api/system/health 平时 6 ms；同一时段高频探针抓到 **590 ms / 353 ms** ——
  全进程都在等 GIL，不只是仓库接口。
- 慢请求日志里 `/warehouse` 0.85~3 s、`/claim-jobs` 1.0~1.7 s 都是这 1 秒
  的陪跑；`/collect-box` 与 `/shops` 的 ~1 s 是妙手上游本身（±2 s 内都能
  找到对应的 httpx 调用），两回事。
- 16:57 那次「26 个接口同时变慢」= 重启后 5 个恢复的图片线程 + pageSize=1000
  请求同时压着；load 0.06 也是这样被 GIL 卡出来的。

## 修法

| 位置 | 改动 |
|---|---|
| `server/api/warehouse.py` | 新增 `PAGE_SIZE_HARD_CAP = 200`；`list_warehouse` 里 `pageSize = min(pageSize, PAGE_SIZE_HARD_CAP)` 软收口（schema 仍 `le=1000`，老客户端不 422 白屏），响应里 `pageSize` 也回 200，前端页数能对上 |
| `web/src/features/warehouse/WarehousePage.tsx` | `PAGE_SIZE_OPTIONS` 从 `[20,50,100,200,500,1000]` 收到 `[20,50,100,200]` |
| `server/tests/test_warehouse_page_cap.py` | 3 条回归（常量=200、路由 clamp、前端选项不含 500/1000） |

版本 **0.1.112**，已部署（`python -X utf8 scripts/deploy_server.py`）。
`/api/system/health` 返回 `"version":"0.1.112","db":"ok"`。

## 给负责人的操作口径

- 每页条数**不要选 1000**（现在最多 200，旧客户端再选 1000 也会被服务端收住）。
- 想一页看全部 → 用 200 一页翻，或用搜索/分组缩小范围。
- 另：两份旧客户端（0.1.85 / 0.1.88）还在同时连着；它们的每页选项里还有
  500/1000，升级到 0.1.112 之后就没有了。

## 2026-12-15 修正：200 上限被负责人否掉，回到 1000（0.1.113）

负责人原话：「你这个都要显示中文啊，怎么可能别选 1000 了，我要全选然后认领采集箱啊这样我选很麻烦」

- `api/warehouse.py`：`PAGE_SIZE_HARD_CAP` 改回 **1000**（不再 clamp 到 200）
- `web/.../WarehousePage.tsx`：`PAGE_SIZE_OPTIONS` 恢复 `[20,50,100,200,500,1000]`
- 事实仍在案：pageSize=1000 一请求 0.93~1.0 秒，期间别的请求一起慢。
  「1000 可用 + 不拖慢别人」要同时满足，得把那 1 秒的重活降下来/移出主进程
  （候选：defer 不用的 JSON 列、派生字段缓存、列表走子进程），不是关入口。
- 测试 `tests/test_warehouse_page_cap.py` 锁住「1000 保留」这个口径。
