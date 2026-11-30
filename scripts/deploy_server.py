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
    ("services/price_template.py",          "services/price_template.py"),
    ("services/sync_service.py",            "services/sync_service.py"),
    # 认领价格口径（负责人 2026-11-25）：
    #   · carrier_service   —— 微微上挑 + 抬到成本线
    #   · collect_box_service —— 认领时把 skuMap.price 重置成拿货价口径
    #   · product_service   —— purchase_range 不再回退到 price
    ("services/carrier_service.py",         "services/carrier_service.py"),
    ("services/collect_box_service.py",     "services/collect_box_service.py"),
    ("services/image_service.py",           "services/image_service.py"),
    ("services/image_store.py",             "services/image_store.py"),
    ("services/image_upload.py",            "services/image_upload.py"),
    ("services/image_review_service.py",    "services/image_review_service.py"),
    ("services/readback_check.py",          "services/readback_check.py"),
    ("services/pre_save_check.py",          "services/pre_save_check.py"),
    # 货源链接覆盖（2026-11-30 补）：认领时逐件改公共箱的 1688 链接，
    # 也是「规格值超 255 字符」脏数据的夹取点。它原来**不在清单里** ——
    # 改了也不会传到服务器，本地测通、线上跑旧代码，属于最难查的一类问题。
    ("services/source_link.py",             "services/source_link.py"),
    ("services/claim_job_service.py",        "services/claim_job_service.py"),
    ("services/warehouse_service.py",       "services/warehouse_service.py"),
    ("services/product_service.py",         "services/product_service.py"),
    ("api/sync.py",                         "api/sync.py"),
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

def read_password() -> str:
    lines = [l.strip() for l in PASSWORD_FILE.read_text(encoding="utf-8").splitlines() if l.strip()]
    return lines[-1]

def main():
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
