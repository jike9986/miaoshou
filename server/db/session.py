from __future__ import annotations
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from core.config import get_settings
class Base(DeclarativeBase):
    pass
_settings = get_settings()
BUSY_TIMEOUT_SECONDS = 15.0
def _sqlite_pragmas(dbapi_connection, _record) -> None:  # noqa: ANN001
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute(f"PRAGMA busy_timeout={int(BUSY_TIMEOUT_SECONDS * 1000)}")
    cursor.close()
def _engine_options(url: URL) -> dict[str, object]:
    options: dict[str, object] = {"future": True}
    if url.get_backend_name() == "sqlite":
        options["connect_args"] = {
            "check_same_thread": False,
            "timeout": BUSY_TIMEOUT_SECONDS,
        }
        return options
    options.update({
        "pool_size": 20,
        "max_overflow": 30,
        "pool_pre_ping": True,
        "pool_recycle": 1800,
    })
    return options
def _create_engine(url: URL) -> Engine:
    options = _engine_options(url)
    database_engine = create_engine(url, **options)
    if database_engine.dialect.name == "sqlite":
        event.listen(database_engine, "connect", _sqlite_pragmas)
    return database_engine
engine = _create_engine(_settings.sqlalchemy_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
@contextmanager
def session_scope() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
def _add_missing_columns() -> None:
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    with engine.begin() as connection:
        for table in Base.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue
            have = {column["name"] for column in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in have:
                    continue
                ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" '
                try:
                    ddl += column.type.compile(dialect=engine.dialect)
                except Exception:  # noqa: BLE001 - 罕见类型退回 TEXT
                    ddl = (f'ALTER TABLE "{table.name}" ADD COLUMN '
                           f'"{column.name}" TEXT')
                default = column.default
                if default is not None and getattr(default, "is_scalar", False):
                    value = default.arg
                    if isinstance(value, bool):
                        ddl += f" DEFAULT {1 if value else 0}"
                    elif isinstance(value, (int, float)):
                        ddl += f" DEFAULT {value}"
                    elif isinstance(value, str):
                        escaped = value.replace("'", "''")
                        ddl += f" DEFAULT '{escaped}'"
                connection.execute(text(ddl))
def _ensure_sqlite_account_app_key_index() -> None:
    from sqlalchemy import text
    with engine.begin() as connection:
        duplicates = connection.execute(text(
            "SELECT group_concat(id, ',') FROM accounts "
            "WHERE app_key IS NOT NULL AND app_key <> '' "
            "GROUP BY app_key HAVING COUNT(*) > 1 ORDER BY MIN(id)"
        )).scalars().all()
        if duplicates:
            details = "; ".join(
                f"accounts.id=[{','.join(str(int(value)) for value in ids.split(','))}]"
                for ids in duplicates
            )
            raise RuntimeError(
                "无法升级：accounts 中存在重复的非空妙手 AppKey，未修改数据。"
                "请人工核对并处理以下账号后重试；应用不会自动合并或删除凭据："
                f" {details}"
            )
        connection.execute(text(
            'CREATE UNIQUE INDEX IF NOT EXISTS "uq_accounts_app_key_nonempty" '
            'ON "accounts" ("app_key") WHERE "app_key" <> ""'
        ))
def _ensure_sqlite_schedule_ownership_indexes() -> None:
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    indexes = (
        ("schedules", "ix_schedules_owner_created",
         "owner_operator_id, created_at"),
        ("schedule_logs", "ix_schedule_logs_owner_at",
         "owner_operator_id, at"),
    )
    with engine.begin() as connection:
        for table, index, columns in indexes:
            if table not in tables:
                continue
            names = {column["name"] for column in inspector.get_columns(table)}
            expected = {part.strip() for part in columns.split(",")}
            if expected.issubset(names):
                connection.execute(text(
                    f'CREATE INDEX IF NOT EXISTS "{index}" ON "{table}" ({columns})'
                ))
def _ensure_sqlite_publish_log_ownership() -> None:
    from sqlalchemy import inspect, text
    from sqlalchemy.schema import CreateTable
    inspector = inspect(engine)
    if "publish_logs" not in inspector.get_table_names():
        return
    from models.publish_log import PublishLog
    model_table = PublishLog.__table__
    existing_columns = {column["name"] for column in inspector.get_columns("publish_logs")}
    model_columns = {column.name for column in model_table.columns}
    unknown_columns = existing_columns - model_columns
    if unknown_columns:
        raise RuntimeError(
            "无法升级 publish_logs：存在当前版本不认识的列，未修改数据："
            + ", ".join(sorted(unknown_columns))
        )
    old_key = {"account_id", "detail_id", "shop_id"}
    has_legacy_key = any(
        set(constraint.get("column_names") or []) == old_key
        for constraint in inspector.get_unique_constraints("publish_logs")
    )
    if has_legacy_key:
        temporary = model_table.to_metadata(
            Base.metadata, name="publish_logs_owner_upgrade")
        column_names = [column.name for column in model_table.columns
                        if column.name in existing_columns]
        quoted = ", ".join(f'"{name}"' for name in column_names)
        try:
            with engine.begin() as connection:
                connection.execute(CreateTable(temporary))
                connection.execute(text(
                    f'INSERT INTO "publish_logs_owner_upgrade" ({quoted}) '
                    f'SELECT {quoted} FROM "publish_logs"'
                ))
                connection.execute(text('DROP TABLE "publish_logs"'))
                connection.execute(text(
                    'ALTER TABLE "publish_logs_owner_upgrade" RENAME TO "publish_logs"'
                ))
        finally:
            Base.metadata.remove(temporary)
    with engine.begin() as connection:
        for index in model_table.indexes:
            index.create(connection, checkfirst=True)
def _ensure_sqlite_multi_account_bindings() -> None:
    from sqlalchemy import inspect, text
    from sqlalchemy.schema import CreateTable
    inspector = inspect(engine)
    if "account_bindings" not in inspector.get_table_names():
        return
    has_single_owner_constraint = any(
        set(constraint.get("column_names") or []) == {"operator_id"}
        for constraint in inspector.get_unique_constraints("account_bindings")
    ) or any(
        index.get("unique") and set(index.get("column_names") or []) == {"operator_id"}
        for index in inspector.get_indexes("account_bindings")
    )
    if not has_single_owner_constraint:
        return
    from models.account_binding import AccountBinding
    model_table = AccountBinding.__table__
    existing_columns = {column["name"] for column in inspector.get_columns("account_bindings")}
    model_columns = {column.name for column in model_table.columns}
    unknown_columns = existing_columns - model_columns
    if unknown_columns:
        raise RuntimeError(
            "无法升级 account_bindings：存在当前版本不认识的列，未修改数据："
            + ", ".join(sorted(unknown_columns))
        )
    with engine.connect() as connection:
        unique_names = {
            str(index["name"]) for index in inspector.get_indexes("account_bindings")
            if index.get("unique") and set(index.get("column_names") or []) == {"operator_id"}
        }
        preserved_indexes = [
            str(row[1]) for row in connection.exec_driver_sql(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type='index' AND tbl_name='account_bindings' AND sql IS NOT NULL"
            ).all() if row[0] not in unique_names and row[1]
        ]
        preserved_triggers = [
            str(row[0]) for row in connection.execute(text(
                "SELECT sql FROM sqlite_master "
                "WHERE type='trigger' AND tbl_name='account_bindings' AND sql IS NOT NULL"
            )).all() if row[0]
        ]
        foreign_keys_before = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
    temporary = model_table.to_metadata(Base.metadata, name="account_bindings_multi_upgrade")
    columns = [column.name for column in model_table.columns if column.name in existing_columns]
    quoted = ", ".join(f'"{name}"' for name in columns)
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            connection.commit()
            try:
                with connection.begin():
                    connection.execute(CreateTable(temporary))
                    connection.execute(text(
                        f'INSERT INTO "account_bindings_multi_upgrade" ({quoted}) '
                        f'SELECT {quoted} FROM "account_bindings"'
                    ))
                    connection.execute(text('DROP TABLE "account_bindings"'))
                    connection.execute(text(
                        'ALTER TABLE "account_bindings_multi_upgrade" '
                        'RENAME TO "account_bindings"'
                    ))
                    for ddl in preserved_indexes + preserved_triggers:
                        connection.exec_driver_sql(ddl)
                    for index in model_table.indexes:
                        index.create(connection, checkfirst=True)
                    foreign_keys_after = connection.exec_driver_sql(
                        "PRAGMA foreign_key_check"
                    ).all()
                    if foreign_keys_after != foreign_keys_before:
                        raise RuntimeError(
                            "无法升级 account_bindings：重建会改变现有外键关系，已回滚"
                        )
            finally:
                connection.exec_driver_sql("PRAGMA foreign_keys=ON")
                connection.commit()
    finally:
        Base.metadata.remove(temporary)
def _ensure_sqlite_product_key_scope() -> None:
    from sqlalchemy import inspect, text
    from sqlalchemy.schema import CreateTable
    inspector = inspect(engine)
    if "products" not in inspector.get_table_names():
        return
    from models.product import Product
    model_table = Product.__table__
    existing_columns = {column["name"] for column in inspector.get_columns("products")}
    model_columns = {column.name for column in model_table.columns}
    unknown_columns = existing_columns - model_columns
    if unknown_columns:
        raise RuntimeError(
            "无法升级 products：存在当前版本不认识的列，未修改数据："
            + ", ".join(sorted(unknown_columns))
        )
    global_key_constraint = any(
        set(constraint.get("column_names") or []) == {"warehouse_key"}
        for constraint in inspector.get_unique_constraints("products")
    )
    global_key_index = any(
        index.get("unique")
        and set(index.get("column_names") or []) == {"warehouse_key"}
        for index in inspector.get_indexes("products")
    )
    if not global_key_constraint and not global_key_index:
        return
    with engine.connect() as connection:
        unique_index_names = {
            str(row[1])
            for row in connection.exec_driver_sql(
                'PRAGMA index_list("products")').all()
            if bool(row[2])
        }
        preserved_indexes: list[str] = []
        preserved_index_names: set[str] = set()
        for name, ddl in connection.execute(text(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='index' AND tbl_name='products' AND sql IS NOT NULL"
        )).all():
            index_name = str(name)
            if index_name in unique_index_names:
                escaped = index_name.replace('"', '""')
                columns = [row[2] for row in connection.exec_driver_sql(
                    f'PRAGMA index_info("{escaped}")').all()]
                if columns == ["warehouse_key"]:
                    continue
            if ddl:
                preserved_indexes.append(str(ddl))
                preserved_index_names.add(index_name)
        preserved_triggers = [
            str(row[0]) for row in connection.execute(text(
                "SELECT sql FROM sqlite_master "
                "WHERE type='trigger' AND tbl_name='products' AND sql IS NOT NULL"
            )).all() if row[0]
        ]
        foreign_keys_before = connection.exec_driver_sql(
            'PRAGMA foreign_key_check').all()
    temporary = model_table.to_metadata(
        Base.metadata, name="products_key_scope_upgrade")
    column_names = [column.name for column in model_table.columns
                    if column.name in existing_columns]
    quoted = ", ".join(f'"{name}"' for name in column_names)
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            connection.commit()
            try:
                with connection.begin():
                    connection.execute(CreateTable(temporary))
                    connection.execute(text(
                        f'INSERT INTO "products_key_scope_upgrade" ({quoted}) '
                        f'SELECT {quoted} FROM "products"'
                    ))
                    connection.execute(text('DROP TABLE "products"'))
                    connection.execute(text(
                        'ALTER TABLE "products_key_scope_upgrade" RENAME TO "products"'
                    ))
                    for ddl in preserved_indexes:
                        connection.exec_driver_sql(ddl)
                    for ddl in preserved_triggers:
                        connection.exec_driver_sql(ddl)
                    for index in model_table.indexes:
                        if index.name not in preserved_index_names:
                            index.create(connection, checkfirst=True)
                    foreign_keys_after = connection.exec_driver_sql(
                        'PRAGMA foreign_key_check').all()
                    if foreign_keys_after != foreign_keys_before:
                        raise RuntimeError(
                            "无法升级 products：重建会改变现有外键关系，已回滚"
                        )
            finally:
                connection.exec_driver_sql("PRAGMA foreign_keys=ON")
                connection.commit()
    finally:
        Base.metadata.remove(temporary)
def _assert_sqlite_operator_emails_unique() -> None:
    from sqlalchemy import inspect, text
    try:
        inspector = inspect(engine)
    except Exception:  # pragma: no cover - test doubles / unavailable engine
        return
    if "operators" not in inspector.get_table_names():
        return
    operator_columns = {column["name"] for column in inspector.get_columns("operators")}
    if "email" not in operator_columns:
        return
    with engine.connect() as connection:
        duplicates = connection.execute(text(
            "SELECT group_concat(id, ',') FROM operators "
            "WHERE email IS NOT NULL AND trim(email) <> '' "
            "GROUP BY lower(trim(email)) HAVING COUNT(*) > 1 ORDER BY MIN(id)"
        )).scalars().all()
    if duplicates:
        ids = "; ".join(
            f"operators.id=[{','.join(str(int(value)) for value in group.split(','))}]"
            for group in duplicates
        )
        raise RuntimeError(
            "无法升级：operators 中存在重复的邮箱（忽略大小写与首尾空格后）。"
            "为避免错误登录或找回密码，应用没有修改数据；请人工核对以下账号 ID 后重试："
            f" {ids}"
        )
def _ensure_sqlite_operator_email_index() -> None:
    from sqlalchemy import inspect, text
    try:
        if "operators" not in inspect(engine).get_table_names():
            return
    except Exception:  # pragma: no cover - test doubles / unavailable engine
        return
    _assert_sqlite_operator_emails_unique()
    with engine.begin() as connection:
        connection.execute(text(
            'CREATE UNIQUE INDEX IF NOT EXISTS "uq_operators_email_normalized" '
            'ON "operators" (lower(trim(email))) '
            'WHERE email IS NOT NULL AND trim(email) <> \'\''
        ))
def _ensure_sqlite_operator_username_index() -> None:
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    if "operators" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("operators")}
    if "username" not in columns:
        return
    for index in inspector.get_indexes("operators"):
        if index.get("unique") and index.get("column_names") == ["username"]:
            return
    for constraint in inspector.get_unique_constraints("operators"):
        if constraint.get("column_names") == ["username"]:
            return
    with engine.connect() as connection:
        duplicates = connection.execute(text(
            "SELECT group_concat(id, ',') FROM operators "
            "WHERE username IS NOT NULL "
            "GROUP BY username HAVING COUNT(*) > 1 ORDER BY MIN(id)"
        )).scalars().all()
    if duplicates:
        details = "; ".join(
            f"operators.id=[{','.join(str(int(value)) for value in ids.split(','))}]"
            for ids in duplicates
        )
        raise RuntimeError(
            "无法升级：operators 中存在重复用户名，未修改账号数据。"
            "请人工核对以下账号 ID 后重试： " + details
        )
    with engine.begin() as connection:
        connection.execute(text(
            'CREATE UNIQUE INDEX IF NOT EXISTS "uq_operators_username" '
            'ON "operators" ("username")'
        ))
def _backfill_sqlite_account_bindings() -> None:
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "accounts" not in tables or "account_bindings" not in tables:
        return
    account_columns = {column["name"] for column in inspector.get_columns("accounts")}
    if "owner_operator_id" not in account_columns:
        return
    has_legacy_fallback_marker = "legacy_owner_fallback_disabled" in account_columns
    legacy_filter = (
        "AND COALESCE(a.legacy_owner_fallback_disabled, 0) = 0"
        if has_legacy_fallback_marker else ""
    )
    with engine.begin() as connection:
        connection.execute(text(
            f"""
            INSERT INTO account_bindings
                (account_id, operator_id, bound_by_operator_id, bound_at)
            SELECT a.id, a.owner_operator_id, a.bound_by_operator_id,
                   COALESCE(a.bound_at, 0.0)
            FROM accounts AS a
            WHERE a.owner_operator_id IS NOT NULL
              {legacy_filter}
            ON CONFLICT(account_id, operator_id) DO NOTHING
            """
        ))
        if has_legacy_fallback_marker:
            connection.execute(text(
                """
                UPDATE accounts
                SET legacy_owner_fallback_disabled = 1
                WHERE owner_operator_id IS NOT NULL
                  AND EXISTS (
                      SELECT 1
                      FROM account_bindings AS binding
                      WHERE binding.account_id = accounts.id
                        AND binding.operator_id = accounts.owner_operator_id
                  )
                """
            ))
def init_db() -> None:
    import importlib
    if engine.dialect.name == "postgresql":
        from services.crypto import validate_server_key
        validate_server_key()
        _assert_postgresql_schema_current()
        _seed_settings()
        return
    importlib.import_module("models")
    _assert_sqlite_operator_emails_unique()
    Base.metadata.create_all(engine)
    _add_missing_columns()
    _ensure_sqlite_operator_username_index()
    _ensure_sqlite_operator_email_index()
    _ensure_sqlite_schedule_ownership_indexes()
    _ensure_sqlite_product_key_scope()
    _ensure_sqlite_publish_log_ownership()
    _ensure_sqlite_multi_account_bindings()
    _backfill_sqlite_account_bindings()
    _ensure_sqlite_account_app_key_index()
    _seed_settings()
def _assert_postgresql_schema_current() -> None:
    from alembic.config import Config
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    config = Config()
    config.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    expected = set(ScriptDirectory.from_config(config).get_heads())
    try:
        with engine.connect() as connection:
            current = set(MigrationContext.configure(connection).get_current_heads())
    except Exception as exc:  # noqa: BLE001 - do not expose the configured DSN
        raise RuntimeError(
            f"PostgreSQL startup check could not connect/read migration state "
            f"({type(exc).__name__})") from None
    if current != expected:
        current_text = ", ".join(sorted(current)) or "none"
        expected_text = ", ".join(sorted(expected)) or "none"
        raise RuntimeError(
            "PostgreSQL schema is not at this application's Alembic head; "
            f"current={current_text}, expected={expected_text}. "
            "Run the reviewed database migration command before starting the app.")
def _seed_settings() -> None:
    from models.setting import DEFAULT_SETTINGS, Setting
    with session_scope() as db:
        existing = {row.key for row in db.query(Setting).all()}
        for key, value in DEFAULT_SETTINGS.items():
            if key in existing:
                continue
            db.add(Setting(key=key, value=value))
        _fix_workflow_defaults(db)
        db.commit()
def _fix_workflow_defaults(db) -> None:
    from models.setting import WORKFLOW_DEFAULTS_KEY, Setting
    row = db.query(Setting).filter(Setting.key == WORKFLOW_DEFAULTS_KEY).one_or_none()
    if row is None or not isinstance(row.value, dict):
        return
    value = dict(row.value)
    changed = False
    if value.get("weightIncrement") in (0.01, "0.01", None):
        value["weightIncrement"] = 0.1
        changed = True
    dimensions = value.get("packageDimensions")
    if not isinstance(dimensions, dict) or set(dimensions) == {"length", "width", "height"}:
        value["packageDimensions"] = {
            "packageLength": 30, "packageWidth": 20, "packageHeight": 10}
        changed = True
    if value.get("sizeChartUrl") == "":
        from models.setting import DEFAULT_SETTINGS
        value["sizeChartUrl"] = DEFAULT_SETTINGS[WORKFLOW_DEFAULTS_KEY]["sizeChartUrl"]
        changed = True
    if changed:
        row.value = value
