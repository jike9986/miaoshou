# 项目规范

> 本文是强制约束，不可因"方便"而绕过。每次修改代码前先读相关章节。

---

## 0. 文档及时更新（最高优先级）

**用户说的所有有用信息，当次对话里就要写进文档。不只是"规范"——任何业务背景、偏好、限制、临时决定、发现的问题都算。对话结束前检查一遍有没有漏。**

| 用户说的内容 | 更新目标文档 |
|---|---|
| 新 bug / 已修复问题 | `docs/features/{功能}/tasks.md` |
| 新业务规则/约束/偏好 | `docs/project/rules.md` + `docs/features/{功能}/spec.md` |
| 需求变更 / 新验收标准 | `docs/features/{功能}/requirements.md` |
| 部署/环境信息 | `CLAUDE.md` 和/或 `DEPLOY.md` |
| 技术方案变更 | `docs/features/{功能}/spec.md` |
| 临时决定/背景说明/特殊情况 | `docs/features/{功能}/spec.md` 或 `docs/project/rules.md` |

不更新 = 下次对话丢失 = 等于白说。

---

## 1. 版本管理

### 版本号格式
`0.MINOR.PATCH` — 修 bug 加 PATCH，新功能加 MINOR，不用 MAJOR。

### 五处必须同步
```
package.json                     "version": "0.1.xx"
web/package.json                 "version": "0.1.xx"
app/package.json                 "version": "0.1.xx"
server/core/constants.py         return "0.1.xx"（实际读根 package.json，此为兜底）
installer/setup.iss              #define MyAppVersion "0.1.xx"
```

> 第 5 处是 2026-11-18 补的：`installer/setup.iss` 的 `MyAppVersion` 决定安装包文件名和
> 控制面板里显示的版本，漏改它 `scripts/build.ps1` 第一步就 throw。`server/core/constants.py`
> 的 `APP_VERSION = _package_version()` 优先读仓库根 `package.json`，只有打包后读不到才用字面量。

验证命令（一条命令查全部五处，不一致直接非零退出）：
```bash
python -X utf8 scripts/check_version.py      # exit 0 = 五处一致
```
```bash
grep '"version"' package.json web/package.json app/package.json
grep 'return "0\.' server/core/constants.py
grep 'MyAppVersion' installer/setup.iss
```

### 打包事实（勿把正常行为当 bug）
- 正式客户端 **只连远程** `https://aohuang888.com/miaoshou-platform`（`app/src/main.ts` 的 `REMOTE_API_BASE`），`app.isPackaged` 时 `useRemoteServer()` 恒为 true。
- `app/electron-builder.yml` 的 `extraResources` 只有 `../web/dist → web`，**不分发本地后端**。`release/win-unpacked/resources/` 下没有 `server/` 是设计如此，`scripts/verify-desktop-package.mjs` 也是反向断言。
- 本地后端只在 dev 或 `AOHUANG_LOCAL_BACKEND=1` 时启动。
- 只替换 `release/win-unpacked/resources/web/` 等于「换了前端」，不是完成打包。`app.asar` 版本会停在旧值，`node scripts/verify-desktop-package.mjs` 会报 `Packaged app version is stale`。完整打包走 `scripts/build.ps1` 或 `cd app && pnpm exec electron-builder --win --dir`。

---

## 2. 代码规范

### Python（server/）
- 所有时间戳用 `now_ts()`（Unix 秒，`REAL`），不用 `datetime`
- 并发写商品必须调 `revision_guard(db, product, client_revision)`
- 编辑商品任意字段后，若 `product.automation_result` 存在且 `draft_verified_revision is not None`，立即同步：
  ```python
  product.draft_verified_revision = int(product.revision or 0)
  ```
- 错误用 `raise errors.AppError("CODE", "中文说明", status=4xx)`，不要裸 `raise HTTPException`
- 新增 API 路由必须在 `docs/project/api-changelog.md` 记录

### TypeScript（web/）
- 服务端状态全用 TanStack Query，不用 `useState` 存服务器数据
- 修改后调 `queryClient.invalidateQueries({ queryKey: queryKeys.xxx.all })`，不要手动刷页面
- 组件只用 Tailwind 类名，不写 inline style
- 新查询键在 `src/api/queryKeys.ts` 统一注册

### 禁止事项
- 不往代码里硬编码密钥、密码、API key
- 不直接 `git reset --hard` 或 `rm -rf`（除非用户明确要求）
- 不在 Electron 渲染进程里直连数据库
- 不绕过 `revision_guard` 修改 `product.revision`

---

## 3. 分支与提交

- 主分支：`main`
- 修 bug：`fix/简短描述`
- 新功能：`feat/简短描述`
- 提交消息末尾加：`Co-Authored-By: Claude Fable 5 <noreply@anthropic.com>`

---

## 4. 构建与部署

### 前端构建
```bash
# 必须在 bash（不是 PowerShell）
cd /d/缓存文件夹/codex工作台/p006/miaoshou
pnpm build
```

产物在 `release/win-unpacked/`。

### 桌面端部署（本地）
```bash
cmd /c scripts\\do_deploy.bat
```

脚本会：停止旧进程 → 覆盖 exe + app.asar + resources/web → 完成。用户手动重启应用。

### 后端部署（服务器）
```bash
python scripts/deploy_server.py
```

脚本会：SSH 上传 4 个 Python 文件 → `systemctl restart aohuang-listing-v2` → 验证 `active`。

SSH 凭据：`C:\Users\Administrator\Desktop\雨云.txt`（最后一行是密码）。

### 完整发版顺序
1. 四处同步版本号
2. `pnpm build`（构建前端+Electron）
3. `python scripts/deploy_server.py`（部署后端）
4. `cmd /c scripts\\do_deploy.bat`（部署桌面端）

---

## 5. 数据库

- 生产：PostgreSQL 14，`127.0.0.1:5432/miaoshou_listing_v2`（服务器本地）
- 开发：SQLite WAL，`%LOCALAPPDATA%\aohuang-desktop\app.db`
- 迁移用 Alembic，见 `docs/migrations.md`
- 不要在迁移脚本里写业务逻辑

---

## 6. 外部依赖

| 服务 | 用途 | 限制 |
|---|---|---|
| 妙手开放平台 | 商品读写、发布 | 账号级 1.5s 节流，HMAC-SHA256 签名 |
| 图片翻译 API | 图片文字翻译 | 费用上限 10 元/批次，异步任务 |
| DeepSeek API | 颜色规范化翻译 | key 在服务器环境变量 |
| aohuang888.com | 更新包分发 | nginx 反代，Let's Encrypt 证书 |

---

## 服务器选型：瓶颈在线路，不在 CPU / 内存（2026-11-20 实测）

负责人反馈「别人下载更新软件很慢」。实测结论：**跟 CPU、内存、磁盘全都无关，
是出口线路质量差**。

### 实测数据（生产 38.95.75.47 / 香港 AS979 NetLab Global）

| 指标 | 数值 | 判定 |
|---|---|---|
| CPU 负载 | load 0.12 / 4 核（AMD EPYC 7A23） | 空闲 |
| **3 并发下载时 CPU** | **98% idle，0% steal** | **完全不是瓶颈** |
| 内存 | 8 GB 用 1.07 GB，6.1 GB 是 buff/cache | 富余 |
| 磁盘 | 97 GB 用 41 GB（43%） | 富余 |
| IO pressure | avg10=3.5% | 空闲 |
| TCP 拥塞控制 | BBR + fq（已开） | 已调优 |
| nginx 静态下载限速 | 无（limit_req 只用在 aohuang-ai 的登录/注册） | 无限制 |

**关键指标：TCP 重传率 14.9%**

```
TcpOutSegs          32,440,467
TcpRetransSegs       4,835,126   → 14.9%
TcpExtTCPLostRetransmit 731,525
```

正常链路 < 1%，跨境优质线路 1–3%，**14.9% 属于线路质量不合格**。

### 同机同时段对照（排除用户端带宽问题）

| 目标 | 速度 |
|---|---|
| 自家服务器 38.95.75.47 | 200 KB/s ~ 1.4 MB/s（波动剧烈） |
| Cloudflare 香港节点 | **3 ~ 9 MB/s（稳定）** |
| 阿里云国内镜像 | 3 KB/s（跨境回程几乎不通） |
| 服务器本机回环 | 13 MB/s（证明服务器出口网卡没问题） |

同一台客户端、同一时段，**Cloudflare 快 5–10 倍** → 带宽和客户端都没问题，
是这台服务器的跨境出口线路差。

### 单连接 vs 多连接

```
单连接下载 74 MB 安装包：205 秒，363 KB/s
4 连接并发合计：        1.7 MB/s
```

单连接被限死，多连接才跑得起来 —— 说明瓶颈在**单条 TCP 流的传输效率**
（高 RTT × 高重传 = BBR 也救不回来），不是总带宽不够。

Electron 自动更新是**单连接下载**，所以用户感觉特别慢。

### 换服务器该看什么

**不看 CPU 核数，不看内存大小，看这三样：**

1. **回程线路**：必须是 CN2 GIA / 三网优化（联通 9929 / 移动 CMI）。
   「香港」「BGP」这种泛称不够 —— AS979 就是普通国际线路，
   去程可以但回程差。
2. **重传率**：上机第一件事跑 `nstat -az | grep TcpRetransSegs`，
   超过 3% 就退。这个数比任何测速脚本都准。
3. **带宽是否独享**：共享 100Mbps 在高峰期会烂到没法用。

**CPU / 内存按现有用量给够了**：4 核 8 GB 现在用不到 15%，
同规格就够，加钱堆配置不会有任何改善。

### 另一条更省的路：安装包走 CDN

安装包是**纯静态文件**，跟业务逻辑无关。Cloudflare 免费版就能缓存，
实测 3–9 MB/s。**不需要换服务器**，把 `miaoshou-downloads/` 挂到
Cloudflare 后面即可 —— 这是成本最低、见效最快的一步。

> 注意：图片站（`/tk-product-automation/`）不能挂 CDN，
> 因为翻译和采集侧在大陆，走 CDN 反而更慢。详见
> `docs/features/warehouse/image-zone-promotion-2026-11-19.md`。

---

## 清理 Inno 注册表前必须保留 InstallLocation（2026-11-20 事故）

「应用和功能」里出现两套「奥皇上品」时，清理残留项的**前提是先确认不会破坏
`UsePreviousAppDir` 的判断依据**。

`installer/setup.iss` 用 `UsePreviousAppDir=yes` 决定升级时装回哪个目录，
它读的就是 `HKCU\...\Uninstall\{8F3A2C41-7B5E-4D9A-9C1F-2E6B8D4A7F30}_is1`
里的 `InstallLocation`。

**我把它整个删掉后，下一次安装会装到默认的
`%LOCALAPPDATA%\Programs\奥皇上品`，而旧目录 `D:\软件\奥皇上品` 还在 ——
变成两份，且桌面快捷方式指向新目录，用户以为「旧版没清掉」。**

正确做法：

```powershell
# 1. 先看 InstallLocation 实际值
Get-ItemProperty "HKCU:\...\Uninstall\{8F3A2C41-...}_is1" | Select InstallLocation

# 2. 如果该键是「已失效的旧版本」（卸载器文件不存在），删掉它
#    然后**立刻用真实安装目录重建**，而不是留空
New-Item -Path $key -Force
New-ItemProperty $key -Name InstallLocation -Value "D:\软件\奥皇上品\"
New-ItemProperty $key -Name DisplayVersion  -Value "<当前版本>"
New-ItemProperty $key -Name UninstallString -Value '"D:\软件\奥皇上品\unins000.exe"'
```

判断依据：`UninstallString` 里那个卸载器文件是否存在。
存在 = 这套是真的，不要删；不存在 = 空壳，可以删，但删完要重建
`InstallLocation`，否则下次安装会换目录。

---

## deploy_server.py 的文件清单不含 carrier_service（2026-11-20 实测）

改完 `server/services/carrier_service.py` 跑 `python scripts/deploy_server.py`，
脚本会打 `Done.` 和 `Service status: active`，**但那个文件没被上传**。

发现方式：改完架构后跑端到端测试，`source_override` 事件只触发 1 次（应 3 次），
且事件里带 `index=None` —— 那是旧代码才有的字段。查证：

```
远端 source_override 出现次数: 1     ← 旧代码
远端 round_targets 次数: 7           ← 手动上传后的新代码特征
```

**所以：改 `carrier_service.py` 后，必须单独比对 sha256 确认真的上去了。**

```python
import hashlib, sys; sys.path.insert(0,'.')
import _dsh_remote as R
R.put(r"D:\...\miaoshou\server\services\carrier_service.py",
      "/opt/miaoshou-listing-v2/server/services/carrier_service.py")
local = hashlib.sha256(open("miaoshou/server/services/carrier_service.py","rb").read()).hexdigest()
c,o,_ = R.run("sha256sum /opt/miaoshou-listing-v2/server/services/carrier_service.py", 60)
print("一致:", local == o.split()[0].strip())
```

> 这条不能靠「脚本打 Done 了就算上了」判断。部署脚本该修 —— 它的
> `FILES` 清单需要把 `services/*.py` 全量纳入，而不是只列一部分。

---

## 涉及「批量 × 逐件」的逻辑必须先写「每件不同」的测试（2026-11-20 教训）

上一版「载体货源链接覆盖」基于「复制会继承当前链接」的假设就写了代码，
没有验证「一批 N 件共用一个 `common_id`」这个场景。结果是：

- 循环外改一次链接 → 这一批 N 件**全部指向同一条链接**
- 负责人的原问题（一批 50 个不同商品，采购分不清哪件对哪条）**一点没解决**
- 而且更难发现：新入仓商品确实有了链接，只是全批共用一条

正确做法：写一个假 client，它每次复制都**记下当时的链接快照**，
然后断言「N 件副本的链接各不相同」。见
`tests/test_carrier_source_per_item.py::test_every_copy_gets_its_own_link`。

这类 bug 只有这种测试能抓出来 —— 单件测试全部会过。

---

## Pacer 常量改了必须同步改 MIN（2026-11-20 修过的真 bug）

`services/miaoshou.py` 的 `Pacer.reward()` 逻辑是：

```python
if self._ok_streak >= 50 and self.interval > UPSTREAM_PACE_MIN_SECONDS:
    self.interval = max(UPSTREAM_PACE_MIN_SECONDS, self.interval - 0.05)
```

原配置 `UPSTREAM_PACE_MIN_SECONDS = 0.90` 与 `UPSTREAM_PACE_SECONDS = 0.90`
**相等**，于是 `interval > MIN` 永远为假 —— **自适应降速从未生效过**。

后果：一旦 `penalize()` 因为偶发限流把间隔抬到 1.5s，就要连续成功
50 次 × 每次降 0.05s = **1000 次请求**才能爬回 0.90 —— 实际等于永久变慢。

**规则：MIN 必须严格小于默认值，否则 reward 形同虚设。**
现在 `MIN = 0.55`，且 `tests/test_pacer_and_rate_limit.py` 里
`test_min_is_lower_than_default` + `test_reward_can_actually_lower_interval`
会盯住这条。

---

## 妙手限流的真实文案是「请求太频繁」（2026-11-20 压测抓到）

`_is_rate_limit` 原来的关键词表是：

```python
"ratelimit" / "rate_limit" / "qps" / "频率" / "限流" / "too many"
```

但妙手实际返回的是：

```
妙手接口失败 [fail]：请求太频繁，请稍后重试
```

「频」和「繁」一个都不在关键词表里 —— 于是**限流被当成业务错误**：
不退避、不抬 Pacer 间隔，重试也不会好。

已补：`太频繁` / `过于频繁` / `frequent` / `throttl` / `rate limit`（空格变体）。

同时确认不能误判：`下游服务响应超时`、`下游服务繁忙`、`商品不存在`、
`stock 不能大于99999` 都不能被判成限流（会让退避策略走错分支）。
测试见 `test_does_not_misclassify_gateway_errors_as_rate_limit`。

---

## 关于「节流是不是白等」的实测结论（2026-11-20）

负责人问「故意等的 0.9 秒真的需要这么久吗」。实测三组（同载体、同 6 条链接）：

```
interval=0.90  总 6.16s   客户端睡 4.16s   上游 2.00s   6/6 成功
interval=0.00  总 5.46s   客户端睡 0.00s   上游 5.46s   6/6 成功
interval=0.35  总 6.07s   客户端睡 0.58s   上游 5.49s   6/6 成功
```

**关掉节流只快 12%，因为上游自己慢了 2.7 倍** —— 妙手在服务端排队。
客户端不睡就得在等响应时睡，所以「故意白等」不成立。

**结论：不要为了提速去动 `UPSTREAM_PACE_SECONDS`。** 真要提速，改变的是
「减少上游请求次数」（例如这次加的链式复用 ossMd5，一批 50 件少读 49 次详情），
而不是缩短间隔。

另外单独测过纯 edit 路径：0.20 也能 6/6 成功且略快，但那是单一接口场景；
混合请求（列表+详情+edit+复制）没有验证过，不动主常量。

---

## 更新下载：分段并发是「CDN 之前」就能拿到的收益（2026-11-20）

负责人反复反馈「下载更新很慢」。实测本机到香港服务器（12MB 样本）：

```
单连接   65.4s   188 KB/s
 4 并发   21.1s   582 KB/s
 6 并发   17.9s   685 KB/s   ← 取这个
 8 并发   18.8s   653 KB/s   ← 已到平台期
12 并发   14.1s   869 KB/s
```

瓶颈是**单条 TCP 连接在 14.9% 重传链路上的拥塞窗口**，不是服务器带宽。
所以「多开几条连接」比「加带宽/加 CPU」有效得多，而且零成本。

实现：`app/src/updateDownload.ts`（纯逻辑，可单测）+
`app/src/updateInstaller.ts`（Electron 网络层）。

**三条不能放松的**：

1. 分段失败必须退回单连接（服务端不支持 Range 返回 200 时要能降级）
2. 每片收满字节数要核对 —— 文件预先 truncate 到总长，少收几个字节会留下
   **零字节空洞**，sha256 不符但报错会指向「校验失败」，误导排查方向
3. 白名单必须**精确匹配**。用 `endsWith` / `includes` 会让
   `aohuang888.xyz.evil.com` 通过，等于白名单形同虚设。
   测试 `updateDownload.test.mjs` 里专门钉了 5 个仿冒域名。

`app/package.json` 的 `check` 已包含 `pnpm test`，跑 `pnpm check` 会一起验。

---

## aohuang888.xyz 是下载专用域名，不要动主域 NS（2026-11-20）

主域 `aohuang888.com` 同一台 nginx 上跑着：

```
:3000  newapi.aohuang888.com
:3106  aohuang-ai（负责人另一个产品）
:8790  我们自己的服务之一
:8812  我们自己的服务之一
:8813  aohuang-listing-v2（本项目）
       aohuang888.cn / www.aohuang888.cn / paytest.aohuang888.com
```

**全是负责人在做别的东西，改主域 NS 会同时影响这 5 个业务。**
所以下载 CDN 用新买的 `aohuang888.xyz`，NS 单独托到 Cloudflare。

**切换顺序不能乱**：

1. 先让 `https://aohuang888.xyz` 能正常下载
2. 发新版本（客户端白名单才认识 .xyz）
3. 用户升级后，才能把 `version.json` 的 url 改成 .xyz

**更平滑的做法**：`version.json` 继续用主域，主域 nginx 对下载路径做
`return 302 https://aohuang888.xyz$request_uri` —— 老客户端不用升级也能
吃到 CDN 速度，不需要等所有人升级。

---

## Cloudflare 接入后的三条硬规则（2026-11-20 实测）

### 1. 443 必须有 acme 验证路径

nginx 的 443 server 块里必须显式写：

```nginx
location /.well-known/acme-challenge/ {
    root /var/www/letsencrypt;
    default_type text/plain;
    try_files $uri =404;
}
```

原来只有 80 端口有，443 没有 —— 于是 `https://域名/.well-known/...`
落到 `location /` 反代到后端 → 404。以前没暴露是因为续期走 HTTP，
但切 Cloudflare 后 CF 默认回源 443，验证请求就走 HTTPS 了。

**不修的后果：60 天后证书续期失败，HTTPS 打不开，全部客户端失联。**

### 2. Cloudflare 的 Browser Integrity Check 会拦脚本类 UA

实测：

```
Python-urllib/3.13   → 403  error code: 1010
Electron/31.7.7      → 206
curl/8.x             → 206
浏览器 UA / 空 UA     → 206
```

所以**下载请求必须显式声明浏览器形态 UA**，不能依赖 Electron 默认值。
默认值现在能过是运气 —— Cloudflare 的托管规则会变，哪天把 `Electron/`
加进去，全量用户自动更新集体失效，而症状只是「下载失败」。

见 `app/src/updateDownload.ts` 的 `DOWNLOAD_USER_AGENT`。

### 3. `version.json` 靠源站 `no-store` 就够，不需要建 Cache Rule

实测接入 CF 后：

```
安装包       cf-cache-status: HIT        （源站给了 immutable，CF 自动缓存）
version.json cf-cache-status: DYNAMIC    （源站给了 no-store，CF 自动不缓存）
```

**Cloudflare 默认遵循源站 `Cache-Control`。** 文档里写的那些 Cache Rule
是保险，实测发现**一条都不需要建**。

包括我一开始以为「必须建」的 acme-challenge 规则 —— 也是错的：

```
连续 3 次请求 /.well-known/acme-challenge/probe  →  全是 DYNAMIC（不缓存）
certbot renew --dry-run  →  6 个域名全部 success
```

nginx 对这个 location 没设 `Cache-Control`，CF 默认就不缓存它。
`--dry-run` 走真实 HTTP-01 验证，通过即证明 60 天后的自动续期没问题。

**教训：不要在没实测前就把「必须建 XX 规则」写进文档。**
这一条我写错了，如果照做只是多建一条无害但无用的规则；
但错误建议会让人以为「不做就会坏」，凭空制造焦虑和排查成本。

### 验证「用户能不能收到更新」的方法

不是看配置，是实测：

```bash
# 1. 改 /var/www/miaoshou-downloads/version.json 的任意字段
# 2. 等 3 秒
# 3. curl https://<CDN域名>/miaoshou-downloads/version.json
# 4. 必须立刻看到新内容
```

2026-11-20 实测通过（改 notes → 3 秒后 CDN 立刻返回新值）。

---

## 发布安装包到 CDN：文件名必须带内容 hash（2026-11-20 血泪）

**这是会让所有用户下载失败的那种坑，必须记住。**

nginx 给安装包设了 `Cache-Control: public, max-age=31536000, immutable`，
Cloudflare 会缓存一年。**同名文件覆盖后 CDN 不知道内容变了。**

实测事故：改完代码重新打包，同名覆盖上传
`AohuangShangpin-0.1.31-Setup.exe`，然后：

```
清单声明:  size 74831449, sha256 e99209b6...
CDN 返回:  size 74832728, sha256 b505e072...   ← 旧文件
```

用户会下载到旧文件 → sha256 校验失败 → 更新失败，而且报错是
「安装包校验失败」，看不出是 CDN 缓存问题。

### 正确做法

文件名带内容 hash，新版就是新 URL，CDN 必然重新取：

```
AohuangShangpin-0.1.31-e99209b6-Setup.exe
                    ^^^^^^^^ sha256 前 8 位
```

### 发布后必须做的验证（不能只看 Content-Length）

```python
import hashlib, urllib.request
url = manifest["url"]
h = hashlib.sha256()
with urllib.request.urlopen(url) as r:
    while chunk := r.read(262144):
        h.update(chunk)
assert h.hexdigest() == manifest["sha256"], "CDN 上的文件和清单不一致"
```

**下载实际字节算 hash 才算验证过。** 我这次就是靠这步发现不一致的。

---

## ★ 固定下载链接不能是软链接（2026-11-26 事故，瞒了 6 个版本）

**这是比上一条更狠的同类坑：清单全绿，用户装的是旧包。**

### 现场

```
version.json           →  AohuangShangpin-0.1.54-daa2c7bf-Setup.exe  ✅ 71459602 / daa2c7bf
.com/latest-Setup.exe  →  71460377 / f5295be4…   ❌ 这是 0.1.44
.xyz/latest-Setup.exe  →  71460377 / f5295be4…   ❌ 同上，cf-cache-status: HIT, Age: 235408
服务器上的软链接        →  指向 0.1.54-daa2c7bf（源站是对的！）
```

也就是说：**源站早就指对了，CDN 一直在发 0.1.44**。差 6 个版本，用户点「下载安装包」
拿到的还是旧的。

### 根因

`latest-Setup.exe` 是个**可变**软链接，却落在目录级长缓存里：

```nginx
location ^~ /miaoshou-downloads/ {
    add_header Cache-Control "public, max-age=31536000, immutable" always;
}
```

`immutable` 等于「内容永不改变，一年内别再来问我」。对带哈希的文件名这是
正确答案，对**可变的软链接**是灾难 —— Cloudflare 忠实地把 0.1.44 缓存了一年。

`docs/project/cloudflare-cdn-downloads-2026-11-20.md:85` 早就写过这个隐患
「要么删掉它，要么单独给它 `no-cache`」，一直没落地。

### 为什么六个版本都没被发现

`verify_release.py` 只校验 `version.json` 里那个**带哈希**的地址。那条链路
从来没坏过，所以每次发布校验都是满绿。固定链接不在校验范围里 ——
**校验没覆盖到的入口，等于没校验。**

### 现在的规则

1. 固定链接由 **nginx 精确匹配 location** 处理，不进目录级长缓存：
   ```nginx
   location = /miaoshou-downloads/latest-Setup.exe {
       add_header Cache-Control "no-store, no-cache, must-revalidate, max-age=0" always;
       include /etc/nginx/snippets/miaoshou-latest-redirect.conf;
   }
   ```
2. 它 **302 到带内容哈希的文件名**。URL 每次发版都变 → 缓存天然失效。
3. 跳转目标写在 `/etc/nginx/snippets/miaoshou-latest-redirect.conf`，
   由 `scripts/publish_release.py` 每次发版覆写。**发版时必须跑完这个脚本**，
   只上传文件不算发完。
4. `verify_release.py` 第 4 步专门校验「固定链接最终落地的字节」，
   两个域名都查。
5. 主域 `.com`/`.cn`/`www` **直连源站（不经 CF）**，所以源站一改它们立刻正确；
   `.xyz` 走 Cloudflare，若仍返回旧字节需要清缓存：
   ```bash
   python -X utf8 scripts/purge_cdn.py                 # 需要 CF_API_TOKEN
   ```
   没有 token 时去 Dashboard → Caching → Purge Cache 按 URL 清。

### 一句话记住

> 带哈希的文件名可以 `immutable` 缓存一年；
> 任何**内容会变**的入口（软链接、固定链接、汇总页）必须 `no-store`。

---

## Cloudflare 上分段下载是负优化（2026-11-20 实测）

同一份 74MB 安装包，两条路径的最优策略**完全相反**：

```
直连源站 aohuang888.com
  单连接 188 KB/s → 6 并发 685 KB/s    分段值得（3.6x）
  瓶颈是单条 TCP 在 14.9% 重传链路上的拥塞窗口

经 Cloudflare aohuang888.xyz
  单连接 470 KB/s → 6 并发  73 KB/s    分段让用户慢 6 倍
  CDN 对单 IP 并发连接排队/限速
```

所以 `app/src/updateDownload.ts` 的 `isCdnHeaders()` 决定用哪种：
看到 `server: cloudflare` / `cf-ray` / `cf-cache-status` / `via: cloudfront`
等任何 CDN 迹象 → 单连接；否则 → 6 路并发。

### 为什么用响应头判断而不是测速

测速在这条链路上**完全不可靠**。固定 8MB 总下载量反复测：

```
1 并发   1513 /  265 KB/s
4 并发    424 /  368 KB/s
6 并发   1808 / 2144 KB/s
8 并发   1882 / 1884 KB/s
```

同一并发数两次能差 5 倍。基于计时的判断是赌运气，赌错代价是
「所有用户慢 6 倍」。响应头是确定性信号。

### 顺带发现的真实 bug

第一版 `isCdnHeaders` 只按小写键取值：

```typescript
const header = (n) => String(headers[n] ?? "").toLowerCase();
```

测试传 `{ Server: "cloudflare" }` 就取不到 → CDN 被判成直连 →
所有用户走 6 并发 → 慢 6 倍。已做显式大小写归一，并钉了回归测试。

---

## 清单里的 url 必须用主域，否则老用户收不到更新（2026-11-20）

已部署的 0.1.30 客户端里，域名白名单**只有** `aohuang888.com`：

```
asar 里出现的域名: ['aohuang888.com']
.xyz 是否出现: False
```

`downloadInstaller` 第一步就是 `validateUpdateUrl`，不在白名单直接返回
「更新地址不合法」。所以清单给 `.xyz` 会让**所有老用户收不到更新**。

正确做法：清单给主域，主域 nginx 302 到 CDN。

```json
"url": "https://aohuang888.com/miaoshou-downloads/AohuangShangpin-0.1.31-e99209b6-Setup.exe"
```

**演进**：等绝大多数用户升到 0.1.31（认识 .xyz）后，再改成直连 .xyz，
省掉 302 那一跳。判断依据看发布后一段时间的版本分布，不要凭感觉。

---

## 采集箱：`total` 与 `listing_rows` 的过滤必须对齐（2026-11-21）

`collect_box_service._scan_upstream` 里：

```python
total = raw_count if count_all else matched
```

`raw_count` 是**上游原始行数**，而 `matched` 来自 `listing_rows()` 过滤后的行。
`listing_rows()` 会做三重过滤（`editModel` / `shopList` / int 转换）。

**只要两边口径不一致，就会出现「采集箱 / N」但列表空白** ——
负责人 2026-11-21 遇到的正是这个：账号 8 有 49 条 site 模式商品，
全被 `listing_rows` 丢弃，但 total 仍是 49。

改 `listing_rows` 的过滤条件时，必须同时检查 `total` 的算法，
或者至少在页面上加「显示 X / 共 Y」让错位可见。

### site 模式是什么

妙手采集箱两种 `editModel`：

```
shop  = 已分配到店铺的草稿箱，有 collectBoxDetailShopList
site  = 只采集到采集箱、还没分配店铺，shopId 是 None
```

**site 模式数据是完整的**（标题/图/价格/库存/ID 全有），只是缺店铺归属。
所以`listing_rows` 必须返回它：

```python
key    = f"{detailId}:site:{site}"     # 不能用 product_key，会和 shop 冲突
shopId = ""                            # 空串，不是 None（下游有 str() 用法）
shopName = f"未分配店铺（{site}）"      # 明确告诉用户为什么发布不了
```

行里的 `site` 常是 `None`，要按 `site` → `siteCode` → `platform` 兜底。

### site 模式不能直接发布

`site_detail(detailId, site)` 是它的详情接口（对应 `shop_detail`）。
实测账号 8：

```
site=MY / PH          OK
site=SG / TH / ID / VN  「当前站点没有绑定的店」
site=TIKTOK             「站点【TIKTOK】不支持」
claimToShopIds          空
```

`claimToShopIds` 空 = 没有可认领的店铺 = **必须用户去妙手界面手动分配**。
软件不能自动分配（没得可分配，而且「发到哪个店」是业务决定）。

回归测试：`server/tests/test_collect_box_site_mode.py`（18 条）。

## 定时任务的学员认领：自动认领（2026-11-23 负责人确认）

学员（`ROLE_MEMBER`）在「新建定时任务」弹窗里点名勾选的成品商品，创任务时
**由后端自动补认领记录**，不再要求他先去成品仓库手动认领。

为什么必须这样：

- 弹窗的商品选择器（`ProductPickerDialog`）有 `全部 / 已认领 / 未认领` 三档，
  「未认领」的商品本来就能勾。
- 但 `schedule_service.pick_products` 的学员分支只认已成在的 `ProductClaim`，
  于是「勾了 → 点创建 → 部分所选商品不可用于该账号发布」。
- 生产库实测：全部学员的认领数是 0，等于**所有学员都建不出定时任务**。

实现要点（`schedule_service._auto_claim_for_member`）：

- 只补「还能认领」的：`automation_result IS FALSE`（已入仓）且 `status != 'archived'`。
  自动化结果不能认领，`warehouse_service.claim_product` 同样拒绝。
- 已存在的认领记录直接跳过，**不把 `released` 改回 `claimed`**
  —— 学员可能主动释放过，不能因为排任务又悄悄改回去。
- `auto_claim=True` 只在 `create()` 里传；运行期（`_run`）保持默认 False，
  免得跑任务时顺手把商品占住。

回归测试：`server/tests/test_shared_account_task_isolation.py`
的 `test_member_schedule_creation_auto_claims_selected_products` 与
`test_member_schedule_creation_still_rejects_unclaimable_products`。

## 原重上限（2026-11-28 定）

默认 **2.0 kg**（原 1.5 kg）。鞋类 1.7-2.0kg 是正常范围，1.5 会把厚底老爹鞋、
马丁靴这类正常货拦下来报「重量异常：采集原重 1.7 kg 超过设置的原重上限 1.5 kg」。
真正要防的是「单位填错」（克当千克，出现 1700 或 0.001），2.0 的界限对它仍然有效。

三处必须同步改，否则会漂：
- `warehouse_service.WEIGHT_LIMIT_DEFAULT`
- `web/src/features/automation/types.ts` 的 `weightLimitKg` 默认值
- `web/src/features/automation/ProcessSettings.tsx` 的 `value ?? 2.0` fallback

另外 `workflow.defaults.operator.{id}` 里如果没写 `weightLimit`，就会回落到默认值——
新用户/新账号上线前要检查该项是否存在。

## 图片任务 `running` 标记（2026-11-28 定）

`automation_images["running"]=True` 表示「这件商品已被某个图片线程领走」，
`_pump_stuck_image_jobs()` 靠它防止重复拉起。

**每一条退出路径都必须清掉它**，包括 generation 不匹配的静默 return。
漏一条的后果是永久性的：这件商品再也不会被续批拉起，界面永远停在「识别中…」。
清理放在 `finally` 里，且**不能先 `db.rollback()`**——异常分支已经 commit 了
失败状态，rollback 会把它抹掉，商品变成 queued 挂着不动、failed 恒为 0。

`_pump_stuck_image_jobs()` 有兜底：`running=True` 且 `runningAt` 超过 8 分钟
认定线程已死，清掉标记让它能被重新拉起。

## `draft_verified_revision` 与图片任务的关系（2026-11-28 定）

`draft_verified_revision` 记的是**文字/草稿写回核验通过**，不是「图片也跑完了」。

商品进图片任务队列时**不要**把它清成 None：图片翻译是后面单独一步，
跑没跑完不该否定已经通过的草稿。清了会让文字已完成的商品从自动化结果页消失，
界面看起来像整批失败。图片真正跑完时 `_run_image_translation` 会重新 sync。

## GIF 图片必须转 JPEG（2026-11-28 定）

上游图床把 GIF 存成 `.jpg` 后缀——**URL 后缀不代表内容格式**，一律按魔数判。
翻译接口只收 PNG/JPEG/WebP，GIF 会被拒绝导致整件商品的图片任务失败。

`image_service._gif_to_jpeg()` 在提交前统一处理：取第一帧（动图对商品图无意义）、
长边超 1200 缩到 1200、合成白底（透明层转黑是常见事故）。
`_image_type()` 认识 GIF 只是为了能被 `_gif_to_jpeg` 前的判断认出，
转换后必须重新判一次类型。

排查同类问题时先看日志里 `图片格式无法识别 ... bytes= head= preview=`，
它能直接告诉你是 GIF、HTML 错误页还是截断文件。

## 店铺选择必须与妙手账号成对（2026-11-30 定）

`shopId` 只在妙手账号内唯一，存档里单独存 shopId 会导致「切账号后
默认认领到别人店里」。存档格式必须是 `accountId:shopId`，读取时校验
账号，对不上返回 null。业务页取店铺一律用 `useScopedShopId(accountId)`，
不要直接读 `currentShopId`。

老存档（裸 shopId）一律丢弃，不要「迁移」成 `当前账号:旧shopId` ——
不知道归属的店铺猜不得。

## 面向用户的错误文案不许用内部术语（2026-11-30 定）

「载体」「中断」「没能建成」这类流水线内部词不能出现在弹窗上。
用户要看的是：上游怎么了（超时/限流/连不上）+ 该做什么（稍后重试 /
先核对采集箱）。技术原文（异常类名、kind、熔断秒数）放
`details["upstream"]`，不要塞进 message。

**特别注意**：回执残缺（上游可能已经建出结果）不能劝「稍后重试」，
那会让用户重复操作造出重复数据。这类必须提示「先核对，勿重复操作」。

## 进度必须能回答「还要多久」（2026-11-30 定）

只给百分比是不够的。267 件 × 10 秒/件 ≈ 45 分钟，用户看到 0% 无法判断
是慢还是卡死（负责人原话：「一直是 0 其实很慢」）。

认领任务的进度有**两个口径**，缺一个就会出现「0% 五分钟」：

- `created` —— 复制阶段的空草稿数（100 件要 3~5 分钟，这期间它是唯一的信号）
- `processed` —— 逐件写入的完成数

`claim_job_service.report()` 的白名单两个都必须放行。ETA 用**本批实测速度**
算，样本 <3 件不给结论，速度 >120 秒/件视为抖动拒绝估算。

## 商品字段错误不许重试（2026-11-30 定）

`长度不能超过` / `不能为空` / `格式不正确` / `不存在` / `已被删除` /
`不能大于` / `不能小于` —— 这些是商品数据本身的问题，重试一万次也一样。

`clm_051734c20ebd` 因为 `sourceAttrs[21].value` 超 255 字符被反复重试，
480 件空转 **77 分钟**才失败（该错误今天报了 102 次）。

`_is_retryable_copy_error` 现在先按文案排除字段错误，再按 kind 判抖动。
上游对**整份** edit 做校验，所以哪怕只改 `sourceList`，旧载体里的
超长脏值也会把整次写入拦死 —— 写入前要 `_clamp_attr_values()` 夹一遍。

## 进度速度不能含首件预热（2026-11-30 定）

认领首件要额外做建仓查询、类目树、类目元数据（整批只做一次），实测
首件 6~26 秒、稳态 3.6~5.8 秒。算速度必须扣掉这笔：

    速度 = (组已用时间 - 首件预热) / (组内已完成件数 - 1)

用 `已用时间 / 累计完成件数` 会让首件开销永久污染分母 —— 前几件算出
12~15 秒/件，越算越慢且永远回不到真实值。

另外 `groupStartedAt` 是**组内**口径，不要拿它去除以跨组累计的
`offset + processed`。两个量不同源，结果没有意义。

## Pacer 是全局串行的，挪调用位置不提速（2026-11-30 定）

`Pacer.wait()` 在锁内 sleep，同账号所有请求串行排队。把一次上游调用
挪到另一个线程（比如把 `claim_to_shop` 从消费者挪到生产者）**不减少
总调用数**，整体耗时不变。只有真正删掉一次调用才能提速。

而认领路径上能删的调用已经没有了：`bind` 删不得（多店铺账号下不显式
绑定，`save_shop` 必报「未设置为预发布店铺」），`read` 删不得（要拿
ossMd5 做乐观锁）。

`UPSTREAM_PACE_SECONDS` 也不要为了快降到 0 —— 2026-11-20 实测只快 12%，
因为妙手收到密集请求会在服务端排队，客户端不睡就得在等响应时睡。

## 判断批次死活不能用会归零的展示字段（2026-12-01 定）

`progress.created` **每组重置为 0**，跨组时必然闪一次 0%。
2026-12-01 我拿它判断「批次卡死」，连错两次：

- 「公共箱没有可复用商品」→ 实测五账号各有 19~20 条 success，且按账号隔离
- 「卡死十几分钟」→ 实测那段时间每分钟 57~96 次上游请求，进程满负荷

正确判据：`updated_at` 是否推进 **加上** 该时间窗内的上游请求数
（`grep '2026-.. ..:..' server.log | grep -c httpx`）。

## 并发不排队，先查 appKey（2026-12-01 定）

`Pacer` 按 `f"{base}|{appKey}"` 分组（`miaoshou.py: pacer_for`），
不同妙手账号的请求互不影响；`claim_job_service.run()` 也没有全局锁。

「三个客户同时跑，好像只有一个在动」**不是排队**。但也不等于另外两个
卡住了 —— 见上一条，先用请求数判断。

## httpx 的 timeout 不是端到端超时（2026-12-01 定）

`httpx.Client(timeout=90.0)` 展开成 `Timeout(connect=90, read=90,
write=90, pool=90)` —— 每个阶段各自计时，**没有整体截止时间**。
上游只要每几十秒吐一点数据，read 超时永远不触发，连接可以挂很久。

实测：认领批次卡在 200/267 十九分钟，线程停在 `do_poll`，
而 `request_timeout` 是 90 秒。

现在 `connect` 压到 30 秒，真正的端到端兜底放在业务层的整体预算上
（`COLLECT_TOTAL_BUDGET_SECONDS`）。不要指望改 `request_timeout` 解决
「一直不返回」的问题。

## 长等待阶段必须上报存活信号（2026-12-01 定）

任何可能跑几分钟的循环（采集等待、件级重试），进度事件都要带
`built / need / attempt / rounds / elapsed` 中的适用项。

原因：卡住的那十几分钟里界面只有「正在批量复制采集箱载体」一句，
负责人无法判断是慢还是死了（「其他的要等这个弄完吗」）。

前端用 `claimStageHint()` 渲染。注意别把噪音塞满正常路径：
`attempt=1` 不显示，`elapsed < 90` 秒不显示。

## 超时不等于失败（2026-12-01）

前端 `abort` 只说明「我不等了」，不说明「后端做错了」。任何长任务
（图片翻译、入库、发布）在超时后必须按 `needs_review` 记录，由后端
事实校正，**不得写 failed**。

判定失败的唯一依据是后端明确返回错误（4xx/5xx 带业务错误码）。

反例（已修）：`AutomationPage` 把 `TIMEOUT` 记成 `process_status='failed'`，
于是后端把 21 张图全翻完（`completed=True`）的同一条数据，记录里写着
「请求超时」，运营看到「都处理完成了还报错」。

## 一个字段不能背两个相反含义（2026-12-01）

`automation_result` 曾同时表示「待入库」和「已入库」：
入库成功置 False，再点入库就被判「未处理完成」，整批 400 失败。

凡是表示状态的布尔字段，出现「置 False 表示做完了」这种反向语义时，
必须拆成显式状态枚举，或在判定处单独区分（如 `already_in`）。

## 长任务超时要与后端排队时间对齐（2026-12-01）

后端有并发闸门（`_PROCESS_SLOTS`）时，请求耗时 = 干活时间 + **排队时间**。
前端超时必须覆盖排队，否则批量操作必然误报。

实测：20 件争 5 个名额，单件 `总=359374ms` 中 311 秒在排队，
前端给 300 秒 → 必然超时。现在名额 8、前端 600 秒。

## 子进程必须自己修 sys.path（2026-12-01）

被 `subprocess.run([sys.executable, script.py])` 拉起的脚本，`sys.path[0]`
是**脚本所在目录**。脚本里 `import services.xxx` 会失败。

脚本自己补：`sys.path.insert(0, str(Path(__file__).resolve().parent.parent))`。
不要依赖调用方配 PYTHONPATH —— 换 cwd / 换启动方式就会退化。

事故：`ocr_worker.py` 因此长期退出码 3，OCR 全废，纯图不再被筛掉，
单件从几张变 21~26 张全翻，进而撑爆所有超时。

## 错误不能说「稍后重试」除非重试真的有用（2026-12-08）

分清三类，动作完全不同：

| 类型 | 例子 | 处理 |
|---|---|---|
| 瞬时 | 网关超时 / 限流 | 退避重试（`_is_upstream_transient`） |
| 永久 · 账号 | 未授权【阿里1688】/ 应用被禁用 / 令牌失效 | **立刻停**，说清去哪个后台授权 |
| 永久 · 数据 | 字段超长 / 类目不存在 | 立刻抛，重试无用 |

永久错误必须同时做两件事，缺一件用户就还是不知道怎么办：

1. **停** —— 不要按链接/按块继续空转（实测 24~30 秒 → 3.8 秒，119.7 秒 → 7.6 秒）
2. **上屏** —— 写进 `Batch.errors`（结构化 `{kind, message, action, needAuth}`）
   和 `progress.reason/action`，卡片直接渲染，不能只写进 `BatchItem.message`
   让人去点「查看明细」

### 传上去才算数

错误对象的标记（`permanent=True`）在**每一层包装时都要保住**。
`collect_and_fill_carriers` 曾把 `CarrierError` 折成 `failures` 字符串，
`permanent` 就此蒸发，上层照常重试 —— 单测全绿，实跑 119.7 秒。
改这条链路时，务必在生产库上真跑一个批次。

### `except XxxError: return None` 之前先问一句

「这个异常会不会说明整条路都不通？」`find_in_common_box` 原来把
「未授权」当成「公共箱里没有」，于是每条链接再失败一次。

## 生产库脚本必须加载服务环境变量（2026-12-08）

服务器上的诊断脚本如果只 `sys.path.insert` 而不读
`/etc/aohuang-listing-v2.env`，会连到 SQLite，`Account` 表 0 行 ——
看起来像「账号不存在」，其实是连错库。

```python
for line in open("/etc/aohuang-listing-v2.env", encoding="utf-8"):
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())
```

另外服务的 Python 是 `/opt/miaoshou-listing-v2/venv/bin/python`，
系统 `python3` 没有 sqlalchemy。

## 成品仓库的数量口径：627 是怎么算出来的（2026-12-08）

负责人反复说过「每次我说成品仓库的都会算一些别的没有用的进去」——
因为 `products` 表里同时躺着好几种不该算的货。**任何盘点都必须用
`list_products` 的同一套条件**，不要自己按 status 数。

```python
# 成品仓库 = 这四条同时成立
Product.deleted_at.is_(None)          # 软删除的不算
Product.automation_result.is_(False)  # 还在自动化结果里的不算
Product.status.in_(["ready", "published"])
```

实测（2026-12-08）：

| 口径 | 件数 | 说明 |
|---|---|---|
| 表里所有行 | 981 | |
| 其中 `archived` | 286 | 全是软删除的归档货 |
| 其中 `ready` | 625 | **含 26 件软删除 + 42 件自动化结果** |
| 其中 `published` | 70 | |
| 存活（`deleted_at IS NULL`） | 669 | |
| 存活但仍是自动化结果 | 42 | 还没「加入成品仓库」 |
| **成品仓库** | **627** | ready 557 + published 70 |

学员视角还要再减 19 件受限分组（`group_access.visible_group_ids`）：

```
自营海外仓 3 + 海外仓定制款 6 + 精品 10 = 19
627 - 19 = 608   ← 学员看到的
```

**这 19 件保留隐藏**（负责人 2026-12-08 确认）：这三组走合作厂家、
拿货价标高，学员按它发出去是卖一件亏一件。

### 教训

我第一次盘成 695 件，就是把「软删除 26」和「自动化结果 42」算进去了。
按 `status` 直接 count 必然错，因为 `status` 与「在不在成品仓库」是两回事：
`ready` 里既有软删除的、也有还没入仓的自动化结果。

## 软删除的两批不能一起删（2026-12-08）

`deleted_at IS NOT NULL` 一共 312 行，但性质完全不同：

| 批次 | 件数 | 引用 | 处理 |
|---|---|---|---|
| `status=ready` | 26 | `product_claims` 0、`publish_logs` 0、`image_jobs` 0、`automation_run_items` 0 | **已真删**（备份 `_audit/purged_26_backup.json`） |
| `status=archived` | 286 | `product_claims` 467、`publish_logs` 230、`image_jobs` 1、`automation_run_items` 1 | **不能删**，删了会连带毁掉认领与发布台账 |

真删前必须先跑一次全表引用扫描（`information_schema` 里找所有带
`product_id` 列的表），确认 0 引用才动手。只看 `publish_logs` 一张表
会漏掉 `product_claims` —— 我第一次就漏了，差点把 286 件的 467 条
认领记录一起带走。

## 任何吃 onnxruntime 的脚本必须走短命子进程（2026-12-08 事故）

### 事故

我写了个图片合规扫描脚本 `_audit/image_audit_server.py`，**在同一个进程里
连续跑了 627 件商品 × 最多 9 张图**。结果生产机被打死：

```
TCP 22/80/443 三次握手 0.00s 完成   ← 内核正常
SSH banner        → 空/超时          ← sshd 不响应
HTTP GET          → 10s 无任何数据    ← nginx/uvicorn 不响应
ping              → 正常
```

内核能接连接、用户态全哑 —— 这是内存耗尽后的 swap 抖动。只能云控制台
强制重启，SSH 进不去。

### 这个坑项目里早就写过

`server/services/ocr_runner.py` 开头原文：

> 单件商品处理完，进程 RSS 从 223 MB 涨到 1075 MB，**结束后不回落**；
> 连续处理 8 件就顶到 6.5 GB 被内核 OOM 杀掉。
> 唯一可靠的办法是**把 OCR 放进短命子进程**。

我读过这段，还是写了单进程循环。所以规则不能只是「记得」：

### 硬性要求

**任何 import `onnxruntime` / 调 `_rapidocr_engine()` 的代码，必须满足全部四条：**

1. **一批一进程** —— 用 `subprocess.run([python, ...])` 拉起，跑完退出。
   主进程只持有文字结果（几 KB）。绝不在主进程里循环调 engine。
2. **内存闸** —— `resource.setrlimit(RLIMIT_AS, ...)` 给自己封顶，
   超了是自己被 SIGKILL，内核立刻回收，不连累 nginx/sshd。
3. **启动前体检** —— 读 `/proc/meminfo` 的 `MemAvailable`，低于 1.5 GB 直接退出。
   生产服务优先。
4. **批间让路** —— 每批之间 `sleep`，把 CPU 还给 Pacer / 发布任务。

参考实现：`_audit/image_audit_safe.py`（四道闸都有）。

### 判断「服务是不是真的挂了」

别只 `curl` 就下结论说「服务器 CPU/内存没满」。区分这两种状态：

| 现象 | 含义 |
|---|---|
| `connect()` 立即成功，但 `recv()` 超时 | **内核活着，用户态卡住** → 内存/IO 卡死 |
| `connect()` 就超时 | 网络/防火墙/机器关机 |

上一版我 ping 通了就说「网络正常、可能是 VPN」，方向错了：
握手成功恰恰说明网络没问题，问题在服务器用户态。

## 大范围扫描必须可断点续跑（2026-12-08）

627 件的扫描跑到一半被打断，如果重跑就等于把风险再赌一次。
输出用 **jsonl 追加**，启动时先读已有结果、跳过已完成的 id。
`_audit/image_audit_safe.py` 已按此实现。

## 图片违规检测的三类缺口 + 一条铁律（2026-12-08）

负责人：「为什么自动化处理的时候还会有这些」+「OCR 一挂就不能处理啊」。

### 铁律：`remove` 不等于删除

`select_translatable_images()` 对主图/详情图/SKU 图三类都会跑 OCR，
但它的返回值是**「要提交翻译的图」**，不是「要保留的图」：

```python
picked = select_translatable_images(payload, ...)   # 只含要翻译的
for source in ("main", "sku", "detail"):
    urls = picked.get(source)      # 判 remove 的图只是不在这份名单里
```

**判 `remove` 的图只是「不翻译」，原图仍留在商品里。**

真正会删图的只有 `_drop_main_images(payload, removeIndexes)`，而它只改
`payload["imgUrls"]`（主图）。详情图在 `notes` 的 HTML 里、SKU 图在
`skuPropertyList` 里，**没有任何删除逻辑**。

现场铁证（生产库 id=466，详情图 8 张）：

    🔴remove  疑似厂家宣传：ODM
    🔴remove  疑似厂家宣传：ODM

这两张判了 remove 的图一直挂在商品上，跟着上架被判违规。

修法：新增 `gate_service.detail_image_gate()` + `warehouse_service._drop_detail_images()`，
在保存前把 `removeUrls` 从 `notes` 里真正删掉。删 img 必须复用
`image_store._drop_dead_detail_image()` 的三段正则 —— 妙手 notes 的最后一张图
经常缺闭合标签（`<img src="...jpg` 没有 `">`），自己写正则必然漏。

### 三类漏判（词库缺口）

原来 `classify_text` 只有「厂家宣传」「尺码表」两类，下面这些全部判 keep 放过：

| 漏判 | 实测 |
|---|---|
| 品牌名 | `855` 图上 `Dior` → keep |
| 他平台水印 | `935` 图上 `taobao.com`、`923` 图上 `Lazada/Shopee` 墙 → keep |
| 绝对化用语 | `493` 图上 `Pilihan Terbaik` 金徽章 → keep |

已补 `BRAND_WORDS` / `PLATFORM_WORDS` / `ABSOLUTE_WORDS` / `_FAKE_RATING`。
判定顺序：**品牌 → 平台引流 → 厂家宣传 → 尺码图 → 绝对化 → 中文 → keep**，
致命项优先（一条图上可能同时有多个问题）。

匹配用独立词边界：`vans` 不能命中 `advance`，`apple` 不能命中 `pineapple`。
`tiktok` 不列入平台词 —— 那是我们自己的平台。

### 单字不算中文

`CHINESE` 原本「有汉字就判」，实测 16 件 blocker 里 8 件是 OCR 把图案、
商标误读成汉字（`二二二二` 是鞋面花纹、`心` 是装饰、`大` 是图形商标）。
现在按「连续 ≥3 个汉字」判中文文案；单字降级为 `review` 交人工看图。

### OCR 失败必须阻断（负责人口径）

`detail_image_gate` 原来 OCR 异常时 return 空 `removeUrls` + 一条 warning，
等于「没查出问题 = 没问题」—— 图根本没被看过就上架了。

现在 OCR 异常、或任一张图 OCR 失败，都返回 `error=True`，
由 `pre_save_gate` 转成 block：
「详情图没能完成 OCR 核验，已停止保存」。人工确认后可传
`allow_image_review=True` 放行（会记一条 warning，说明图未核验）。

**没看过 ≠ 没问题。** 这条同样适用于以后任何新增的检测环节。

### 为什么改了这些还要靠全量体检

自动化只能在**入仓那一刻**拦。已经入库的 626 件是按旧规则进来的，
规则改了不会回溯。所以：

  · 新增规则后，存量必须单独跑一次全量体检（`_audit/image_audit_safe.py`）
  · 体检脚本必须走短命子进程（见上一节，否则 OOM 打死生产机）

## 认领断点续跑：载体必须记账（2026-12-11）

### 负责人要求（原话）

> 批次里面如果成功覆盖的就会打上标记，而失败和没有开始覆盖的都没有，
> 下次继续恢复任务的时候就会把前面失败的和没有做完的全部弄完，
> 其次没有建出来的载体还是接着弄懂吗，我要的以后也没问题懂吗

### 现场事故

607 件的认领跑成 397 成功，**采集箱里却有 500 条**，全是同一件商品的
不同载体草稿（同一个 `commonId=4196183494`，创建时间从 16:30 到 17:06
每分钟 10~17 条，匀速刷了 36 分钟）。

差额 103 条 = 「载体建出来了，但覆盖失败/中断」留下的空壳。

根因不是复制逻辑错，而是**批次表里根本不存载体 ID**：
`carrier_created` 事件只写进 `progress`（给界面看的临时状态），
数据库里什么都不留。于是：

  · 覆盖失败 → 那件商品被判 failed
  · 但它的载体其实已经建出来了，只是没人记得 ID
  · 续跑只能重新建 → 采集箱 500 → 700 → …，越跑越脏

### 修复：两列 + 三态

`batch_items` 新增：

| 列 | 类型 | 含义 |
|---|---|---|
| `carrier_id` | BigInteger | 上游草稿 ID（`collectBoxDetailId`） |
| `carrier_stage` | String(16) | `""` 未建 / `built` 已建未覆盖 / `covered` 已覆盖成功 |

写入时机：

  · `carrier_created` 事件 → `carrier_id` + `carrier_stage="built"`（**只 flush 不 commit**）
  · 覆盖成功 → `carrier_stage="covered"`

### 续跑口径（改自旧行为）

旧：只捡 `pending`，`failed` 一律不碰 —— 那 3 件「结果未知」永远卡住，
用户得手工去采集箱一条条认。

新：`pending` + `failed` 都续跑，成功件跳过。安全性靠 `carrier_id` 保证：

  · 已建出载体 → 复用那个草稿**重新覆盖**，不复制新的 → 不会多出重复草稿
  · 没建出载体 → 正常建，跟第一次一样

所以「结果未知」不再需要人工核对：载体 ID 就是核对结果。

### 复用怎么走

`continue_job` 把 `{warehouseId: carrierId}` 写进新批次的
`settings.request.reuseCarriers` → `publish(_reuse_carriers=...)` 按组
换成本组下标（`local_reuse`）→ `collect_and_fill_carriers(reuse_carriers=...)`：

```python
reuse_indexes = set(reuse)
for idx in sorted(reuse):
    publish_carrier(reuse[idx])      # 先塞进队列
missing = len(payload_list) - len(reuse_indexes)
collect_carriers(count=missing)      # 生产者只补缺失的
```

**顺序必须与 `payload_list` 对齐**：消费者按下标取 payload 去覆盖，
下标错了会把 A 商品的数据写进 B 商品的草稿。

### 两个必须记住的坑

**① 记账只能 flush，不能 commit**

`report` 回调是在 `publish` 内部被调用的。如果那里 `db.commit()` 或
`db.rollback()`，会把调用方正在用的会话状态（`stop_after_chunk` /
unknown outcome 判定）一起打乱 —— 实测表现为「上游已经报超时了，
下一块却还在继续跑」。

**② 模型和迁移必须一起加进部署清单**

`models/batch.py` 和 `migrations/versions/xxx.py` 之前都不在
`scripts/deploy_server.py` 的 FILES 里。不加的后果：
线上模型是旧的 → 读 `carrier_id` 直接 `AttributeError`；
或者模型与库不一致看不出来，表现为「续跑永远从头建载体」。

清单守卫这次拦住了，报「遗漏 migrations/versions/20261211_0001_carrier_resume.py」。

## 跨店铺写入：马来 + 菲律宾共用英语数据（2026-12-11）

### 负责人提的问题（原话）

> 从成品仓库认领，比如说是认领到马来店铺，然后认领成功之后，在妙手采集箱
> 里面更换认领到其他国家店铺，覆盖的所有数据都会丢失只剩下未覆盖的载体，
> 切换回马来又显示了

> 现在只需要马来和菲律宾，这两个是一次写入不增加时间吧

### 根因：妙手的数据按 shop 维度各存一份

`claim_to_shop(detail_ids, shop_ids)` 和 `save_shop(detail_id, shop_id, ...)`
都带 shopId。**一个载体 ID 在不同 shop 下对应不同数据** —— 我们只写了马来
那一维，所以切到菲律宾看到的是空壳。数据没丢，是那个维度从没写过。

`_carrier_snapshot` 的注释早就写明了这个模型：

> 公共箱复制出来的载体可能是两种维度之一：
> `"shop"` 已归属某个店铺 → `get_shop_collect_item_info(detailId, shopId)`
> `"site"` 只归属站点 → `get_site_collect_item_info(detailId, site)`

### 为什么「顺便写」几乎不增加时间

关键在**语言**，不在国家：

| 站点 | 语言 | 能否共用英语数据 |
|---|---|---|
| MY 马来 | `["ms", "en"]` | ✅ |
| PH 菲律宾 | `["en"]` | ✅ 与 MY 共用 |
| SG 新加坡 | `["en", "zh"]` | ❌ 含 zh，不在 MY 集合里 |
| TH 泰国 | `["th"]` | ❌ 完全不同 |
| VN 越南 | `["vi"]` | ❌ |
| ID 印尼 | `["id"]` | ❌ |

马来和菲律宾共用同一份英语 body，**不需要额外翻译**，只多几次 save_shop 往返。

### 实现

| 位置 | 改动 |
|---|---|
| `publish_service._compatible_extra_shops` | 按**语言集合**判定，不用站点白名单 |
| `publish_service.publish` | 算出 `extra_shop_ids`，传进 `progress_options` |
| `carrier_service.collect_and_fill_carriers` | 新增 `extra_shops` 参数 |
| `carrier_service.fill_carriers` | 新增 `extra_shops`，主店铺先写，附加店铺失败只记日志 |
| `carrier_service._multi_shop_body` | 把 body 的 `shopIdToWarehouseIdAndStockMap` 按店铺展开 |

### 判定口径（安全边界，别放宽）

候选店铺的语言集合必须是**目标集合的子集**，且包含 payload 实际用的语言：

```
MY(ms,en) → PH(en)        ✅ en ⊂ {ms,en}
MY(ms,en) → SG(en,zh)     ❌ zh 不在 {ms,en} 里
TH(th)    → MY(ms,en)     ❌ 泰语数据灌进马来站 = 违规内容
PH(en)    → MY(ms,en)     ❌ 马来站要 ms，反过来不安全
```

**为什么不写站点白名单**：站点会变（新开站、改语言政策）。按语言集合判断，
以后新增站点自动适用，不用改代码。

### 仓库 ID 每个店铺不同（实测）

```
MY 19977183 → 仓库 7706360053603878664
PH 20193320 → 仓库 7709383880087947060
```

所以 `shopIdToWarehouseIdAndStockMap` 必须按店铺分别填：
`{MY: {MY仓: 库存}, PH: {PH仓: 库存}}`。这个结构妙手本来就是多店铺的。

### 写入顺序与失败策略

1. **主店铺先写**，失败立刻抛（它必须成功）
2. **附加店铺后写**，失败只记 warning，不把整件判失败
   —— 主店铺已经可用，不能因为第二个店铺的偶发错误让商品白处理

### 生产验证

```
账号 12 黄映明: MY(19977183) + PH(20193320) → 顺带写入 [20193320] ✅
账号 8 奚佳玥:  MY(19974446) + PH(20075695) → 顺带写入 [20075695] ✅
账号 21 任秀俊: MY(19435690) + PH(20549193) → 顺带写入 [20549193] ✅
```

测试：`tests/test_multi_shop_fill.py` 13 条，覆盖 4 种语言组合 + 禁用店铺 +
body 展开 + 写入顺序。
