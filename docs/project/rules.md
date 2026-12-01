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
