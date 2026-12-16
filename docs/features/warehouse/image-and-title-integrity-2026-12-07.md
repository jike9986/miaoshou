# 成品仓图片裂图 + 标题区域风格词残留（2026-12-07）

## 负责人反馈

> 「成品仓库采集到妙手采集箱，为什么里面的图片全部是裂图，这明明就是图片丢失了」
> 「你之前保证说不会丢失为什么又没有了」
> 「为什么还有很多跨境、韩式的词翻译成英语了，为什么自动化处理没有过滤这些词，
> 我想要的是源码处理而不是补丁打补丁」

## 一、图片问题

### 实测证据（不是推测）

nginx 日志里 **98 个不同路径**的图片返回 404，请求方是阿里云 IP
（`8.140.208.186` / `60.205.236.9` / `47.94.122.109`）—— 那是妙手的抓图机：

```
/tk-product-automation/auto-temp/cdd6f0557...png    56 次
/tk-product-automation/auto-temp/738624c504...png   56 次
/tk-product-automation/auto-temp/store-75767c...jpg 34 次
```

**这 98 个文件在 `/var/www/tk-product-automation/products/` 里都存在。**
它们被 `promote_to_product_zone` 入库时优化成 JPEG 搬进了成品区，
源文件被 `source.unlink()` 删掉，**但数据库 payload 里的 URL 没跟着改**。

所以采集箱请求 `auto-temp/xxx` 拿到 404 → 显示裂图。**文件没丢，是地址没换。**

### 根因（为什么 URL 没换）

`promote_payload_images()` 按**字段名白名单**替换地址，只覆盖 5 处：
`imgUrls` / `notes` / `skuPropertyList` / `sizeChart` / `colorMap`。

payload 的结构由妙手决定，随时可能多出第 6 个放图的位置 —— 而
`promote_to_product_zone` 已经把临时区原件删了，**漏一处就是一处永久 404**。

历史上已经踩过两次同类坑：

| 日期 | 漏的字段 | 后果 |
|---|---|---|
| 2026-11-19 | SKU 图（`sku_image_sources` 返回的字典没有 `imgUrl` key） | 95/180 件 SKU 图停在临时区 |
| 2026-12-01 | `colorMap` | 清理删掉 413 张在用图，妙手发布报「获取图片失败」 |
| 2026-12-07 | 98 个引用 | 98 张图 404，采集箱裂图 |

### 源码修复

**双保险，不再依赖字段白名单：**

1. `image_upload.promote_payload_images()` 在按字段替换之后，新增
   **整份 payload 递归字符串替换**（新增函数 `_rewrite_all`）：
   用本次真正发生的「旧地址 → 新地址」映射扫全树。不认字段名，
   任何嵌套结构都覆盖。

2. 新增 `scripts/repair_temp_zone_urls.py`：修存量
   （文件已在成品区、URL 还指临时区的引用）。

3. 新增 `scripts/audit_all_images.py`：只查磁盘的全库审计，
   随时能回答「到底丢没丢」。

### ⚠️ 关键教训：JSON 列不吃原地修改

第一版修复脚本打印「已写库」，重查仍是 5432 处 —— 因为：

```python
value = product.payload      # 同一个 dict 对象
repair_payload(value)        # 原地改里面的字符串
product.payload = value      # 赋值同一个对象 → SQLAlchemy 认为没变
db.commit()                  # 什么都没写
```

**必须 `flag_modified(product, field)`。** 所有改 JSON 列的脚本都要这样。

### 修复结果

| 项目 | 修复前 | 修复后 |
|---|---|---|
| auto-temp 引用（文件在成品区） | 5432 处 | **0** |
| auto-temp 引用（文件仍在临时区） | 15 | 15（全部有效） |
| 当前在用商品图片缺失 | 有 | **0** |
| 抽检 HTTP 200 | — | **10/10** |

**全库 981 件商品、15448 处成品区引用，当前在用商品 `prod_missing = 0`。**

### 剩余已知问题（非当前商品）

280 件**归档**商品（全部是账号 5 罗蔓）有 2890 张图**真的丢失**
（临时区和成品区都没有），需要重新采集。这些是历史数据，
负责人此前确认「只要当前 580 个成品仓库的没问题就可以了」。

## 二、标题区域风格词

### 根因

自动化路径的标题清洗 `transform_service.run_transforms` 只吃**数据库词库**
里 `remove` 动作的词。而「跨境 / 韩式 / 韩版 / ins风 / 法式」这类
**供应链身份与风格模仿词**从来没进过内置种子库 `SEED_WORDS`：

- 原文是中文时没人删；
- 翻译成马来文/英文后（`versi Korea`、`ins style`、`gaya British`）更没人删。

### 为什么手写词表不管用（负责人原话「不要补丁打补丁」）

第一版手写了 `gaya korea` / `gaya jepun`，复检立刻抓到全漏：

```
bergaya Korea / rekaan Korea / Kasual Ins / gaya ins / gaya Perancis
kilang / harga kilang / stok borong / rentas sempadan
```

马来语的「风格」有 `gaya` / `bergaya` / `rekaan` / `versi` / `corak` / `fesyen`
六种写法，地区十几个 —— 手写就是 N×M 张清单，永远补不完。

### 源码修复（生成式，不是穷举）

```python
_REGION_NAMES = ("korea", "jepun", "perancis", "itali", "jerman", ...)
_STYLE_LEADS  = ("gaya", "bergaya", "rekaan", "versi", "corak", "fesyen")
_STYLE_TAILS  = ("style", "version", "design", "fashion", "type")

SEED_WORDS = SEED_WORDS + _style_combinations() + _REGION_NAMES
```

**一次覆盖 6 × 30 组前缀组合 + 30 × 5 组后缀组合 + 裸地区名。**
以后新增地区只改 `_REGION_NAMES`，不用碰清单。`SEED_WORDS` 从 232 → **636**。

同时补上马来文/英文的工厂批发词：`kilang` / `harga kilang` /
`borong` / `stok borong` / `jualan terus` / `rentas sempadan`。

### 配套的清洗质量修复

删词后会留下病句，三处必须一起改：

1. **悬空虚词**：`gaya British yang popular di Instagram,` 删完剩
   `, yang popular di ,` → 反复清理结构助词/介词（最多 4 轮，因为
   `di Jepun dan Korea` 里 `di` 要等 `dan` 删掉后才落单）。
2. **标点前空格**：`kegunaan , kasut` → `kegunaan, kasut`。
3. **顺序**：悬空虚词清理必须在分隔符折叠**之前**，否则折叠跑过了、
   新产生的 `, ,` 没人收。

### 修复结果

| 项目 | 结果 |
|---|---|
| 存量清理 | **144 件**商品标题 |
| 在用商品（695 件）残留扫描 | **0 残留** |

## 三、改动文件

| 文件 | 改动 |
|---|---|
| `server/services/image_upload.py` | 新增 `_rewrite_all()`，`promote_payload_images` 末尾整份 payload 兜底替换 |
| `server/services/word_service.py` | `SEED_WORDS` 新增「跨境/区域风格」整类 + 生成式 `_style_combinations()` + 裸地区名 + 悬空虚词清理 |
| `server/scripts/deploy_server.py` | FILES 补 `services/word_service.py`（清单守卫抓出来的） |
| `server/scripts/repair_temp_zone_urls.py` | 新增：修存量临时区地址（用 `flag_modified`） |
| `server/scripts/promote_remaining_temp_images.py` | 新增：把仍在临时区的成品图真正搬进成品区 |
| `server/scripts/audit_all_images.py` | 新增：全库图片引用审计（只查磁盘） |
| `server/scripts/clean_title_residue.py` | 新增：存量标题区域风格词清理 |
| `server/tests/test_claim_upstream_retry.py` | 认领重试/排队测试（同日） |

## 四、部署清单守卫的价值

`deploy_server.py` 这次拦下了：

```
！FILES 清单遗漏了这些源文件，部署会把旧代码留在服务器上：
    services/word_service.py
```

**词库改了不部署 = 线上还是旧词表**，表现就是「本地改了没用」。
这正是负责人反复抱怨的「补丁打补丁」的一种：改了代码但没上到服务器。
