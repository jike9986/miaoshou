# 成品仓库 · 任务清单

## 已完成

- [x] SKU 颜色/尺码显示乱码（v0.1.24）：改用全局 `flatIdToLabel` Map
- [x] 编辑后商品从自动化结果消失（v0.1.24）：三个写接口补同步 `draft_verified_revision`
- [x] 仓库缓存不刷新（v0.1.24）：运行结束时 `invalidateQueries({ queryKey: queryKeys.warehouse.all })`
- [x] **列表页加载 654 KB 原图**（v0.1.26）：卡片只显示 200×200，一页 20 件 ≈ 13 MB。
      入库时生成 `products/thumbs/<stem>.jpg`（200px，8~12 KB），`warehouse_service.serialize` 加
      `imageThumb`，前端 `ProductCard` 用 `product.imageThumb || product.image`（取不到回退原图）。
- [x] **PNG 当照片存**（v0.1.26）：`promote_to_product_zone` 入库时统一转 JPEG q92，
      带 alpha 的先合白底再转（直接 `convert("RGB")` 会变黑底）。详见
      [image-pipeline/spec.md](../image-pipeline/spec.md)。
- [x] **翻译阶段流量翻 4 倍**（v0.1.26）：`image_service.SHRINK_LIMIT` 2 MB → 500 KB、
      `SHRINK_MAX_SIDE` 1600 → 1200。单张翻译往返从 ≈15 MB 降到 ≈2 MB。
- [x] **存量图没变小**（v0.1.26）：新增 `scripts/optimize_product_images.py`（plan/thumbs/convert
      三模式）。实测 4,277 张 → 缩略图 44 MB；1,072 张 PNG/WebP 转 JPEG，
      `products/` 从 2,733 MB 降到 959 MB（省 1,774 MB，约 65%）。
- [x] **nginx 缓存头**：`location ^~ /tk-product-automation/` 早已发
      `Cache-Control: public, max-age=31536000, immutable`，2026-11-19 用 `curl -I` 复核确认。
- [x] **BUG：转换后 `automation_images` 列漏改**（v0.1.26，我自己引入的）：
      `optimize_product_images.py` 的 convert 只重写了 6 列（cover / images /
      detail_images / sku_properties / payload / collected），漏掉
      `products.automation_images`，导致 31 个在用商品在自动化结果页
      229 处图片地址指向已删除的 .png（挂图）。
      修法：列清单改成 `information_schema` 动态发现；另写
      `scripts/fix_converted_image_refs.py` 扫全库补漏（按「旧文件不存在 且
      新 .jpg 存在」才改，带 --dry-run），已跑完，229 处清零。
- [x] **审计口径修正**：判断「孤儿图片」不能只扫 `products` 表 ——
      `image_jobs`（翻译任务）也存图片地址，900 条引用会被误判成孤儿。
      全库扫（161 个文本/JSON 列）后真实孤儿 **38 个文件 / 7.0 MB**，
      不是最初报告的 848 个。

## 已完成（v0.1.28，2026-11-19）

- [x] **定价汇率按站点取（P0）**：`resolve_rate_with_source` 原来调
      `exchange_rate.cached_rate()` / `live_rate()` 时不传币种，两个函数默认
      `DEFAULT_CURRENCY = "MYR"`，于是菲律宾/泰国/越南/新加坡**全部用马来汇率
      算本币报价**。菲律宾 35CNY/0.6kg 算出 379.30 PHP，妙手官方是 796.54 PHP
      —— 只有 47.6%，发出去就是亏本卖。修法：按 `template.site` /
      `freightTable.currency` 定币种，兜底也用 `fallback_rate(currency)`。
      修复后菲律宾 796.47 PHP（差 0.07，纯四舍五入），五站点全部正确。
      详见 `docs/features/warehouse/price-and-groups-2026-11-19.md`
- [x] **颜色上限对一半商品失效（BUG-015）**：写死 `attrId == "100000"` 认颜色
      维度，生产库一半商品该字段是 `None`/空串。改为三级判定
      （attrId / 属性名 / 值上挂图）。
- [x] **颜色删了但 SKU 留着（BUG-016）**：用 `attrValueId` 比对 `skuMap` 的 key，
      真实 key 是 `;颜色值文本;尺码值文本;`，永远匹配不上，留下孤儿 SKU。
      改为同时用属性值文本和 attrValueId 比对。
- [x] **「SKU 图数量」改名「颜色数量」**：实测确认只有颜色值挂图、尺码值
      `imgUrl` 恒空，所以「保留前 N 张 SKU 图」等价于「保留前 N 个颜色」。
      功能本来就有，只是上面两个 bug 让它形同虚设。UI 标签改为「颜色数量」。
- [x] **三个受限分组权限**：自营海外仓 / 海外仓定制款 / 精品（共 18 件）
      只给老师和管理员。学员在列表看不到、接口层 403、定时任务选不到。
      新增 `services/group_access.py`。生产验证：学员可见 175 件、老师 194 件。
- [x] **一次性清理颜色超限的商品**：48 / 54 / 59 / 67 四件（颜色 10/12/29/24）
      裁到 9 个颜色，SKU 同步减少。全库复扫无超限、无孤儿 SKU。
- [x] **入库搬运 SKU 图完全失效，商品图停在临时区会 14 天后消失（BUG-017/018/019）**：
      成品仓 180 件商品里 **95 件**的图片 URL 指向 `auto-temp`（14 天自动清理），
      共 2121 处引用。三个叠加 bug：
      - BUG-017 `promote_payload_images` 遍历 `sku_image_sources()` 写的是
        `item.get("imgUrl")`，但那函数返回 `{path, kind, url, ...}` 没有这个 key，
        **循环体从未执行**，SKU 图一张没搬过。
      - BUG-018 `sku_image_sources` / `rewrite_sku_image_urls` 只认 `imgUrl`
        和 `supplementarySkuImageUrls`。妙手新数据用 `imageUrl` + `imgUrls[]`，
        这两个字段既不枚举也不替换。
      - BUG-019 `promote_payload_images` 完全没覆盖 `colorMap`（颜色图）。
      另外 `promote_to_product_zone` 遇到「临时区源文件已删、成品区有同名」时
      直接返回原地址，导致存量数据永远改不过来。
      修复后新增 `scripts/promote_warehouse_images.py` 处理存量：
      **生产已迁移 2121 处，180 件商品全部归零，0 处失效引用**。
      详见 [image-zone-promotion-2026-11-19.md](image-zone-promotion-2026-11-19.md)。
- [x] **多余颜色的图被同步搬进成品区（BUG-020/021）**：负责人 2026-11-19 指出
      「有些成品处理过只要 9 种颜色，多余的颜色是清理的，这些图片不能同步传到
      成品区」。
      - BUG-020 `apply_image_limits` 裁 `attrValueList` + `skuMap`，**不裁
        `colorMap`/`sizeMap`**。这两张表每条挂着图片地址 → 被删颜色的图留在
        payload → 入库搬运时一起搬进成品区。实测 92 件商品共 362 条多余条目、
        340 张图被误搬。
      - BUG-021 `product_standard` 判断尺码只认 `propName in ("尺码","尺寸")`，
        实际数据 propName 可能为空或只有 `attrName`（Saiz），于是尺码值
        （EUR33/32码/L(37-39)）被写进 `colorMap`。实测 product 472 的
        colorMap 20 条里 11 条是尺码。
      - 附带：`_is_color_property` 的「值里带图」兜底被历史数据骗到 ——
        早期给尺码值补过图，导致 saiz 属性被判成颜色，颜色上限拿尺码去截断。
        实测 5 件中招（472/381/395/248/392）。新增 `_SIZE_ATTR_NAMES`
        优先否决。
      修复后新增 `scripts/trim_color_map.py` 处理存量：
      **清理 96 件、383 条多余条目，361 张图不再被引用**。
      最终状态：180 件商品 / 颜色超限 0 / colorMap 超限 0 / 多属性误判 0。
- [x] **受限分组不受颜色数量上限约束（负责人 2026-11-19）**：
      「三个分组的那里面的颜色图片不受影响，超过九种都没关系」。
      自营海外仓 / 海外仓定制款 / 精品 是精品线，颜色多少由厂家定，
      裁掉等于改商品本身（SKU 少一批、颜色少几个，发出去就是另一件货）。
      - `apply_image_limits` 新增 `group_id` 参数，受限分组直接把
        `sku_limit` 置 0 并在报告里标 `skipped`。
      - 主图 / 详情图上限**仍然生效** —— 那两个是展示取舍，颜色是商品本体。
      - 新增 `group_access.is_restricted_group_id()`：不查库的快速判定，
        给手上没有 Session 的地方用（图片截断那一步只有 payload）。
      - `trim_extra_colors.py` / `trim_color_map.py` 都传入 `group_id`，
        脚本不会按「上限 9」去裁受限分组；只清混进来的尺码条目。
      生产实测：受限组 #10（group=3）设上限 3 → 颜色仍是 7 个（豁免生效）；
      普通组 #359（group=4）设上限 3 → 5 个正常裁到 3 个。
      新增 `tests/test_restricted_group_color_exempt.py` 10 条测试。

### 2026-11-24 详情页图片加载慢（已修）

负责人：「为什么剩下这些点进去图片加载的特别慢」。
实测单件商品详情页 4.69 MB / 47 秒（出口带宽仅 100 KB/s）。

- 详情页画廊、颜色小图、尺码图全部改走 `thumbs/`（200×200，8.3 KB）
- 尺码图 `size-chart.png` 1.19 MB → `size-chart-thumb.jpg` 13.7 KB（567 商品共用）
- 新增 `_ensure_derived()`：入库时对已在成品区的图补生成派生图（幂等）
- 修 `_zone_paths()` 第 3 个返回值当路径用的 bug（`_ensure_derived` 曾静默失效）
- 修 `_DERIVED_DONE` 缓存标记过早写入的 bug（失败后永不重试）
- 203 处外链图处理：192 处妙手图床 404 已失效 → 清掉；11 处 1688 图床 → 搬入自家

改后 180 KB / 1.8 秒。详见 `image-sizes-and-derived-2026-11-24.md`。

### 2026-11-27 定时任务搬图不同步 payload，商品图全 404（已修）

负责人：「为什么这些处理的图片全部没有了」。妙手详情全是空白框。

- 根因：`/etc/cron.d/aohuang-img-migrate` 每天 02:00 的
  `migrate_autotemp.py` 只改 `detail_images`/`images` 两个遗留列，
  **完全没碰 `payload`**；而妙手读的是 payload 里的 `notes` /
  `skuPropertyList` / `imgUrls`。文件被 `unlink` 搬走后地址全 404
- 旧列残留 0 条（看起来迁移完成），payload 里 84 条死地址 —— 藏了很久
- 附带：cron 不看 `automation_result`，把待确认商品的图也搬了，
  绕过 `save_from_collect_box` 的 `if not automation_result` 保护
- 修：payload 同步（含 `notes` 这段 HTML 里内嵌的地址）、
  待确认的跳过、文件已被搬走的只改地址不搬文件
- 另修扩展名不匹配：文件 `.jpg`、地址写 `.png`（内容哈希相同）
- 复验：330 件商品 5110 个地址 **全 200，0 失败**
- 详见 `../image-pipeline/cron-promote-payload-desync-2026-11-27.md`

### 2026-11-30 切账号后默认认领到别人的店里（已修）

负责人：「点过别人的店，切账号后 shopId 不变，静默认领到别人店里。」

- 根因：`features/stores.ts` 的店铺存档只写 `shopId`，不写账号。
  `shopId` 只在妙手账号内唯一，切账号后旧值仍被当成有效选择
- 修：存档改 `accountId:shopId`；读取时校验账号，对不上返回 null；
  老存档（裸 shopId）一律丢弃
- 业务页统一用 `useScopedShopId(accountId)`（`WarehousePage` 认领/发布、
  `AutomationPage` 自动分配），账号对不上时走「请先选择店铺」分支
- 新增 `web/src/features/stores.scoped-shop.test.mjs` 7 条用例
- 详见 `shop-scope-account-2026-11-30.md`

### 2026-11-30 认领失败看不出真因（已修）

负责人：「载体创建中断：还有 1 件载体没能建成」看不出真因，
实际是妙手接口连续 20 分钟超时。

- 新增 `carrier_service._upstream_failure_hint()`：把 `MiaoshouError.kind`
  折成「妙手接口超时 / 响应超时 / 限流 / 连不上」等一句话结论
- 件级重试用尽时带真因：「妙手接口响应超时，请稍后重试（…已自动重试 3 轮）」
- **回执残缺单独处理**：妙手可能已建出草稿，劝重试会造重复草稿，
  文案改成「请先到采集箱核对，勿重复操作」
- 去掉「载体创建中断：」这层包装；技术原文放 `details["upstream"]`
- 详见 `upstream-error-wording-2026-11-30.md`

### 2026-11-30 认领进度一直 0%、没有预计时间（已修）

负责人：「这个认领的时候最好有对应的预计时间啊什么的，因为一直是 0
其实很慢，已经五分钟了还是显示这个」。

三层原因，都不是「卡住」：

- **复制阶段没有进度源**：`claim_job_service.report()` 的白名单把
  `carrier_created` 的 `created` 丢了，复制期间 `processed` 恒为 0。
  100 个空草稿要 3~5 分钟，于是「五分钟还是 0%」
- **一条脏数据让重试空转 77 分钟**：`sourceAttrs[21].value 长度不能超过
  255 个字符`（今天报了 102 次）。旧载体规格值超长，整份回写被拒；
  而该错误 `kind=unknown` 被判可重试 → 3 轮 × 熔断退避 × 外层 3 次
- **没有时间预期**：只有百分比，看不出是慢还是死

修法：夹住超长规格值（`_clamp_attr_values`）、字段错误立刻抛、
进度白名单放行 `created` + `startedAt`、前端纯函数算 ETA
（`claimEta.ts`，9 条用例）、补齐阶段文案。

用那批 267 件的真实节奏回代：`2分 0%→已建出 30/267`、
`17分 34%→还剩约 32 分`。详见 `claim-progress-eta-2026-11-30.md`。

### 2026-11-30 速度显示 12~15 秒/件，波动大（已修）

负责人看到上线后的 ETA：「12.0 秒/件 15.0 秒/件 为什么这么慢波动这么大」。

按 server.log 逐批实测，**稳态其实是 3.6~5.8 秒/件**：

| 件数 | 均速 | 第1件 | 稳态 |
|---|---|---|---|
| 268 | 3.8s | 14.0s | 3.8s |
| 576 | 4.0s | 6.0s | 4.0s |
| 199 | 3.7s | 20.0s | 3.6s |

首件要额外做建仓查询、类目树、类目元数据（整批只做一次），所以首件 6~26 秒。
第一版 ETA 用 `已用时间 / 已完成件数`，把这笔一次性开销永久摊进分母，
前几件就算出 12~15 秒；而且 `startedAt` 每组重置、`done` 跨组累计，
两个量不同源相除，第二组的值没有意义。

修法：`startedAt` 改名 `groupStartedAt`（明确组内口径），速度改用
`(组已用 - 首件预热) / (processed - 1)`。回代 268 件那批：第 10 件后
稳定在 4.1~4.7 秒。

**速度上限在上游，不在我们这边。** 试过把 bind 挪到生产者线程（单件 4 次
调用降 3 次），撤销了 —— `Pacer.wait()` 全局串行，挪位置不减少总调用数。
关掉 Pacer 只快 12%（2026-11-20 实测：客户端不睡，上游自己慢 2.7 倍）。

详见 `claim-progress-eta-2026-11-30.md` 第二版。

### 2026-12-01 三客户并发认领：不是排队，也没卡死（已修显示）

负责人：「三个客户同时采集四百多个…好像就蒋新余的在弄，其他的要等这个
弄完吗」+「一批就 200 的为什么不能一批多少个就多少个」。

结论三次修正，前两次都被负责人质疑推翻：

1. **不是排队** —— Pacer 按 `{base}|{appKey}` 分组，三个 appKey 互不影响，
   `run()` 也无全局锁。这条成立。
2. **「公共箱缺载体」是错的** —— 实测五账号各有 19~20 条 success，
   且公共箱**按账号隔离**（`tools/probe_common_box_scope.py`，
   五个账号返回内容和 ID 区间全不同）。
3. **「卡死十几分钟」也是错的** —— 那段时间每分钟 57~96 次上游请求，
   进程满负荷。`created=0` 只是「第 3 组刚进来、第一件还没建完」的
   正常初始值，而这个字段每组重置，所以跨组必然闪一次 0%。
   （`tools/probe_created_zero.py`）

单件固定 5 次上游调用，一次都省不掉：`edit_common_collect_box_detail`
（复制的是快照，必须复制前改链接，已幂等跳过相同的）+ `claimed` +
`claim_to_shop`（多店铺不绑必报错）+ `get_shop_collect_item_info`
（要 ossMd5 做乐观锁）+ `save_shop_collect_item_info`。
× Pacer 0.9~1.5s ≈ 5~7 秒/件，这就是上限。

真正修的是**展示层**：`created` 归零改为 `built/need/attempt/elapsed`
存活信号；速度改用 `groupStartedAt` 并扣首件预热；建载体加 6 分钟预算。

顺带独立修掉：`httpx.Client(timeout=90.0)` 是分阶段超时不是端到端超时
（connect 压到 30 秒 + 业务层预算）。**这条不是本次卡住的原因。**

详见 `claim-concurrency-2026-12-01.md`。

## 已修复（0.1.99）

- [x] **「货源链接采集失败」= 妙手账号没授权 1688 采集源**（v0.1.99）：
      账号 `liuhaihua`(34) 调 `fetch_items` 回
      `妙手接口失败 [fail]：未授权【阿里1688】，请先授权`，公共箱/采集箱均 0 行。
      属**授权问题不是代码问题** —— 需用该账号去妙手后台授权「阿里1688」采集源。
      代码侧修的是「不空转 + 说人话」：
      · `collect_carriers` 遇凭据类错误**第一次就停**（24~30 秒 → 3.8 秒）
      · `collect_and_fill_carriers` 不再把 `CarrierError(permanent)` 折成字符串
        （整批 119.7 秒 → 7.6 秒，这是端到端才抓出来的第 4 层丢失）
      · `claim_job_service` 写 `Batch.errors[{kind:"permanent", needAuth, channel,
        message, action}]` + `progress.{permanent,needAuth,reason,action}`
      · 前端卡片直接展示（不必点「查看明细」），并标明「重试不会自己好」
      · 任何有失败件的批次至少有一条可读原因（`_ensure_failure_reason`）
      详见 `permanent-error-visibility-2026-12-08.md`。

## 待完成

- [ ] 软删除恢复：被删除的商品可从"回收站"恢复（目前删了就没了）
- [ ] 批量发布：自动化结果页支持一次选多个商品发布（当前只能逐个）
- [ ] 图片本地上传：用户可以在仓库直接上传本地图片替换（当前只能输入 URL）
- [ ] 自动化结果导出：导出为 Excel 便于离线核对

- [x] **成品仓库 627 件上架违规全量体检**（v0.1.99）：
      负责人「产品上架店铺一直违规」。
      标题：627 件全查，621 件合规，**0 件严重违规**，6 件 `terlaris`/`terbaik`
      绝对化用语待删（全在 `C lm shop`）。
      图片：627 件 / 2923 张（实际扫描 4711 张含重复）全扫，
      **确认违规 18 件 + 隐性仿牌 4 件**，全部集中在两家店：
        · `C HYY SHOP` 24 件 blocker —— 中文文案图（工厂招商/尺码表/
          「我是厂家无中间商」）、CHANEL/Dior logo、Hermès H 扣仿牌、
          Lazada/Shopee 平台墙、淘宝链接水印
        · `Csupershop` 9 件 blocker —— 1688 链接水印、
          `Pilihan Terbaik` 自制荣誉徽章、Gucci 绿红绿织带配色
      另有 8 件是 OCR 误报（把图案/背景认成汉字），已逐张看图排除。
      **根因：违规出在图片，不在标题。**
      详见 `上架违规体检-2026-12-08.md`。

      技术事故：第一版脚本单进程跑 627 件 OCR 把生产机压死（内存泄漏，
      见 `rules.md`「任何吃 onnxruntime 的脚本必须走短命子进程」）。
      改用 `_audit/image_audit_safe.py`（一批一子进程 + setrlimit 2GB +
      MemAvailable 体检 + 批间 sleep + jsonl 续跑）后 35.3 分钟跑完，
      可用内存全程稳定 6.6GB，生产零影响。

## 认领任务断点续跑 + 载体复用（2026-12-11，v0.1.101）

负责人：「批次里面如果成功覆盖的就会打上标记，而失败和没有开始覆盖的
都没有，下次继续恢复任务的时候就会把前面失败的和没有做完的全部弄完，
其次没有建出来的载体还是接着弄懂吗，我要的以后也没问题懂吗」。

### 事故背景

607 件认领跑成 397 成功，采集箱却有 **500 条**（全是同一件商品
`commonId=4196183494` 的不同草稿，16:30–17:06 匀速刷了 36 分钟）。
差额 103 条是覆盖失败/中断留下的空壳载体，**因为批次表不存载体 ID**，
续跑只能重建，越跑越脏。

### 改动

| 文件 | 改动 |
|---|---|
| `models/batch.py` | `BatchItem` 新增 `carrier_id`（BigInteger）+ `carrier_stage`（String16） |
| `migrations/versions/20261211_0001_carrier_resume.py` | 新增迁移（含 `ix_batch_items_carrier` 索引） |
| `services/claim_job_service.py` | `_mark_item_carrier` / `_mark_items_covered`；`report` 里把 `carrier_created` 落库（**只 flush**）；`continue_job` 改捡 `pending`+`failed` 并带 `reuseCarriers` |
| `services/publish_service.py` | `publish` 新增 `_reuse_carriers`，按组换成本组下标 |
| `services/carrier_service.py` | `collect_and_fill_carriers` 新增 `reuse_carriers`：复用载体先入队，生产者只补缺失 |
| `scripts/deploy_server.py` | 补 `models/batch.py` + 迁移文件进 FILES |

### 验证

```
线上版本 0.1.101，db ok
新列: [('carrier_id','bigint'), ('carrier_stage','character varying')]
索引: ['ix_batch_items_carrier']
标记测试: 3600115237 built
续跑捡 failed: True / 带 reuseCarriers: True / 载体支持复用: True
```

测试：`tests/test_claim_resume_carrier.py` 新增 13 条；
`tests/test_claim_continue.py` 按新口径重写（3 条）。
认领相关 22 条全过。

### 你现在的操作

点「继续未完成」不再只跑 pending —— **207 件 pending + 3 件 failed 一起跑**，
其中已经有载体的那部分直接复用草稿，不会再往采集箱里灌新草稿。
成功后标记 `covered`；再中断也能接着来，不会丢进度。

---

## 类目「舞鞋」事故：父级类目不许再取第一个孩子（2026-12-15）

### 现象

负责人：「类目很多是舞鞋」。库里对出来：**41 件**商品的 `products.cid = 834696`
（运动鞋）而 `payload.cid = 603171`（舞鞋）—— 写进妙手的全都是舞鞋。

### 根因（查证，不是猜）

| 查证项 | 结果 |
|---|---|
| `resolve_leaf_cid("834696", hint="运动鞋")` | 真实 MY 树上返回 **603171** |
| 834696「Kasut Sukan / 运动鞋」 | `isLastLevel=0`，**父级**，20 个孩子 |
| 它的第一个孩子 | **603171「Kasut Menari / 舞鞋」** |
| 旧逻辑 | 父级一律 `first_leaf()`（BFS 取第一个叶子）→ 就是 603171 |

「第一个叶子」只是 API 返回顺序，没有业务含义。另一个同源坑：`name_hint`
是子串匹配（hint 为「鞋」就会命中第一个含“鞋”的叶子）。

### 修法（`services/carrier_service.py::resolve_leaf_cid`）

只有这几种情况会自动换 cid，其余**保持原 cid 并打警告**（带候选清单）：

1. cid 本身已是可用叶子 → 原样返回；
2. 父级**只有一个叶子后代** → 用它；
3. 类目名与 `name_hint` **完全相同**（中文名或站点名）→ 用它；
4. **标题**命中 `category_service.CATEGORY_RULES` 的品类词 → 在该父级的叶子
   后代里唯一命中那个 → 用它（和入仓时给「没 cid」商品标跑步鞋的是同一套词表；
   负责人 2026-12-15：「正常不是都标好了什么跑步鞋什么的吗」）。

顺带：`product_service.KNOWN_CATEGORY_NAMES` 里 `"603171": "运动鞋"` 是错的
（603171 是舞鞋）→ 改成「舞鞋」。

### 测试

`server/tests/test_leaf_category.py`（15 条）：
父级不再被猜成任何叶子（原样回归）、hint 完全匹配、标题品类词命中、
标题词命中但不在本父级叶子里 → 不越级、只有唯一叶子、未知 cid 只认完全同名、
停用叶子不选、树不可用保持原值、警告里带候选清单。全部通过。

### 「为什么有的显示英文」

妙手类目树里 939912 这个叶子的 `nameChinese` 本身就叫 `Inline & Roller Skating`
（`categories.name_cn` == `name`），不是本地翻译弄丢的。库里这种叶子共有 111 个
（水果类：Apples, Salak & Pears…）。要中文要么在妙手改类目名，要么展示层补映射。

## 认领到采集箱「暂停」（2026-12-15）

负责人：「成品仓库认领到采集箱加入一个暂停功能」。

- 后端：`POST /claim-jobs/{batchId}/pause?accountId=`（`api/claim_jobs.py`）。
  协作式暂停：`claim_job_service` 里一个进程级 `threading.Event`（按 batchId），
  接口置位、后台线程自己在循环里看。
  - 还没开下一块 → 直接停；排队中（`pending`，等账号锁）也被暂停，不占锁。
  - 块内：`carrier_service.collect_and_fill_carriers(should_pause=...)` ——
    消费端写完当前这件就不再写入（已建出来的载体 ID 照常上报，续跑复用），
    生产端的 `collect_carriers(should_stop=...)` 也不再复制新空草稿；
    `CarrierPaused` 只是控制流，**绝不当失败记账**。
  - 批次状态 → `paused`；本块里没轮到的商品退回 `pending`（「已暂停，尚未处理」），
    `current_index` 只算已结束的件数；`paused_chunk` 时不跑 `_ensure_failure_reason`。
  - 标志放进程内存（不放 `batch.settings`）：`run()` 会用自己会话里的 batch 对象
    整体覆盖 settings，存库里会被下一次进度写入冲掉。进程重启则线程本身没了，
    由 `recover_interrupted_on_startup` 收尾。
- 续跑：现成的「继续未完成（N 件）」（`continue_job`）—— 捡 `pending/running/failed`，
  并按 `BatchItem.carrier_id` 复用上一轮建出的空壳载体，不会多建草稿。
- 前端：`ClaimJobsPanel` 在「进行中」的认领任务上多一个「暂停」按钮
  （发布任务 `publish_job` 不给），提示「已请求暂停，当前这件写完就停」；
  `stageLabels` 补 `pausing` / `paused`。
- 顺带修掉：`api/claim_jobs.py` 里 `@router.delete("/{batch_id}")` 被写了两遍。

### 测试

`server/tests/test_claim_pause.py`（3 条）：暂停后批次变 paused、已写完的记 ok、
没轮到的退回 pending、current_index 只算已结束的件数、「继续未完成」能捡回 pending；
只有认领任务能暂停（publish_job 被拒）。

其余认领/载体相关子集（test_claim_jobs、test_claim_continue、
test_carrier_copy、test_claim_busy_wait*、test_carrier_source_per_item、
test_claim_reconcile）与改动前对比：失败项完全一致，没有新增失败
（`test_carrier_copy.py` 里那几条是本次之前就已经失败的）。
顺带 `test_smoke.py::test_no_duplicate_route` 从失败变成通过（DELETE 重复装饰器修掉）。

## 2026-12-26：账号名 / 批次店铺国家 / 账号切换过滤

- **连接妙手「名字变成 mcp」**：生产审计里 `auth.connect {"name":
  "mcp_f400d2f168b847398ac91325cbaaa3b8"}` —— 名字框原来叫「备注」且排在
  「MCP 密钥」下面，两个都是纯文本框，用户把密钥贴进了名字格。
  `UnlockPage`：账号名称移到最上面、标签改成「账号名称」、MCP 下方补一句
  说明（只用于采购/订单）；提交与编辑弹窗都拦住「24 字以上纯 ASCII 串」和
  「名字 == MCP 密钥」。
- **批次店铺名后面带国家**：`claim_job_service._decorate_names` 多返回
  `shopSiteNames`（`{shopId: 国家}`，用 `SITE_NAMES` 全称，不用妙手
  `siteName` 的简称「马来」）。`ClaimJobsPanel` 显示成
  `店铺 C xyj shop（马来西亚）`。测试：`tests/test_job_names.py` 新增 1 条。
- **「只看我绑定的账号」开关**：`AccountSwitcher`（成品仓库/自动化顶部）
  在账号下拉前面加 `全部账号 / 只看我的` 按钮（localStorage
  `account_scope_only_mine`），按 `ownerOperatorId` / `boundByOperatorId`
  过滤，当前选中账号永远保留；学员侧后端不返回归属字段时开关不出现。

## 2026-12-26：认领大批量不再「卡住 / 报错停住」

负责人：「采集认领的时候我看到 200 或者其他 300 或者几百的时候会卡住为什么，
其次每次一认领多的就会错误，能不能不要报错一次认领完」。

### 为什么「卡住」（不是死，是慢 + 会停）

- 单件串行：一件要 4~5 次上游调用（复制载体 / 绑店 / 读快照 / 写商品 /
  覆盖货源链接），同一 app_key 走一个 Pacer（0.55~1.5s/次）→ 实测
  **3.2~3.7 秒/件**。200 件 ≈ 12 分钟，300 ≈ 19 分钟，784 ≈ 45 分钟。
- 妙手抖动时熔断会**整账号静默停 60 秒**（`BREAKER_COOLDOWN_SECONDS`，
  实测 16:05:46→16:07:49 有 130 秒无进展）。
- 最要命的一条：**一件的瞬时失败会把整批掐停**（见下），剩下几百件停在
  pending，界面上就是「部分失败 700/784 · 失败 4」。

### 改了什么

1. **`claim_job_service._claim_chunk_outcome`：单件「结果未知」不再掐断整批。**
   能定位到具体商品（warehouseId / sourceIndex / 唯一缺失+唯一失败）的
   `certain=False`、`stage=collect_box_verify` 等，只把那一件记成 failed
   （文案前缀「结果未知，请先核对采集箱：」），`known_outcome=True`，
   后面的块继续跑。定位不到的（多条缺失只有一句聚合错误、身份对不上、
   claimed 缺失）仍然整批停 —— 那才是真说不清。
   依据：2026-12-11 起 `carrier_id` 逐件落库，续跑复用同一个草稿，不会重复建。
2. **`carrier_service.collect_and_fill_carriers`：单件瞬时失败原地重试。**
   消费端对某一件的写入失败，若 `failureDetails` 全是 `certain=False`
   （timeout / unknown / unreachable / 5xx），或异常是
   `_is_retryable_copy_error` 认的那种，则**重试同一件**最多
   `CARRIER_ITEM_RETRY_ROUNDS`(3) 轮，停顿 `_retry_pause_seconds(client)`
   （跟着熔断器走），期间可被暂停打断（`_sleep_unless_paused`）。
   安全前提：载体草稿已建出并落库，重试只是往同一个草稿覆盖写；
   业务错误（字段超长 / 类目不存在 / 价格盖不住成本）不重试。
   新事件 `stage=fill_retry`（带 `attempt` / `rounds` / `reason`）。
3. **`claim_job_service.run` 的 `carrier_created` 记账下标修对了。**
   `sourceIndex` 是**组内**下标，旧代码写成 `item_ids[index]`（整批列表）——
   第 0 组碰巧对，第 1 组往后全部写到前 100 行上。线上证据
   （clm_7e3eb01f401a）：第 0–99 行 `carrier_id` 齐全，第 100 行往后全是
   `stage=covered` 但 `carrier_id=None` → 续跑复用清单漏掉 90% 的商品。
   改成 `chunk_ids[index]`。
4. **前端**：`stageLabels` 补 `fill_retry`，`claimStageHint` 对 `fill_retry`
   说「妙手抖动，正在重试这一件（第 N / 3 次）」。

### 测试

- `tests/test_claim_jobs.py`：`test_mapped_but_uncertain_failure_keeps_running_next_chunk`
  （原 `..._stops_...`，口径反转）、`test_unconfirmed_collect_box_result_marks_item_and_keeps_running`
  （同上）、新增 `test_mapped_uncertain_failure_is_known_outcome_so_batch_continues`
  与 `test_unmapped_uncertain_failure_still_stops`。
- `tests/test_claim_item_retry.py`（新）：瞬时失败原地重试成功、业务失败不重试、
  重试轮数有上限。
- `tests/test_claim_resume_carrier.py`：新增 `test_carrier_id_is_written_to_the_right_chunk_rows`。

## 2026-12-26：订单页计数与列表同源 + 「只看我的」改成开关

负责人：「把这个只看我的/全部账号改成一个切换按键就行了，不要多余的解释，
以及为什么没有订单还会显示数字」。

- **「只看我的」改成开关**：`AccountSwitcher`（`web/src/features/auth/UnlockPage.tsx`）
  原来是个按钮，文案在「只看我的 / 全部账号」之间翻，还带 `title` 说明
  （「已隐藏 N 个他人账号」）。现在换成 UI 库现成的 `Switch`，固定标签
  「只看我的」，去掉 title 与所有解释文案；localStorage 键仍是
  `account_scope_only_mine`。
- **「没有订单还显示数字」的根因**：待处理下面那排 `全部 / 未采购 / 已采购`
  的数字来自 `/purchase/package-tabs`（另一次上游查询 + 独立 60 秒缓存），
  而列表是在**前端拿当前这一页**（pageSize 20）自己按 `purchase.purchased`
  过滤 —— 两个来源、两个时刻、两种口径，于是出现「数字说未采购 19，
  列表却是『这个筛选项下没有订单』」（翻到第 2 页、采购记录没注解上、
  或计数缓存比列表新都会中）。
- **修法**：
  - `GET /purchase/packages` 新增 `purchaseFilter`（all/notBought/bought），
    **在服务端对全量行筛**再切片，`total` 是筛后的条数（翻页也对）。
  - 同一响应里返回 `waitProcessSplit = {all, notBought, bought}`，
    从**同一批已注解的行**数出来 —— 前端那排计数改用它，不再用 package-tabs
    的 split；采购记录注解失败时返回 `null`，前端宁可不显示数字也不显示错的。
  - 待处理这个顶层 tab 的数量也优先用 `split.all`（和「全部 20」一致）。
  - 前端 `load()` 的 query 与模块缓存 key 都带上 `purchaseFilter`；切筛选重置页码。
- 再调（同日）：开关从账号下拉外面挪进**账号下拉面板最上面**（`DropdownSelect` 新增
  可选 `header` 槽位，放在搜索框之上、不参与选项选择，回车/空格不触发明细 commit），
  标签缩短为「只看我」。
