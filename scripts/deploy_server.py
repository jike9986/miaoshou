"""Upload changed server files and restart the backend service."""
from pathlib import Path
import paramiko

HOST = "38.95.75.47"
USER = "root"
PASSWORD_FILE = Path(r"C:\Users\Administrator\Desktop\雨云.txt")
REMOTE_BASE = "/opt/miaoshou-listing-v2/server"
LOCAL_BASE = Path(r"D:\缓存文件夹\codex工作台\p006\miaoshou\server")

FILES = [
    ("services/automation_run_service.py", "services/automation_run_service.py"),
    ("services/color_service.py",          "services/color_service.py"),
    ("services/schedule_service.py",        "services/schedule_service.py"),
    ("services/setting_service.py",         "services/setting_service.py"),
    # 版本清单透传 payload（增量包）字段，2026-12-04
    ("services/system_service.py",          "services/system_service.py"),
    ("services/price_template.py",          "services/price_template.py"),
    ("services/sync_service.py",            "services/sync_service.py"),
    # 认领价格口径（负责人 2026-11-25）：
    #   · carrier_service   —— 微微上挑 + 抬到成本线
    #   · collect_box_service —— 认领时把 skuMap.price 重置成拿货价口径
    #   · product_service   —— purchase_range 不再回退到 price
    ("services/carrier_service.py",         "services/carrier_service.py"),
    ("services/collect_box_service.py",     "services/collect_box_service.py"),
    ("services/image_service.py",           "services/image_service.py"),
    # 派生展示字段（images / cover / detail_images）的唯一计算入口。
    # 列表页改为直接从 payload 现算，不再信任缓存列（2026-12-01）。
    ("services/product_fields.py",          "services/product_fields.py"),
    # OCR 子进程入口：python 当脚本拉起时 sys.path[0] 是 services/，
    # 曾经因此一直 "No module named 'services'"（2026-12-01 修）。
    # 这个文件不在清单里就会被守卫拦下来（正是它该做的事）。
    ("services/ocr_worker.py",              "services/ocr_worker.py"),
    ("services/ocr_runner.py",              "services/ocr_runner.py"),
    ("services/image_store.py",             "services/image_store.py"),
    ("services/image_upload.py",            "services/image_upload.py"),
    ("services/image_review_service.py",    "services/image_review_service.py"),
    ("services/readback_check.py",          "services/readback_check.py"),
    ("services/pre_save_check.py",          "services/pre_save_check.py"),
    # 图片合规闸门（2026-12-08）：详情图闸门 + 品牌/平台/绝对化词库。
    #
    # 这个文件一直没在清单里。这次改了「详情图 OCR 闸门」和「OCR 失败阻断」，
    # 不部署的话线上仍是旧逻辑 —— 症状是「本地拦住、线上照旧放过」，
    # 和 word_service 一样是清单守卫该抓的东西。守卫这次抓出来了。
    ("services/gate_service.py",             "services/gate_service.py"),
    # 认领断点续跑（2026-12-11）：batch_items 新增 carrier_id / carrier_stage。
    #
    # 不加进清单的后果：线上模型还是旧的定义，续跑时 `BatchItem` 没有
    # carrier_id 属性，读它会 AttributeError；更糟的是模型与库不一致看不出来，
    # 表现为「续跑永远从头建载体」，采集箱继续被空壳灌满。
    ("models/batch.py",                      "models/batch.py"),
    # 认领续跑的迁移（2026-12-11）：给 batch_items 加 carrier_id / carrier_stage。
    # 服务器上是真跑 alembic 的，不传这个文件 = 线上表缺列 = 续跑直接报错。
    ("migrations/versions/20261211_0001_carrier_resume.py",
     "migrations/versions/20261211_0001_carrier_resume.py"),
    # 上游客户端与货源链接（2026-12-01 补）。
    #
    # `services/miaoshou.py` 一直不在清单里 —— 它装着 Pacer 节流、熔断、
    # httpx 超时、签名这些最底层的改动，改了不传服务器 = 本地测通、线上跑
    # 旧代码。同一天为了 source_link.py 踩过一次，这里是第二次，一起补上。
    ("services/miaoshou.py",                "services/miaoshou.py"),
    ("services/account_service.py",         "services/account_service.py"),
    ("services/source_link.py",             "services/source_link.py"),
    ("services/claim_job_service.py",        "services/claim_job_service.py"),
    ("services/warehouse_service.py",       "services/warehouse_service.py"),
    ("services/product_service.py",         "services/product_service.py"),
    # 标题词库（2026-12-07）：跨境 / 区域风格词加进 SEED_WORDS。
    # 之前一直没在清单里 —— 改词库不部署，服务器上还是旧词表，
    # 表现是「本地改了没用、线上照样漏词」。清单守卫这次抓出来了。
    ("services/word_service.py",            "services/word_service.py"),
    ("api/sync.py",                         "api/sync.py"),
    # 妙手 MCP 通道（2026-12-23）：配密钥 / 看工具 / 调工具。
    # 新文件不在清单里 = 线上 import 不到 = /api/v1/mcp/* 直接 404。
    ("services/mcp_service.py",             "services/mcp_service.py"),
    ("api/mcp.py",                          "api/mcp.py"),
    # 采购页（2026-12-23）：采购单列表走 MCP。api/__init__.py 里挂了新路由，
    # 不传它线上就没有 /api/v1/purchase/* 这条路由（404）。
    ("api/purchase.py",                     "api/purchase.py"),
    # 统计日期标签（2026-12-25）：统计过的包裹打当天标签，避免跨天重复统计。
    ("services/purchase_stat_service.py",   "services/purchase_stat_service.py"),
    ("api/__init__.py",                     "api/__init__.py"),

    # 账号解绑端点（2026-12-01）：学员删自己绑定的妙手账号。
    # 原来只有 AdminDep 的 DELETE，学员 403；新加的 /binding 端点在 auth.py。
    ("api/auth.py",                         "api/auth.py"),
    # 任务台账接口。2026-12-04 改成 accountId 可选（跨账号列出任务），
    # 漏了它服务器会留着旧版接口，前端不传 accountId 直接 422。
    ("api/claim_jobs.py",                   "api/claim_jobs.py"),
    ("services/publish_service.py",         "services/publish_service.py"),
    ("services/group_service.py",           "services/group_service.py"),
    ("api/system.py",                       "api/system.py"),
    ("api/groups.py",                       "api/groups.py"),
    ("api/warehouse.py",                    "api/warehouse.py"),
    ("api/collect_box.py",                  "api/collect_box.py"),
    ("schemas/requests.py",                 "schemas/requests.py"),
    ("core/constants.py",                   "core/constants.py"),
    ("core/config.py",                      "core/config.py"),
    # 只改过 docstring，但让服务器与仓库一致，省得下次 diff 噪音。
    ("models/image_job.py",                 "models/image_job.py"),
    ("main.py",                             "main.py"),
]

# 2026-12-26 精简：剥注释/文档串动了 server 下每个 .py。上面这份增量清单只列了
# 历史上改过的文件，没列到的那些在服务器上仍是带注释的旧文本 —— 行为一样，但
# 仓库与线上成了两份代码，而且清单守卫会报「改了没列」（一屏 152 个文件）。
# 这里全量对齐：本地 server/ 下运行时会 import 到的 .py 一律补进清单。
# 测试 / 探针 / 运维脚本（tests、_meas、scripts）和本地配置不进，见 SKIP_FILES。
_PY_DEV_DIRS = {"tests", "_meas", "scripts", "__pycache__"}
_PY_LOCAL_ONLY = {"core/config_local.py"}
_LISTED = {remote for _local, remote in FILES}
for _p in sorted(LOCAL_BASE.rglob("*.py")):
    _rel = _p.relative_to(LOCAL_BASE).as_posix()
    if set(_rel.split("/")[:-1]) & _PY_DEV_DIRS or _rel in _PY_LOCAL_ONLY:
        continue
    if _rel not in _LISTED:
        FILES.append((_rel, _rel))
        _LISTED.add(_rel)

def read_password() -> str:
    lines = [l.strip() for l in PASSWORD_FILE.read_text(encoding="utf-8").splitlines() if l.strip()]
    return lines[-1]


# 本地有、但**故意不部署**的文件（测试、迁移脚本等）。
# 这个名单是「部署清单覆盖检查」的豁免项，加之前想清楚为什么。
SKIP_FILES = {
    "core/config_local.py",
}


def check_manifest_covers_sources() -> list[str]:
    """检查「最近改动过的 server/*.py」有没有被 FILES 清单漏掉。

    ## 为什么需要这道闸

    2026-11-30 和 2026-12-01 连续踩了两次同一个坑：

      · `services/source_link.py` 不在清单里 —— 夹取 255 字符的修复没上线
      · `services/miaoshou.py` 不在清单里 —— httpx 超时修复没上线

    两次症状一模一样：本地测试全绿、`deploy_server.py` 打印「完成」、
    线上跑的是旧代码。这是最难查的一类问题，所以部署前直接拦死。

    ## 只查「改过的」，不是「全部」

    服务器上本来就不是每个本地文件都有（migrations/api/models 那些是
    随镜像走的，或者压根没在服务器上跑）。逐文件比对会报出 154 个噪音，
    真正该拦的是「这次改了但忘了加清单」。

    判据：`git status --porcelain` + `git diff --name-only HEAD~1`
    交出的、`server/` 下改动过的 `.py`，减去已列进 FILES 的。
    """
    import subprocess

    listed = {local_rel.replace("\\", "/")
              for local_rel, _ in FILES} | SKIP_FILES
    try:
        out = subprocess.run(
            ["git", "status", "--porcelain", "--", "server"],
            cwd=str(LOCAL_BASE.parent), capture_output=True, text=True,
            timeout=20).stdout
        # 也看最近一次提交改了什么（部署通常在 commit 之后跑）
        out += subprocess.run(
            ["git", "diff", "--name-only", "HEAD~1", "--", "server"],
            cwd=str(LOCAL_BASE.parent), capture_output=True, text=True,
            timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return []  # 拿不到 git 信息就不拦（别把部署卡死）

    changed: list[str] = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        # porcelain 格式："M  server/services/x.py"；diff 格式：纯路径
        path = line.split(maxsplit=1)[-1] if "\t" not in line else line
        path = path.replace("\\", "/")
        if not path.startswith("server/") or not path.endswith(".py"):
            continue
        rel = path[len("server/"):]
        # 测试与本地工具不上服务器
        if rel.startswith(("tests/", "scripts/", "_meas/")):
            continue
        changed.append(rel)

    return sorted({p for p in changed if p not in listed})


def main():
    # 部署前先查清单完整性：漏文件比漏测试严重得多（静默生效失败）。
    missing = check_manifest_covers_sources()
    if missing:
        print("！FILES 清单遗漏了这些源文件，部署会把旧代码留在服务器上：")
        for rel in missing:
            print(f"    {rel}")
        raise SystemExit(
            "请把它们加进 FILES（或加进 SKIP_FILES 并说明原因）后重跑。")

    pw = read_password()
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    print(f"Connecting to {HOST}...")
    c.connect(HOST, 22, USER, pw, timeout=30, allow_agent=False, look_for_keys=False)
    print("Connected.")

    sftp = c.open_sftp()
    for local_rel, remote_rel in FILES:
        local_path = LOCAL_BASE / local_rel
        if not local_path.is_file():
            # 清单写错文件名时这里会静默跳过，服务器跑旧代码而本地「部署成功」。
            raise SystemExit(f"清单里的文件不存在：{local_path}")
        remote_path = f"{REMOTE_BASE}/{remote_rel}"
        print(f"  uploading {local_rel} -> {remote_path}")
        sftp.put(str(local_path), remote_path)
        print(f"  OK")

    # 落盘校验：上传后比对大小，抓「改了没传上去」这类静默失败。
    #
    # 2026-11-30 就踩过：services/source_link.py 根本不在 FILES 里，
    # 本地改完、跑部署脚本显示成功、线上还是旧代码 —— 症状是「本地测通了
    # 线上没效果」，一天里最难查的那类问题。
    mismatch = []
    for local_rel, remote_rel in FILES:
        local_size = (LOCAL_BASE / local_rel).stat().st_size
        try:
            remote_size = sftp.stat(f"{REMOTE_BASE}/{remote_rel}").st_size
        except OSError as exc:
            mismatch.append(f"{remote_rel}: 读取失败 {exc}")
            continue
        if local_size != remote_size:
            mismatch.append(
                f"{remote_rel}: 本地 {local_size} ≠ 服务器 {remote_size}")
    if mismatch:
        sftp.close()
        c.close()
        raise SystemExit("上传后大小不一致，已在重启前中止：\n  "
                         + "\n  ".join(mismatch))
    print(f"  全部 {len(FILES)} 个文件大小一致")
    sftp.close()

    print("Restarting service...")
    _, stdout, stderr = c.exec_command("systemctl restart aohuang-listing-v2", timeout=30)
    out = stdout.read().decode().strip()
    err = stderr.read().decode().strip()
    if out:
        print("stdout:", out)
    if err:
        print("stderr:", err)

    # Verify service is running
    _, stdout, _ = c.exec_command("systemctl is-active aohuang-listing-v2", timeout=10)
    status = stdout.read().decode().strip()
    print(f"Service status: {status}")

    c.close()
    print("Done.")

if __name__ == "__main__":
    main()
