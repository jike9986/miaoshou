from __future__ import annotations
import sys
from logging.config import fileConfig
from pathlib import Path
from alembic import context
SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))
config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)
import models  # noqa: E402,F401  —— 副作用导入，不能删
from db.session import Base, engine  # noqa: E402
DB_URL = engine.url
target_metadata = Base.metadata
def _include_object(object_, name, type_, reflected, compare_to):  # noqa: ANN001, ARG001
    return not (type_ == "table" and name == "alembic_version")
def run_migrations_offline() -> None:
    context.configure(
        url=DB_URL,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=engine.dialect.name == "sqlite",
        compare_type=True,
        compare_server_default=True,
        include_object=_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()
def run_migrations_online() -> None:
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=connection.dialect.name == "sqlite",
            compare_type=True,
            compare_server_default=True,
            include_object=_include_object,
            include_schemas=False,
        )
        with context.begin_transaction():
            context.run_migrations()
if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
