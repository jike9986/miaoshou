/**
 * 增量包覆盖安装的真实验证（2026-12-04）。
 *
 * 为什么单独一个脚本、而不是塞进 `pnpm test`：
 * 它要**真的调 PowerShell**、真的解压、真的改文件 —— 这是端到端行为，
 * 不是纯函数。放进单测会让 `pnpm test` 变慢且依赖 Windows 环境。
 * 但每次动到 `payloadInstallPowerShellScript()` 都必须先跑它。
 *
 * 用法：
 *     node scripts/verify_payload_swap.mjs
 *
 * 验证两件事（都是「错了会让用户软件打不开」的路径）：
 *
 * 1. **镜像语义**：旧版本有、新版本没有的文件，覆盖后必须消失。
 *    覆盖 ≠ 镜像：`Expand-Archive -Force` 只覆盖同名文件，不删多余的。
 *    我们靠「先把整个 web 目录移到备份位」再解压来拿到镜像语义，
 *    这条如果退化成原地覆盖，用户磁盘上会一直堆积历史 hash 的 js。
 *
 * 2. **失败回滚**：损坏的包必须让旧版本原样恢复。
 *    没有回滚的话，解压失败 = 新旧都没有 = 软件打不开，比更新慢严重得多。
 */
import { execFileSync } from "node:child_process";
import { mkdirSync, rmSync, writeFileSync, readFileSync, existsSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const require = createRequire(import.meta.url);
const here = path.dirname(fileURLToPath(import.meta.url));
const repo = path.resolve(here, "..");
const work = path.join(process.env.TEMP || repo, "payload-swap-verify");

function psQuote(value) {
  return `'${String(value).replace(/'/g, "''")}'`;
}

/** 取出真实的安装脚本，去掉「等待退出」和「重启」两步（验证环境没有真 exe）。 */
async function buildScript() {
  // Windows 上 ESM 只接受 file:// URL，绝对路径直接 import 会报
  // ERR_UNSUPPORTED_ESM_URL_SCHEME（D: 被当成协议名）。
  const moduleUrl = pathToFileURL(
    path.join(repo, "app/src/updateDownload.ts"),
  ).href;
  const { payloadInstallPowerShellScript } = await import(moduleUrl);
  const raw = payloadInstallPowerShellScript({
    zipPath: path.join(work, "payload.zip"),
    resourcesDir: path.join(work, "resources"),
    restartPath: path.join(work, "fake.exe"),
    logPath: path.join(work, "install.log"),
  });
  const stripped = raw
    .replace(/Start-Sleep -Milliseconds \d+; /, "")
    .replace(/Start-Process -FilePath \$exe[^;]*; /, "")
    .replace("Log 'restarted'", "");
  // 脚本不能放进 `work`：`seedOldVersion()` 每个场景都会清空那个目录。
  const file = path.join(path.dirname(work), "payload-swap-verify.ps1");
  writeFileSync(file, stripped, "utf8");
  return file;
}

function runPowerShell(script) {
  try {
    execFileSync("powershell.exe",
      ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script],
      { stdio: "pipe", timeout: 60000 });
    return 0;
  } catch (error) {
    return error.status ?? 1;
  }
}

/** 造一个「旧版本」目录：含一个新版里会消失的陈旧文件。 */
function seedOldVersion() {
  rmSync(work, { recursive: true, force: true });
  const res = path.join(work, "resources");
  mkdirSync(path.join(res, "web", "assets"), { recursive: true });
  writeFileSync(path.join(res, "app.asar"), "OLD-ASAR");
  writeFileSync(path.join(res, "web", "index.html"), "OLD-HTML");
  writeFileSync(path.join(res, "web", "assets", "index-OLDHASH.js"), "OLD-JS");
  writeFileSync(path.join(res, "web", "assets", "stale-removed.js"), "STALE");
  writeFileSync(path.join(work, "install.log"), "");
  return res;
}

/** 用 python 的 zipfile 造包：node 侧没有现成的 zip 写库。 */
function makeZip(entries) {
  const script = [
    "import zipfile, sys",
    `z = zipfile.ZipFile(${JSON.stringify(path.join(work, "payload.zip"))}, "w")`,
    ...entries.map(([name, body]) => `z.writestr(${JSON.stringify(name)}, ${JSON.stringify(body)})`),
    "z.close()",
  ].join("\n");
  execFileSync("python", ["-X", "utf8", "-c", script], { stdio: "pipe" });
}

function makeCorruptZip() {
  writeFileSync(path.join(work, "payload.zip"), Buffer.from("PK\x03\x04CORRUPT".repeat(20)));
}

function assert(condition, message) {
  if (!condition) {
    console.error(`✖ ${message}`);
    process.exitCode = 1;
    return false;
  }
  console.log(`✔ ${message}`);
  return true;
}

const script = await buildScript();

// --- 场景 1：正常覆盖，旧文件必须消失 -------------------------------------
{
  const res = seedOldVersion();
  makeZip([
    ["app.asar", "NEW-ASAR"],
    ["web/index.html", "NEW-HTML"],
    ["web/assets/index-NEWHASH.js", "NEW-JS"],
  ]);
  const code = runPowerShell(script);
  assert(code === 0, "正常覆盖：脚本退出码为 0");
  assert(readFileSync(path.join(res, "app.asar"), "utf8") === "NEW-ASAR",
    "正常覆盖：app.asar 已换成新版");
  assert(!existsSync(path.join(res, "web", "assets", "stale-removed.js")),
    "正常覆盖：新版里没有的陈旧文件被删掉（镜像语义）");
  assert(!existsSync(path.join(res, "web", "assets", "index-OLDHASH.js")),
    "正常覆盖：旧版本 hash 文件被删掉");
  assert(existsSync(path.join(res, "web", "assets", "index-NEWHASH.js")),
    "正常覆盖：新版文件已就位");
  assert(!existsSync(path.join(res, "app.asar.bak"))
    && !existsSync(path.join(res, "web.bak")),
    "正常覆盖：备份已清理");
}

// --- 场景 2：损坏的包必须回滚 ----------------------------------------------
{
  const res = seedOldVersion();
  makeCorruptZip();
  const code = runPowerShell(script);
  assert(code !== 0, "损坏包：脚本以非 0 退出（上层能感知失败）");
  assert(readFileSync(path.join(res, "app.asar"), "utf8") === "OLD-ASAR",
    "损坏包：app.asar 已回滚为旧版");
  assert(existsSync(path.join(res, "web", "assets", "index-OLDHASH.js")),
    "损坏包：旧 web 资源已回滚");
  assert(readFileSync(path.join(res, "web", "index.html"), "utf8") === "OLD-HTML",
    "损坏包：index.html 已回滚");
  const log = readFileSync(path.join(work, "install.log"), "utf8");
  assert(log.includes("rollback done"), "损坏包：日志记下了 rollback done");
}

rmSync(work, { recursive: true, force: true });
if (process.exitCode) {
  console.error("\n增量包覆盖安装验证未通过");
} else {
  console.log("\n增量包覆盖安装验证通过（镜像语义 + 失败回滚）");
}
