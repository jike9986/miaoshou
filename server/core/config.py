from __future__ import annotations
import contextlib
import logging
import os
import secrets
from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url
logger = logging.getLogger(__name__)
LEGACY_DATA_DIR_ENV = "TK_AUTOMATION_DATA_DIR"
DATA_DIR_ENV = "AOHUANG_DATA_DIR"
def _default_data_dir() -> Path:
    base = (os.environ.get(DATA_DIR_ENV) or "").strip()
    if base:
        return Path(base)
    legacy = (os.environ.get(LEGACY_DATA_DIR_ENV) or "").strip()
    if legacy:
        return Path(legacy)
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(local) / "aohuang-desktop"
_legacy_warned = False
def _warn_legacy_env() -> None:
    global _legacy_warned
    if _legacy_warned:
        return
    if (os.environ.get(DATA_DIR_ENV) or "").strip():
        return
    legacy = (os.environ.get(LEGACY_DATA_DIR_ENV) or "").strip()
    if not legacy:
        return
    _legacy_warned = True
    logger.warning(
        "检测到旧环境变量 %s：已改用 %s，当前仍兼容旧变量名。"
        "请把变量名改为 %s —— 数据目录仍然是 %s，数据不会丢。",
        LEGACY_DATA_DIR_ENV, DATA_DIR_ENV, DATA_DIR_ENV, legacy,
    )
class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AOHUANG_", env_file=".env", extra="ignore")
    data_dir: Path = _default_data_dir()
    database_url: str = ""
    api_port: int = 8812
    api_port_max: int = 8822
    miaoshou_base: str = "https://openapi-erp.91miaoshou.com"
    mcp_url: str = "https://j.erp.91miaoshou.com/mcp"
    image_proxy: str = ""
    image_endpoint: str = "https://image.codesonline.dev/v1/images/edits"
    image_task_endpoint: str = "https://image.codesonline.dev/v1/images/tasks"
    image_key: str = ""
    shared_mode: bool = False
    client_token: str = ""
    mail_host: str = ""
    mail_port: int = 587
    mail_username: str = ""
    mail_password: str = ""
    mail_from: str = ""
    mail_reply_to: str = ""
    mail_use_tls: bool = True
    mail_use_ssl: bool = False
    mail_timeout: float = 15.0
    bind_host: str = ""
    dev: bool = False
    request_timeout: float = 90.0
    max_body_bytes: int = 40 * 1024 * 1024
    deepseek_api_key: str = ""
    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"
    @property
    def sqlalchemy_url(self) -> URL:
        configured = self.database_url.strip()
        if not configured:
            return URL.create("sqlite", database=str(self.db_path))
        url = make_url(configured)
        if url.drivername in {"postgres", "postgresql"}:
            url = url.set(drivername="postgresql+psycopg")
        if url.get_backend_name() not in {"sqlite", "postgresql"}:
            raise ValueError("AOHUANG_DATABASE_URL must use SQLite or PostgreSQL")
        return url
    @property
    def images_dir(self) -> Path:
        return self.data_dir / "images"
    @property
    def image_results_dir(self) -> Path:
        return self.data_dir / "image-results"
    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"
    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"
    @property
    def secret_path(self) -> Path:
        return self.data_dir / "secret.key"
    @property
    def image_key_path(self) -> Path:
        return self.data_dir / "image-key.txt"
    def ensure_dirs(self) -> None:
        self._make(self.data_dir)
        self._make(self.images_dir)
        self._make(self.image_results_dir)
        self._make(self.logs_dir)
        _warn_legacy_env()
    @property
    def listen_host(self) -> str:
        explicit = (self.bind_host or "").strip()
        if explicit:
            return explicit
        return "0.0.0.0" if self.shared_mode else "127.0.0.1"
    @staticmethod
    def _make(path: Path) -> None:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except PermissionError as exc:
            raise RuntimeError(
                f"数据目录无法写入：{path}\n"
                f"原因：{exc}\n"
                "处理办法：把数据目录换到有写权限的位置（设置 AOHUANG_DATA_DIR 环境变量"
                "指向例如 D:\\aohuang-data），或给该目录授予当前用户写权限后重试。"
            ) from exc
        except OSError as exc:
            raise RuntimeError(
                f"数据目录创建失败：{path}\n原因：{exc}\n"
                "处理办法：检查磁盘空间、路径是否被同名文件占用，或改用 AOHUANG_DATA_DIR "
                "指向其它位置。"
            ) from exc
    def local_secret(self) -> str:
        self.ensure_dirs()
        if self.secret_path.is_file():
            value = self.secret_path.read_text(encoding="utf-8").strip()
            if value:
                return value
        value = secrets.token_urlsafe(32)
        self.secret_path.write_text(value, encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(self.secret_path, 0o600)
        return value
    def image_api_key(self) -> str:
        if self.image_key.strip():
            return self.image_key.strip()
        try:
            text = self.image_key_path.read_text(encoding="utf-8-sig").strip()
            if text:
                return text
        except OSError:
            pass
        return self._legacy_image_key()
    def legacy_image_key_dir(self) -> Path:
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local) / "tk-product-automation"
    def _legacy_image_key(self) -> str:
        base = self.legacy_image_key_dir()
        proxy = (self.image_proxy or "").strip()
        names = ("image-license.txt",) if proxy else ("codesonline-key.txt", "image-license.txt")
        for name in names:
            try:
                text = (base / name).read_text(encoding="utf-8-sig").strip()
            except OSError:
                continue
            if len(text) >= 8 and not any(ch.isspace() for ch in text):
                return text
        return ""
    def edits_endpoint(self) -> str:
        proxy = (self.image_proxy or "").strip().rstrip("/")
        if proxy:
            return f"{proxy}/v1/images/edits"
        return self.image_endpoint
    def image_key_origin(self) -> dict:
        key = self.image_api_key()
        mode = "proxy" if (self.image_proxy or "").strip() else "direct"
        if not key:
            return {"source": "", "path": "", "mode": ""}
        if self.image_key.strip() == key:
            return {"source": "环境变量 AOHUANG_IMAGE_KEY", "path": "", "mode": mode}
        if self._read_text(self.image_key_path) == key:
            return {"source": f"数据目录 {self.image_key_path.name}",
                    "path": str(self.image_key_path), "mode": mode}
        for name in ("image-license.txt", "codesonline-key.txt"):
            candidate = self.legacy_image_key_dir() / name
            if self._read_text(candidate) == key:
                return {"source": f"老版遗留文件 {name}", "path": str(candidate),
                        "mode": mode}
        return {"source": "未知来源", "path": "", "mode": mode}
    @staticmethod
    def _read_text(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8-sig").strip()
        except OSError:
            return ""
    def task_endpoint(self) -> str:
        proxy = (self.image_proxy or "").strip().rstrip("/")
        if proxy:
            return f"{proxy}/v1/images/tasks"
        return self.image_task_endpoint
@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_dirs()
    return settings
