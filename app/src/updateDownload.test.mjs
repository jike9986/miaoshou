/**
 * 分段下载的核心逻辑测试。
 *
 * 2026-11-20 负责人反馈「下载更新很慢」，实测本机到香港服务器：
 *
 *   单连接   65.4s   188 KB/s
 *   6 并发   17.9s   685 KB/s   ← 3.6x
 *
 * 所以改成 HTTP Range 分段并发。这里钉住三件最容易出错的事：
 *
 * 1. **切片必须无缝覆盖整个文件** —— 少一个字节就会留下零字节空洞，
 *    sha256 必然不符，但报错会指向「校验失败」，让人误以为服务器给错包。
 * 2. **最后一段必须正好到 total-1** —— 超出会 416，不足会缺数据。
 * 3. **白名单必须精确匹配** —— 用 endsWith/includes 会让
 *    `aohuang888.xyz.evil.com` 通过，等于白名单形同虚设。
 */
import test from "node:test";
import assert from "node:assert/strict";
import {
  ALLOWED_HOSTS,
  DOWNLOAD_CONCURRENCY,
  MIN_SEGMENT_BYTES,
  createProgressReporter,
  planSegments,
  planUpdate,
  payloadInstallPowerShellScript,
  rangeHeader,
  segmentLength,
  segmentsCoverExactly,
  validateUpdateUrl,
  isCdnHeaders,
  NSIS_SILENT_FLAGS,
  installerArguments,
  installPowerShellScript,
} from "../src/updateDownload.ts";


// --- 下载地址白名单 ---------------------------------------------------------

test("accepts both official hosts over https", () => {
  for (const host of ALLOWED_HOSTS) {
    const url = `https://${host}/miaoshou-downloads/AohuangShangpin-0.1.30-Setup.exe`;
    assert.equal(validateUpdateUrl(url), url, host);
  }
});

test("rejects lookalike hosts that merely contain the official name", () => {
  // 这些都是「包含」但不等价的域名。用 endsWith / includes 就会放行。
  const evil = [
    "https://evilaohuang888.xyz/x.exe",
    "https://aohuang888.xyz.evil.com/x.exe",
    "https://notaohuang888.com/x.exe",
    "https://aohuang888.com.evil.cn/x.exe",
    "https://xaohuang888.xyz/x.exe",
  ];
  for (const url of evil) {
    assert.equal(validateUpdateUrl(url), null, url);
  }
});

test("rejects http, non-443 ports, credentials and non-exe paths", () => {
  assert.equal(validateUpdateUrl("http://aohuang888.xyz/x.exe"), null);
  assert.equal(validateUpdateUrl("https://aohuang888.xyz:8443/x.exe"), null);
  assert.equal(validateUpdateUrl("https://user:pw@aohuang888.xyz/x.exe"), null);
  assert.equal(validateUpdateUrl("https://aohuang888.xyz/x.exe.sha256"), null);
  assert.equal(validateUpdateUrl("not a url"), null);
  assert.equal(validateUpdateUrl(""), null);
  // 2026-12-04 起允许 .zip（增量包），但**别的扩展名仍然拒绝**。
  // 放宽的只是扩展名这一条，域名白名单与 https 限制不变。
  assert.equal(validateUpdateUrl("https://aohuang888.xyz/x.zip"),
    "https://aohuang888.xyz/x.zip");
  assert.equal(validateUpdateUrl("https://aohuang888.xyz/x.rar"), null);
  assert.equal(validateUpdateUrl("https://aohuang888.xyz/x.msi"), null);
});

test("explicit port 443 is allowed", () => {
  // `new URL()` 会把默认端口 443 去掉，所以返回的是不带端口的形式。
  // 关键：显式写 :443 能通过校验（不算「非常规端口」）。
  assert.equal(validateUpdateUrl("https://aohuang888.xyz:443/x.exe"),
    "https://aohuang888.xyz/x.exe");
});

test("hostname comparison is case-insensitive", () => {
  // `new URL()` 会把 hostname 规范化为小写，所以返回值是小写形式。
  // 关键是「大写输入也能通过校验」，而不是返回原样字符串。
  assert.equal(validateUpdateUrl("https://AOHUANG888.XYZ/x.exe"),
    "https://aohuang888.xyz/x.exe");
  assert.equal(validateUpdateUrl("https://Aohuang888.Com/x.exe"),
    "https://aohuang888.com/x.exe");
});


// --- 切片规划 ---------------------------------------------------------------

test("small files are not segmented", () => {
  // 小于 2 × MIN_SEGMENT_BYTES 不分段：请求开销大于收益
  assert.deepEqual(planSegments(0), []);
  assert.deepEqual(planSegments(-1), []);
  assert.deepEqual(planSegments(MIN_SEGMENT_BYTES), []);
  assert.deepEqual(planSegments(MIN_SEGMENT_BYTES * 2 - 1), []);
});

test("real installer size covers every byte exactly once", () => {
  // 0.1.29 安装包的真实大小
  const total = 74819729;
  const segments = planSegments(total);
  assert.ok(segments.length > 1, segments.length);
  assert.ok(segmentsCoverExactly(segments, total),
    `切片不连续或未覆盖：${JSON.stringify(segments)}`);
  // 不允许重叠：累加长度必须正好等于总长
  const sum = segments.reduce((acc, item) => acc + segmentLength(item), 0);
  assert.equal(sum, total);
});

test("segments are contiguous across many sizes", () => {
  for (const total of [
    MIN_SEGMENT_BYTES * 2,
    MIN_SEGMENT_BYTES * 3 + 1,
    MIN_SEGMENT_BYTES * 5,
    100_000_000,
    18_000_000,
    191_000_000,
  ]) {
    const segments = planSegments(total);
    if (segments.length === 0) continue;
    assert.ok(segmentsCoverExactly(segments, total), `total=${total}`);
  }
});

test("never exceeds configured concurrency", () => {
  const segments = planSegments(700 * 1024 * 1024);
  assert.ok(segments.length <= DOWNLOAD_CONCURRENCY, segments.length);
});

test("last segment ends exactly at total-1", () => {
  const total = 74_819_729;
  const segments = planSegments(total);
  assert.equal(segments[segments.length - 1].end, total - 1);
});

test("first segment starts at 0", () => {
  const segments = planSegments(74_819_729);
  assert.equal(segments[0].start, 0);
});

test("range header format is what servers expect", () => {
  assert.equal(rangeHeader({ start: 0, end: 1023 }), "bytes=0-1023");
  assert.equal(rangeHeader({ start: 5000, end: 9999 }), "bytes=5000-9999");
});

test("segmentLength is inclusive on both ends", () => {
  assert.equal(segmentLength({ start: 0, end: 0 }), 1);
  assert.equal(segmentLength({ start: 0, end: 1023 }), 1024);
  assert.equal(segmentLength({ start: 100, end: 199 }), 100);
});

test("segmentsCoverExactly rejects gaps and overlaps", () => {
  const total = 100;
  // 正常
  assert.equal(segmentsCoverExactly([{ start: 0, end: 49 }, { start: 50, end: 99 }], total), true);
  // 中间缺一个字节
  assert.equal(segmentsCoverExactly([{ start: 0, end: 48 }, { start: 50, end: 99 }], total), false);
  // 重叠
  assert.equal(segmentsCoverExactly([{ start: 0, end: 50 }, { start: 50, end: 99 }], total), false);
  // 没到结尾
  assert.equal(segmentsCoverExactly([{ start: 0, end: 98 }], total), false);
  // 不从 0 开始
  assert.equal(segmentsCoverExactly([{ start: 1, end: 99 }], total), false);
  // 空
  assert.equal(segmentsCoverExactly([], total), false);
});

test("handles non-integer totals defensively", () => {
  assert.deepEqual(planSegments(Number.NaN), []);
  assert.deepEqual(planSegments(Number.POSITIVE_INFINITY), []);
  assert.deepEqual(planSegments(0.5), []);
});


// --- 白名单内容 -------------------------------------------------------------

test("new download domain is whitelisted while main domain stays", () => {
  // 主域必须留着：老版本客户端只认 aohuang888.com
  assert.ok(ALLOWED_HOSTS.includes("aohuang888.com"));
  // 2026-11-20 为下载 CDN 新买的域名
  assert.ok(ALLOWED_HOSTS.includes("aohuang888.xyz"));
  // 不能因为买新域名就把别的顺手加进来
  assert.equal(ALLOWED_HOSTS.length, 2);
});

// --- CDN 判定（决定要不要分段）----------------------------------------------

test("detects Cloudflare via every marker", () => {
  // 任何一个标记出现都要判定为 CDN。漏判会让用户走 6 并发、下载慢 6 倍。
  assert.equal(isCdnHeaders({ server: "cloudflare" }), true);
  assert.equal(isCdnHeaders({ "cf-ray": "a5d7-NRT" }), true);
  assert.equal(isCdnHeaders({ "cf-cache-status": "HIT" }), true);
  assert.equal(isCdnHeaders({ server: "cloudflare", "cf-cache-status": "MISS" }), true);
});

test("detects other CDNs conservatively", () => {
  assert.equal(isCdnHeaders({ via: "1.1 cloudfront.net (CloudFront)" }), true);
  assert.equal(isCdnHeaders({ "x-cache": "Hit from cloudfront" }), true);
  assert.equal(isCdnHeaders({ "x-amz-cf-id": "abc" }), true);
});

test("header names are case-insensitive", () => {
  // 这个 bug 真实存在过：只按小写取值时，传 `Server` 就取不到，
  // Cloudflare 被判成直连 → 所有用户走 6 并发 → 下载慢 6 倍。
  assert.equal(isCdnHeaders({ Server: "cloudflare" }), true);
  assert.equal(isCdnHeaders({ "CF-Ray": "a5d7-NRT" }), true);
  assert.equal(isCdnHeaders({ "CF-CACHE-STATUS": "HIT" }), true);
  assert.equal(isCdnHeaders({ VIA: "cloudfront" }), true);
});

test("header values are case-insensitive", () => {
  assert.equal(isCdnHeaders({ Server: "CLOUDFLARE" }), true);
  assert.equal(isCdnHeaders({ Via: "CloudFront" }), true);
});

test("plain origin server is not treated as CDN", () => {
  // 直连源站（nginx）要能正确判成「非 CDN」，否则分段这个收益就丢了。
  assert.equal(isCdnHeaders({ server: "nginx/1.18.0 (Ubuntu)" }), false);
  assert.equal(isCdnHeaders({}), false);
  assert.equal(isCdnHeaders({ server: "Apache" }), false);
  assert.equal(isCdnHeaders({ "content-type": "application/octet-stream" }), false);
});

test("handles array header values", () => {
  // 同名多值头在 Node 里是数组
  assert.equal(isCdnHeaders({ "cf-ray": ["a5d7-NRT", "a5d8-NRT"] }), true);
  assert.equal(isCdnHeaders({ server: ["nginx"] }), false);
});

test("handles null and undefined values without throwing", () => {
  assert.equal(isCdnHeaders({ server: null, "cf-ray": undefined }), false);
  assert.equal(isCdnHeaders({ "cf-ray": null, server: "cloudflare" }), true);
});


// --- Inno 安装器参数（2026-11-23 事故回归）----------------------------------
//
// 事实：`/S` 才是 NSIS 的静默参数（而 NSIS 是 electron-builder 的标准安装包）。
// 之前项目用 Inno 打安装包却传 `/S`，Inno 不认 → 弹图形向导 → 用户关掉软件后
// 什么也没发生。现在安装包与参数统一走 NSIS。

const WIN_DIR = String.raw`D:\软件\奥皇上品`;
const SPACE_DIR = String.raw`C:\Program Files\Aohuang`;

test("uses the NSIS silent switch", () => {
  const args = installerArguments(WIN_DIR);
  assert.ok(args.includes("/S"), "NSIS 静默安装就是 /S");
  for (const flag of NSIS_SILENT_FLAGS) assert.ok(args.includes(flag), flag);
});

test("never leaks Inno-only switches into an NSIS installer", () => {
  const args = installerArguments(WIN_DIR);
  for (const flag of ["/VERYSILENT", "/SILENT", "/SUPPRESSMSGBOXES", "/NOCANCEL", "/NORESTART"]) {
    assert.ok(!args.includes(flag), `${flag} 是 Inno 的参数，NSIS 会当成未知开关`);
    assert.ok(!args.some((a) => a.startsWith(flag)), `${flag}= 不该出现`);
  }
});

test("pins the install directory with /D= so shortcut and install dir can never diverge", () => {
  const args = installerArguments(WIN_DIR);
  assert.equal(args[args.length - 1], `/D=${WIN_DIR}`,
    "/D= 必须是最后一个参数（NSIS 把 /D= 之后的整段当作目录）");
});

test("does not quote the /D= value even when the path has spaces", () => {
  const args = installerArguments(SPACE_DIR);
  assert.equal(args[args.length - 1], `/D=${SPACE_DIR}`,
    "NSIS 的 /D= 取值不允许带引号，带引号会装到错误目录");
  assert.ok(!args[args.length - 1].includes('"'));
});

test("strips a trailing slash so the same dir is not compared as a different string", () => {
  assert.deepEqual(installerArguments(WIN_DIR + "\\"), installerArguments(WIN_DIR));
  assert.deepEqual(installerArguments(WIN_DIR + "/"), installerArguments(WIN_DIR));
});

test("omits /D= when the install dir is unknown", () => {
  for (const dir of [undefined, "", "   "]) {
    assert.deepEqual(installerArguments(dir), [...NSIS_SILENT_FLAGS], String(dir));
  }
});

/**
 * 下载进度必须随字节**持续增长**，不能等整段收完才跳（2026-12-04）。
 *
 * 负责人：「下载更新怎么一直是0」。
 *
 * 分段下载原来把整段收完才上报一次字节数，而 71MB 按 6 路切成约 12MB
 * 一段 —— 第一段收完之前进度一直是 0，网络慢能停好几分钟。
 * 下面钉住三件事：
 *   1. 每块数据都要累加（不是段末才加）
 *   2. 百分比随字节线性增长
 *   3. 节流只影响"什么时候报"，不影响累加的总数
 */
test("进度随每块数据累加，不是等到段末", () => {
  const seen = [];
  const report = createProgressReporter(1000, (p) => seen.push(p.percent), 100);
  // 模拟 10 块、每块 100 字节：应该看到 10%、20% … 而不是最后才 100%
  for (let i = 0; i < 10; i += 1) report(100);
  assert.deepEqual(seen, [10, 20, 30, 40, 50, 60, 70, 80, 90, 100]);
});

test("第一块数据就要产生进度，不能等到段末", () => {
  const seen = [];
  const total = 12 * 1024 * 1024;           // 一段的真实大小
  const report = createProgressReporter(total, (p) => seen.push(p), 512 * 1024);
  report(1024 * 1024);                      // 只收到 1MB（整段才 12MB）
  assert.equal(seen.length, 1, "收到 1MB 就该报一次，不能等整段收完");
  assert.equal(seen[0].received, 1024 * 1024);
  assert.ok(seen[0].percent > 0 && seen[0].percent < 100);
});

test("节流不丢字节：累计收到的字节数始终准确", () => {
  let last = null;
  const report = createProgressReporter(1000, (p) => { last = p; }, 10 * 1000);
  // 步长比总量还大 → 只在最后一块（正好等于 total）报一次
  for (let i = 0; i < 10; i += 1) report(100);
  assert.equal(last.received, 1000);
  assert.equal(last.percent, 100);
});

test("total 未知时用已收字节当分母，进度不炸", () => {
  const seen = [];
  const report = createProgressReporter(0, (p) => seen.push(p.percent), 1);
  report(500);
  report(500);
  assert.deepEqual(seen, [100, 100], "未知总量时不能算出 >100 或 NaN");
});

test("非法字节数不计入", () => {
  const seen = [];
  const report = createProgressReporter(1000, (p) => seen.push(p.received), 1);
  report(0);
  report(-5);
  report(Number.NaN);
  assert.deepEqual(seen, [], "0/负数/NaN 不该产生进度回调");
});

/* ==========================================================================
 * 增量更新（2026-12-04）
 *
 * 负责人：「每次更新太慢了」。
 *
 * 安装包 71MB，其中 99.8% 是 Electron 运行时；我们自己的代码
 * （app.asar + web）压缩后只有约 0.3MB。绝大多数版本运行时没变，
 * 却每次都让用户重下 71MB。
 *
 * 下面钉住「什么时候可以走增量」这个安全边界 —— 判错的后果是
 * 用户更新完软件直接打不开，所以宁可退回整包。
 * ======================================================================== */

const MANIFEST = {
  version: "0.1.83",
  url: "https://aohuang888.com/miaoshou-downloads/AohuangShangpin-0.1.83-aaaa-Setup.exe",
  sha256: "a".repeat(64),
  sizeBytes: 71462572,
  payload: {
    url: "https://aohuang888.com/miaoshou-downloads/AohuangShangpin-0.1.83-payload-bbbb.zip",
    sha256: "b".repeat(64),
    sizeBytes: 314572,
    runtime: "31.7.7",
  },
};

test("运行时一致时走增量包（0.3MB 而不是 71MB）", () => {
  const plan = planUpdate(MANIFEST, "31.7.7");
  assert.equal(plan.mode, "payload");
  assert.ok(plan.url.endsWith(".zip"));
  assert.equal(plan.sizeBytes, 314572);
});

test("运行时不一致必须走整包", () => {
  // Electron 从 31.7.7 升到 33.x：只换 asar 会启动崩溃
  const plan = planUpdate(MANIFEST, "33.0.0");
  assert.equal(plan.mode, "full");
  assert.ok(plan.url.endsWith(".exe"));
  assert.match(String(plan.reason || ""), /运行时/);
});

test("增量包缺校验值时走整包", () => {
  const broken = { ...MANIFEST, payload: { ...MANIFEST.payload, sha256: "" } };
  assert.equal(planUpdate(broken, "31.7.7").mode, "full");
  const bad = { ...MANIFEST, payload: { ...MANIFEST.payload, sha256: "abc" } };
  assert.equal(planUpdate(bad, "31.7.7").mode, "full");
});

test("没有 payload 字段时走整包（老清单兼容）", () => {
  const { payload: _drop, ...noPayload } = MANIFEST;
  const plan = planUpdate(noPayload, "31.7.7");
  assert.equal(plan.mode, "full");
  assert.ok(plan.url.endsWith(".exe"));
});

test("增量包装脚本必须带备份与回滚", () => {
  const script = payloadInstallPowerShellScript({
    zipPath: "C:/updates/payload.zip",
    resourcesDir: "D:/app/resources",
    restartPath: "D:/app/AohuangShangpin.exe",
    logPath: "C:/updates/install.log",
  });
  // 换文件前先备份
  assert.match(script, /app\.asar\.bak/);
  assert.match(script, /web\.bak/);
  // 失败要还原（否则软件打不开且无法回退）
  assert.match(script, /rollback done/);
  assert.match(script, /Move-Item[^;]*bakAsar/);
  // 成功要重启
  assert.match(script, /Start-Process -FilePath \$exe/);
  // 开头就要写 marker，主进程靠它确认脚本已跑起来
  assert.match(script, /payload-update start/);
});

test("增量包 URL 允许 .zip，但仍然只认白名单域名和 https", () => {
  assert.ok(validateUpdateUrl("https://aohuang888.com/x/payload.zip"));
  assert.ok(validateUpdateUrl("https://aohuang888.xyz/x/payload.zip"));
  // 域名不在白名单
  assert.equal(validateUpdateUrl("https://evil.com/payload.zip"), null);
  // 非 https
  assert.equal(validateUpdateUrl("http://aohuang888.com/payload.zip"), null);
  // 扩展名仍然受限
  assert.equal(validateUpdateUrl("https://aohuang888.com/payload.rar"), null);
});

// --- 更新后自动重启（2026-12-16）-------------------------------------------
//
// 负责人：「软件更新后不会自动启动，要手动启动一次」。
// 根因：NSIS 完成页的「运行」用 $launchLink 启动，而 createStartMenuShortcut=false
// 时 $launchLink 落回 $INSTDIR\AohuangShangpin.exe，且只传 --updated，不带
// --no-sandbox —— 这台机器 Electron 沙箱在原生初始化阶段就崩。
// 修法：installer.nsh 覆盖 FinishPage 的启动函数，参数与快捷方式一致。

test("整包装脚本会记录重启结果（起没起来能看出来）", () => {
  const script = installPowerShellScript({
    installerPath: "C:/updates/Setup.exe",
    restartPath: "D:/app/AohuangShangpin.exe",
    logPath: "C:/updates/install.log",
    appDir: "D:/app",
  });
  assert.match(script, /restart-check running=/);
  // 重启必须带 --no-sandbox（这台机器不带起不来）
  assert.match(script, /Start-Process -FilePath \$exe -ArgumentList '--no-sandbox'/);
});

test("增量包脚本也会记录重启结果", () => {
  const script = payloadInstallPowerShellScript({
    zipPath: "C:/updates/payload.zip",
    resourcesDir: "D:/app/resources",
    restartPath: "D:/app/AohuangShangpin.exe",
    logPath: "C:/updates/install.log",
  });
  assert.match(script, /restart-check running=/);
});

test("NSIS 完成页的「运行」必须带 --no-sandbox", async () => {
  const { readFile } = await import("node:fs/promises");
  const nsh = await readFile(new URL("../build/installer.nsh", import.meta.url), "utf-8");
  assert.match(nsh, /!macro customFinishPage/);
  assert.match(nsh, /MUI_FINISHPAGE_RUN_FUNCTION/);
  assert.match(nsh, /ExecShellAsUser[^\n]*--no-sandbox/);
});
