from __future__ import annotations
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVER_DIR))
def table_signature(db_path: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    with sqlite3.connect(db_path) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version' ORDER BY name")]
        for table in tables:
            columns = {}
            for row in conn.execute(f'PRAGMA table_info("{table}")'):
                type_name = row[2].upper()
                default = row[4]
                if type_name == "BOOLEAN" and default is not None:
                    default = default.strip().strip("()")
                    if len(default) >= 2 and default[0] == default[-1] and default[0] in "'\"":
                        default = default[1:-1]
                columns[row[1]] = [type_name, bool(row[3]), default, bool(row[5])]
            indexes = set()
            for row in conn.execute(f'PRAGMA index_list("{table}")'):
                indexes.add(f"{row[1]}|unique={bool(row[2])}|origin={row[3]}")
            fks = set()
            for row in conn.execute(f'PRAGMA foreign_key_list("{table}")'):
                fks.add(f"{row[3]}->{row[2]}.{row[4]}|ondelete={row[6]}")
            out[table] = {
                "columns": columns,
                "indexes": sorted(indexes),
                "fks": sorted(fks),
            }
    return out
def _run_child(mode: str, workdir: Path) -> dict[str, dict]:
    env = dict(os.environ)
    env["AOHUANG_DATA_DIR"] = str(workdir)
    env["AOHUANG_DATABASE_URL"] = ""
    env["PYTHONPATH"] = str(SERVER_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--child", mode],
        cwd=str(SERVER_DIR), env=env, capture_output=True, text=True, encoding="utf-8",
    )
    if proc.returncode != 0:
        print(proc.stdout, proc.stderr, sep="\n", file=sys.stderr)
        raise SystemExit(f"子进程（{mode}）失败")
    return json.loads(proc.stdout)
def _child(mode: str) -> int:
    from core.config import get_settings
    settings = get_settings()
    if mode == "create-all":
        from db.session import init_db
        init_db()
    elif mode == "alembic":
        from alembic import command
        from alembic.config import Config
        ini = Config(str(SERVER_DIR / "alembic.ini"))
        ini.set_main_option("script_location", str(SERVER_DIR / "migrations"))
        command.upgrade(ini, "head")
    else:
        raise SystemExit(f"未知模式：{mode}")
    print(json.dumps(table_signature(settings.db_path), ensure_ascii=False))
    return 0
def main() -> int:
    workdirs = {
        mode: Path(tempfile.mkdtemp(prefix=f"aohuang-verify-{mode}-"))
        for mode in ("create-all", "alembic")
    }
    left = _run_child("create-all", workdirs["create-all"])
    right = _run_child("alembic", workdirs["alembic"])
    ok = True
    if set(left) != set(right):
        ok = False
        print(f"[表集合] create_all={len(left)} 迁移={len(right)}")
        print(f"  只在 create_all：{sorted(set(left) - set(right))}")
        print(f"  只在迁移：      {sorted(set(right) - set(left))}")
    for table in sorted(set(left) & set(right)):
        a, b = left[table], right[table]
        if set(a["columns"]) != set(b["columns"]):
            ok = False
            print(f"[{table}] 列集合不同")
            print(f"  只在 create_all：{sorted(set(a['columns']) - set(b['columns']))}")
            print(f"  只在迁移：      {sorted(set(b['columns']) - set(a['columns']))}")
        for col in sorted(set(a["columns"]) & set(b["columns"])):
            if a["columns"][col] != b["columns"][col]:
                ok = False
                print(f"[{table}.{col}] create_all={a['columns'][col]} 迁移={b['columns'][col]}")
        if a["indexes"] != b["indexes"]:
            ok = False
            print(f"[{table}] 索引不同")
            print(f"  只在 create_all：{sorted(set(a['indexes']) - set(b['indexes']))}")
            print(f"  只在迁移：      {sorted(set(b['indexes']) - set(a['indexes']))}")
        if a["fks"] != b["fks"]:
            ok = False
            print(f"[{table}] 外键不同")
            print(f"  只在 create_all：{sorted(set(a['fks']) - set(b['fks']))}")
            print(f"  只在迁移：      {sorted(set(b['fks']) - set(a['fks']))}")
    print()
    print(f"表数量：create_all={len(left)} / 迁移={len(right)}")
    print(f"索引数量：create_all={sum(len(v['indexes']) for v in left.values())} / "
          f"迁移={sum(len(v['indexes']) for v in right.values())}")
    print(f"外键数量：create_all={sum(len(v['fks']) for v in left.values())} / "
          f"迁移={sum(len(v['fks']) for v in right.values())}")
    if ok:
        print("[结论] 基线迁移与 create_all 完全等价"
              "（列类型 / 非空 / 默认值 / 主键 / 索引 / 外键）")
    else:
        print("[结论] 存在差异，见上方逐条输出", file=sys.stderr)
    return 0 if ok else 1
def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(OSError, ValueError):
                reconfigure(encoding="utf-8")
if __name__ == "__main__":
    _utf8_stdio()
    if "--child" in sys.argv:
        raise SystemExit(_child(sys.argv[sys.argv.index("--child") + 1]))
    raise SystemExit(main())
