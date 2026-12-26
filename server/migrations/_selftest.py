from __future__ import annotations
import contextlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
SERVER_DIR = Path(__file__).resolve().parent.parent
def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(OSError, ValueError):
                reconfigure(encoding="utf-8")
def _business_tables(db_path: Path) -> list[str]:
    if not db_path.exists():
        return []
    with sqlite3.connect(db_path) as conn:
        return [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version' ORDER BY name")]
def _run(args: list[str], data_dir: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["AOHUANG_DATA_DIR"] = str(data_dir)
    env["AOHUANG_DATABASE_URL"] = ""
    env["PYTHONPATH"] = str(SERVER_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, *args], cwd=str(SERVER_DIR), env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
def _alembic(*args: str, data_dir: Path) -> subprocess.CompletedProcess:
    return _run(["-m", "alembic", *args], data_dir)
def _autogenerate_diff_count(data_dir: Path) -> int:
    versions_dir = SERVER_DIR / "migrations" / "versions"
    before = set(versions_dir.glob("*.py"))
    proc = _alembic("revision", "--autogenerate", "-m", "_selftest drift probe",
                    data_dir=data_dir)
    new_files = sorted(set(versions_dir.glob("*.py")) - before)
    try:
        if proc.returncode != 0:
            print(proc.stdout, proc.stderr, sep="\n", file=sys.stderr)
            raise SystemExit("autogenerate 失败")
        if not new_files:
            raise SystemExit("autogenerate 没有生成文件，无法判断漂移")
        text = new_files[0].read_text(encoding="utf-8")
        body = text.split("def upgrade() -> None:")[1].split("def downgrade()")[0]
        return len([line for line in body.splitlines()
                    if line.strip() and not line.strip().startswith("#")
                    and line.strip() != "pass"])
    finally:
        for path in new_files:
            path.unlink(missing_ok=True)
def _expected_tables() -> set[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SERVER_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    env["AOHUANG_DATA_DIR"] = tempfile.mkdtemp(prefix="aohuang-selftest-meta-")
    proc = subprocess.run(
        [sys.executable, "-c",
         "import models; from db.session import Base; "
         "print('\\n'.join(sorted(Base.metadata.tables)))"],
        cwd=str(SERVER_DIR), env=env, capture_output=True, text=True, encoding="utf-8",
    )
    if proc.returncode != 0:
        print(proc.stdout, proc.stderr, sep="\n", file=sys.stderr)
        raise SystemExit("读取 Base.metadata 失败")
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}
def main() -> int:
    _utf8_stdio()
    failures: list[str] = []
    expected = _expected_tables()
    print(f"[0] 模型里的表：{len(expected)} 张")
    fresh = Path(tempfile.mkdtemp(prefix="aohuang-selftest-fresh-"))
    proc = _alembic("upgrade", "head", data_dir=fresh)
    tables = set(_business_tables(fresh / "app.db"))
    print(f"[1] 空库 upgrade head：exit={proc.returncode} 业务表={len(tables)}")
    print("    " + " / ".join(sorted(tables)))
    if proc.returncode != 0:
        failures.append("空库 upgrade head 失败")
        print(proc.stdout, proc.stderr, sep="\n", file=sys.stderr)
    missing = expected - tables
    extra = tables - expected
    if missing:
        failures.append(f"迁移漏建：{sorted(missing)}")
    if extra:
        failures.append(f"迁移多建（模型里没有）：{sorted(extra)}")
    drift = _autogenerate_diff_count(fresh)
    print(f"[2] 迁移后再 autogenerate：upgrade() 操作条数={drift}（应为 0）")
    if drift != 0:
        failures.append(f"模型与迁移存在漂移：autogenerate 产出 {drift} 条操作")
    proc = _alembic("downgrade", "base", data_dir=fresh)
    remaining = _business_tables(fresh / "app.db")
    print(f"[3] downgrade base：exit={proc.returncode} 剩余业务表={len(remaining)}（应为 0）")
    if proc.returncode != 0:
        failures.append("downgrade base 失败")
        print(proc.stdout, proc.stderr, sep="\n", file=sys.stderr)
    if remaining:
        failures.append(f"downgrade base 未清空：{remaining}")
    legacy = Path(tempfile.mkdtemp(prefix="aohuang-selftest-legacy-"))
    proc = _run(["-c", "from db.session import init_db; init_db()"], legacy)
    legacy_tables = _business_tables(legacy / "app.db")
    print(f"[4a] 老库 create_all：exit={proc.returncode} 业务表={len(legacy_tables)}")
    if proc.returncode != 0:
        failures.append("老库 create_all 失败")
        print(proc.stdout, proc.stderr, sep="\n", file=sys.stderr)
    direct = _alembic("upgrade", "head", data_dir=legacy)
    print(f"[4b] 老库直接 upgrade head：exit={direct.returncode}"
          f"（预期非 0：表已存在）")
    if direct.returncode == 0:
        failures.append("老库直接 upgrade 竟然成功了，说明基线没建表？")
    stamp = _alembic("stamp", "head", data_dir=legacy)
    after_stamp = _alembic("upgrade", "head", data_dir=legacy)
    with sqlite3.connect(legacy / "app.db") as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchall()
    print(f"[4c] 老库 stamp head：exit={stamp.returncode}，"
          f"之后 upgrade head：exit={after_stamp.returncode}，版本表={version}")
    if stamp.returncode != 0 or after_stamp.returncode != 0:
        failures.append("老库 stamp 流程失败")
        print(stamp.stdout, stamp.stderr, sep="\n", file=sys.stderr)
    if not version:
        failures.append("stamp 后 alembic_version 为空")
    stamped_tables = set(_business_tables(legacy / "app.db"))
    if stamped_tables != expected:
        failures.append(
            f"stamp 后老库表集合与模型不一致："
            f"缺 {sorted(expected - stamped_tables)} / 多 {sorted(stamped_tables - expected)}")
    print()
    if failures:
        print("[结论] 自检未通过：", file=sys.stderr)
        for item in failures:
            print(f"  - {item}", file=sys.stderr)
        return 1
    print(f"[结论] 迁移链自检全部通过（{len(expected)} 表 / 无漂移 / downgrade 清空 / 老库 stamp）")
    for path in (fresh, legacy):
        shutil.rmtree(path, ignore_errors=True)
    return 0
if __name__ == "__main__":
    raise SystemExit(main())
