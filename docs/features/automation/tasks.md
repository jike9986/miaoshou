# 自动化处理 · 任务清单

## 已完成（v0.1.24，2026-11-17）

- [x] 批次进度卡在 50%：`imagePlanned=0` 时 imagePercent 返回 100%
- [x] SKU 颜色/尺码显示 hex ID：改用全局 `flatIdToLabel` Map
- [x] 成品仓库不刷新：运行结束时 `invalidateQueries({ queryKey: queryKeys.warehouse.all })`
- [x] 编辑后商品消失：`review_product_quality` / `update` / `patch_product_images` 同步 `draft_verified_revision`
- [x] 重试报"已开始"：`start_item` 接受 `failed | needs_review` 状态
- [x] 执行历史与进度面板状态不一致：同上，warehouse cache 刷新修复
- [x] 页面滚动缩放：`main.tsx` 全局拦截 Ctrl+Scroll

## 已完成（v0.1.25，2026-11-17）

- [x] 批次进度完成后显示 50%：`effectivelyDone` 时强制 batchPercent=100，防止子进度短暂归零拉低平均值
- [x] 图片处理进度完成后归零：`effectivelyDone && imagesEnabled` 时强制 imagePercent=100，label 改为"已完成"而非"无需翻译"
- [x] 进度条一次跳 10-20%：改用 setInterval 1%/50ms 匀速逼近，视觉上逐格计数；Progress 条 CSS transition 从 700ms 缩短为 150ms

## 待完成

## 已完成（v0.1.25，2026-11-17）

- [x] 图片写回妙手并发控制：服务端加 `threading.Semaphore`，上限 = 前端"并行件数"（最高 5）。20 件并发时图片线程不再全部同时下载图片/写妙手，避免 OOM（此前 20 件 11 个失败的原因就是服务器 8GB 内存被 OOM-kill，不是妙手限流）。前端在 `bg_image_job` 里传 `itemConcurrency: parallel`，服务端在 `_spawn_image_translation` 前用 `_reset_image_semaphore` 重置。
- [x] 服务重启后"正在恢复"卡死：`main.py` 启动时调 `recover_interrupted_runs_on_startup()`，把所有 `process_status/publish_status = running` 的 item 重置为 `failed`，并重算 run 状态。OOM/部署重启后不再卡死。

- [x] 执行历史不能滚动：`max-h-full` 在无固定父高度时失效，改为 `maxHeight: 16rem` inline style
- [x] 图片进度提交翻译后仍显示"识别中"：`imagePlanned > 0` 但 `imageDone === 0` 时改为"翻译中，等待结果"
- [x] 批次进度先到100图片进度还在走：`batchPercent` 锁定100%需要 `imagesDone` 也为真（`imageDone >= imagePlanned`），不再仅依赖 `effectivelyDone`
- [x] 妙手接口 504 超时（5 并发）：`request_timeout` 30s 过短，5 件 × 4 次调用 × 1.5s 限流 ≈ 30s 踩线；改为 90s
- [x] 颜色全部无法识别（"网面"/"布面"）：颜色属性值是材质描述而非颜色词时，`clean_color_strict` 全部失败导致整件失败；`normalize_colors` 在所有颜色值都识别不出时回退到原样保留（去空白），不再整件失败

- [ ] 断点续跑：关闭应用后重开，`running` 状态的 item 自动重置为 `queued`（目前需手动重试）
- [ ] 并行数上限提示：超过妙手节流限制（1.5s/账号）时，系统没有提示用户降低并行数
- [ ] 运行超时保护：单个 item 长时间停在 `running` 没有自动超时机制
- [ ] 文字已完成时跳过重处理：重试时若商品已入仓且 draft_verified_revision=revision，跳过文字处理阶段直接进入图片
- [ ] 图片已提交时跳过重提交：重试时若上次图片已提交但未写回，直接拉取结果写回，不重新提交翻译

## 相关 Bug 记录

| ID | 现象 | 原因 | 修复版本 |
|---|---|---|---|
| BUG-001 | 批次进度永远 50% | `imagePlanned=0` → `imagePercent=0` | v0.1.24 |
| BUG-002 | SKU 乱码 | skuMap key 顺序与维度顺序不同 | v0.1.24 |
| BUG-003 | 自动化结果页消失商品 | `revision_guard` 递增 `revision` 但 `draft_verified_revision` 未跟进 | v0.1.24 |
| BUG-004 | 重试报"已开始" | `start_item` 只接受 `queued` | v0.1.24 |
| BUG-005 | 仓库不刷新 | 运行结束时未 invalidate `warehouse.all` | v0.1.24 |
| BUG-006 | 完成后批次进度显示 50% | `effectivelyDone` 时 batchPercent 未锁定为 100%，子进度归零拉低平均 | v0.1.25 |
| BUG-007 | 完成后图片进度归零并显示"无需翻译" | `effectivelyDone` 时 imagePercent 未锁定 100%，状态重置后显示 0% | v0.1.25 |
| BUG-008 | 进度条一次跳 10-20% | rAF 一步跳到目标值；改为 setInterval 1%/50ms 匀速计数 | v0.1.25 |
| BUG-009 | 等待开始时进度条显示 50% | phase=idle 时 imagePercent 触发"无需翻译=100%"分支，(0+100)/2=50 | v0.1.25 |
| BUG-010 | 价格表颜色/尺码列颠倒 | skuMap key 按 ID 升序，dims 数组位置与维度顺序不符；改用 idToDimIndex 映射 | v0.1.25 |
| BUG-012 | 重试时报"正在处理中" | 重启后 `recover_interrupted_runs_on_startup` 重置 items 为 failed 但未清 `automation_images.queued`，`_resume_stuck_image_jobs` 重新拉起图片线程持锁，重试被挡 | v0.1.26 |
| BUG-013 | 重试时报"图片仍在处理" | 进程被杀后 `automation_images.queued=True` 残留，线程已死但 guard 仍触发；获取到锁后直接重置状态而非 busy | v0.1.26 |
| BUG-014 | 颜色属性为材质词（"网面"/"布面"）导致整件失败 | `clean_color_strict` 识别不出任何颜色词时整件抛错；改为回退到原样保留，让后续流程继续 | v0.1.26 |
| BUG-015 | 颜色上限对一半商品无效 | `apply_image_limits` 写死 `attrId == "100000"` 认颜色维度，生产库一半商品该字段是 `None`/空串，颜色截断被静默跳过 | v0.1.28 |
| BUG-016 | 颜色删了但 SKU 全留着（孤儿 SKU） | 用 `attrValueId` 比对 `skuMap` 的 key，但真实 key 是 `;颜色值文本;尺码值文本;`，永远匹配不上 | v0.1.28 |

## 已完成（2026-11-28）

### 全部卡在「识别中…」——两个独立原因叠加

负责人截图：20 件全部「文字与文字 100% 已完成」，但一件都不出现在自动化结果里，全挂在「识别中…」。

- [x] **线程死亡后不清 `running` 标记**：`_pump_stuck_image_jobs()` 用 `automation_images["running"]=True` 表示「已被某线程领走」，防止重复拉起。但 `_run_image_translation()` 有多种退出方式（generation 不匹配直接 return、写回失败、异常），原来一条都不清。漏一条就是永久性的——这件再也不会被续批拉起。实测 15:15 那批 20 件里 19 件卡 queued，其中 3 件 `running=True` 但线程早已退出。修法：`finally` 里清 `running`（**不能先 rollback**——异常分支已 commit 失败状态，rollback 会抹掉，商品变 queued 挂着不动、failed 恒 0）；`_pump_stuck_image_jobs()` 加僵尸自愈，`running=True` 且 `runningAt` 超 8 分钟认定线程已死。修完重启，25 件全部 `done`，queued 归零。
- [x] **`/process` 主动抹掉 `draft_verified_revision`**：原来图片任务入队时写 `row.draft_verified_revision = None`，而 `draft_verified_revision == revision` 是商品出现在自动化结果的唯一条件。于是文字明明保存成功并通过读回核验，商品却因「图片没跑完」从结果页消失。该字段记的是文字/草稿写回核验通过，图片翻译是后面单独一步，不该否定已通过的草稿。改成不清；图片真正跑完时 `_run_image_translation` 会重新 sync。

### 原重上限 1.5 → 2.0

- [x] `workflow.defaults.operator.64` 里压根没有 `weightLimit`，回落到 `WEIGHT_LIMIT_DEFAULT = 1.5`，1.7kg 的厚底老爹鞋被「重量异常：采集原重 1.7 kg 超过设置的原重上限 1.5 kg，已跳过不处理」拦掉。鞋类 1.7-2.0kg 是正常范围。改了三处：`WEIGHT_LIMIT_DEFAULT` 1.5→2.0、前端 `types.ts` 默认值与 `ProcessSettings.tsx` fallback、库里所有 `workflow.defaults*` 补 `weightLimit=2.0`。实测 3562895405 改前 422、改后 200。库里 402 件：399 件 <1.5kg、3 件正好 1.5kg、0 件超 2.0kg，放宽不会放过真正的单位填错（那会是 1700 或 0.001）。

### OCR 内存泄漏（OOM 根因，三次 6.5 GB）

- [x] onnxruntime 推理分配的是**原生内存**（输入张量、中间特征图、线程 arena），Python `gc.collect()` 管不了，进程不退出就不归还。实测：进程内串行 OCR 3 张，RSS 83→366 MB（涨 282 MB 不回落）；子进程 OCR 连跑 3 批，RSS 366→366 MB（涨 0）。改三条：① `_prepare_for_ocr` 长边缩到 1280 再识别（3000×3000 是 27 MB/张，1280 只要 4.9 MB）；② 每张 `del result` + `gc.collect()`，压缩临时图用完即删；③ 新增 `ocr_runner.py` / `ocr_worker.py`，一批图片交给**短命子进程**，跑完退出，原生内存由内核回收。实测 10 件批次 10/10 通过、服务 RSS 503 MB、OOM 0 次。

### 顺带

- [x] `image_service._submit` 的「图片格式须为 PNG、JPEG 或 WebP」加上实际字节头与预览日志——原来只报一句格式错误，查不出手上到底是什么（URL 后缀 .jpg 不代表内容是图，`_fetch_source` 会在多个候选间回退）。

- [x] **`图片翻译失败：图片格式须为 PNG、JPEG 或 WebP`（2026-11-28）**：上游图床把 **GIF 存成 `.jpg` 后缀**。实测两例：`store-b1442e85...jpg` 内容是 43 字节的 `GIF89a` 1×1 占位图；`store-b663a8e4...jpg` 内容是 1.9MB 的 `GIF89a` 真图。翻译接口只收 PNG/JPEG/WebP，GIF 一律拒绝，整件商品的图片任务就失败（3562895506 失败 9 张）。改法：新增 `image_service._gif_to_jpeg()`，取第一帧转 JPEG（动图对商品图无意义），长边超 1200 一并缩；`_image_type` 增加 GIF 识别；`create_jobs` 提交前先转，`_submit` 内部再兜底转一次。实测 1.9MB GIF → 64KB JPEG，透明 GIF 白底合成正常。复跑 3562895506 从「失败 9 张」变成 **24/24 提交、失败 0**；3562895236 从失败 1 张变成 13/13、失败 0；日志格式错误归零。

## 2026-12-01 根治「都处理完成了还报错」链路

负责人：「没有处理完成的为什么会出现在自动化结果这里，而且我看都处理完成了
啊为什么还是报错，能不能从根源解决不要再报错了」。

### 一条导火索引爆一串错

| 环节 | 现象 | 真因 |
|---|---|---|
| OCR 子进程 | `No module named 'services'` 退出码 3 | 脚本方式启动，`sys.path[0]` 是 `services/` |
| 图片翻译 | 单件 21~26 张全翻 | OCR 挂了 → 纯图没被筛掉 |
| process 请求 | `总=359374ms`，其中 311 秒在排队 | `_PROCESS_SLOTS=5`，20 件争 5 名额 |
| 前端 | `请求超时，请稍后重试` | `timeoutMs=300_000` 被排队顶穿 |
| 记录 | `process_status=failed`、`process_result={}` | 超时被当失败写库 |
| 后端 | `images.completed=True, submitted==requested` | 后端其实跑完了 |
| 入库 | 「都还没处理完成」 | `automation_result=False` 被当成未完成 |

### 修法（四层，缺一层就会复发）

1. `services/ocr_worker.py` 自己把 server 根目录补进 `sys.path`
   —— 不依赖调用方配 PYTHONPATH，换 cwd/启动方式都不会退化。
2. `_PROCESS_SLOTS` 5 → 8（OCR 已在子进程，主进程内存与并发无关）。
3. 前端 process 超时 300s → 600s。
4. 超时（TIMEOUT/ABORTED）归为 `needs_review`，不再写 `failed`。

### 入库判定的字段语义冲突

`automation_result` 同时背了两个相反含义：
- True = 待入库的自动化结果
- False = 已入库（不再待入库）

于是「入库成功 → False → 再点入库 → 判未处理完成 → 整批 400」。

修：拆出 `already_in`，单独回报 `alreadyIn`，前端提示「已经在成品仓库里了」。

### 回归测试
- `tests/test_admit_already_in.py`（3 条）
- `tests/test_ocr_worker_syspath.py`（2 条）

## 服务重启误判「全部失败」（2026-12-15，v0.1.108）

### 负责人原话

> 「现在是全部失败，但是自动化结果里面二十个我看都处理好了都入仓库了
> 到底是什么情况」「你不觉得很矛盾吗」

> 「为什么会显示待核对我不是之前就说了只显示失败或者成功吗」

### 现场

账号 12 黄映明 20 件自动化处理（12-15 10:58 起）：

| 数据 | 状态 |
|---|---|
| 界面执行历史 | 20/20 **失败**，「处理过程中断（服务重启）」 |
| 成品仓库 | 20 件全部 `status=ready`、`dvr==rev`、图已翻译 |
| products.automation_result | False（**已入库的正常标记**） |

### 根因（两处叠加）

**① `recover_interrupted_runs_on_startup` 无脑判失败**

服务重启时把所有 `running` 条目一律标 `failed`。但主流程
「保存商品 → 标成功」是两步，重启打断在中间时商品已经完好，
任务记录却停在 running → 全部误判。

12-14 我把「图片未完成」的条目留成 running（防止假成功），
正好撞上 11:09 的部署重启，20 条全被打死。

**② 前端把 `processStatus === "running"` 映射成「待核对」**

`AutomationPage.tsx:603`。20 条 running 显示成 20 个「待核对」徽章，
负责人早就说过「只要成功或失败，不要待核对」。

### 修复

| 位置 | 改动 |
|---|---|
| `recover_interrupted_runs_on_startup` | 先查商品实际状态：`textDone=True` + 草稿核验一致 + `status∈(ready,published)` → **恢复成 succeeded**；真没做完的才标 failed |
| `AutomationPage.tsx` | `running` 映射成 `queued`（处理中），不再是「待核对」 |
| `complete_image_processing` | 捞取范围加 `running`（图片线程跑完后把「等待中」的条目恢复成功） |

### 矛盾的根源（写下来防止再犯）

**`automation_result` 一个字段背了三个含义：**

```
True    ← 自动化处理刚入仓，待负责人确认
False   ← 已加入成品仓库（确认完成）
False   ← 普通手动入仓（从未走自动化）
```

所以「自动化结果里显示失败 + 成品仓库里好好的」可以同时成立：
任务记录被打断 ≠ 商品坏掉。以后判断「这件到底处理完没有」，
**永远以商品本体为准**（status/dvr/rev），任务记录只是台账。

## 刷新页面就杀掉正在处理的商品（2026-12-15，v0.1.110）

负责人：「为什么又失败了能不能行」。

### 现场

```
16:51:40  run arun_3820bce89a3e1f99872f87c7 创建，27 件
16:51:43  5 件 start（并行件数=5）
16:54:29  POST /api/v1/automation-runs/arun_3820.../recover   ← 200 OK
          5 件全部变成 failed「处理过程中断（服务重启或网络断开）」
```

**没有任何服务重启** —— 日志里 16:44:35 起服务一直在跑，那 5 件的上游
请求还在正常返回（`入仓抓到货源` / `类目关键词命中` / `商品图片固化`）。

### 根因

`AutomationPage` 的 useEffect：

```ts
if (saved.status !== "running") { hydrateRun(saved); return; }
// running → 调 recover API
```

只要页面**刷新 / 切页回来 / 重新挂载**，本地 `running` 变 false，
`latestRunQuery` 拿到服务端 `status === "running"` → **调 `/recover`**。

而 `recover()` 无条件把所有 `running` 条目判成 failed：

```python
if row.process_status == "running":
    row.process_status = "failed"
```

**所以刷新一次页面 = 杀掉一批正在处理的商品。**

### 修法

`recover()` 只判死「真的很久没动静」的 running：

```python
stale_before = now_ts() - STALE_RUN_SECONDS     # 10 分钟
if row.process_status == "running" and row.updated_at < stale_before:
    → failed
```

正常一件 3-5 分钟，10 分钟没被 touch 才是真卡住。
`_heal_if_stale` 用的也是这个阈值，保持一致。

### 数据修复

那 27 件（5 件被误杀 + 22 件未开始）已重置成 `queued`，run 状态回到
`queued`，直接重新点开始处理即可。

## 标题仍是中文 + 图片 404（2026-12-15，v0.1.111）

### 一、为什么标题还是中文

商品 1092（detail 3606984775）：16:55 处理完，标题还是中文，`translation.coverage`
里明写着 `complete: false`、`missingFields: ["title", ...]`，但**没有任何地方看它**。

根因（两个）：

1. **`pre_save_issues` 在翻译之前就跑完了**。那时 `coverage` 是空 dict，
   「translation coverage is incomplete」这条校验等于从未执行；翻译之后算出
   的 coverage 没人验收。
2. **`text_done` 标记照写**（16:55:33）。下一次处理（16:57）日志就是
   「文字已处理过，跳过中文清洗与翻译」→ 从此永远跳过翻译，中文标题
   被一路保存进成品仓库。

修法：翻译合并之后立刻校验 —— 标题仍含汉字就 `errors.unprocessable`
（「翻译未生效：标题仍是中文，已停止保存」），这一件记失败、可重试，
绝不静默存成成功。

### 二、图片 404（4 件商品，14 处引用）

全库扫了一遍（749 件未删商品，28017 处图片引用）：

| 商品 | 缺的引用 | 原因 |
|---|---|---|
| 408 / 411 / 415 | `products/xxx.png`（各 1~4 处） | png 转 jpg 后 payload 里仍留着 .png 地址 |
| 1081 | `auto-temp/store-*.jpg`（5 处） | **被别的商品 promote 时删了源文件** |

1081 是根因最值得记的一个：`image_store` 按**内容哈希**存图
（`store-<digest>.jpg`），同一张图在多个商品间共享文件名。promote 把
图从临时区搬进成品区时 `source.unlink()` 删了临时区原件 —— 商品 A
入库删了文件，还在「自动化结果」里的商品 B 仍指着 auto-temp → 404。

修法：
- `image_upload.promote_to_product_zone` **不再删临时区源文件**（`source.unlink()`
  已去掉）。删源文件是纯优化，不能以「让别的商品挂图」为代价；真占空间由
  每日清理按「数据库是否还引用」决定，被引用的自动跳过。
- 4 件商品的 payload + cover/images 列已就地修正（指向实际存在的文件）。

校验：全库 28017 处图片引用，**缺失 0**；仍指临时区的 44 处全部属于
「自动化结果（待入库）」的 1081 一件 —— 未入库本来就在临时区，
入库时才搬，符合设计。已在成品仓库的商品 0 处指向临时区。

### 三、删除成品仓库商品会不会删图

`warehouse_service.delete()` → `_remove_result_files`：只删**本地
`image_results_dir` 里 ImageJob 的结果文件**（翻译产物），并软删除商品。
**不动 `/var/www/tk-product-automation/products/` 里的公开图片**。

所以：删除成品仓库的商品**不会**导致别的商品图片找不到；
代价是成品区文件不会自动回收（磁盘只增不减）。
