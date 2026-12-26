from __future__ import annotations
import os
import socket
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from sqlalchemy import text
from sqlalchemy.orm import Session
from core.config import get_settings
from core.constants import APP_VERSION
from db.session import engine
SHARED_MODE_KEY = "server.sharedMode"
CLIENT_WINDOW_SECONDS = 300.0
WRITE_PROBE_TTL = 30.0
_LOOPBACK_PREFIXES = ("127.",)
_LINK_LOCAL_PREFIXES = ("169.254.",)
_UNUSABLE = {"0.0.0.0", "255.255.255.255", ""}
_clients_lock = threading.Lock()
_clients: dict[str, dict[str, Any]] = {}
_write_probe_lock = threading.Lock()
_write_probe_cache: dict[str, Any] = {"at": 0.0, "writable": True, "busy": False,
                                     "error": "", "path": ""}
def _is_usable_ipv4(address: str) -> bool:
    text_value = str(address or "").strip()
    if text_value in _UNUSABLE:
        return False
    parts = text_value.split(".")
    if len(parts) != 4:
        return False
    try:
        octets = [int(part) for part in parts]
    except ValueError:
        return False
    if any(octet < 0 or octet > 255 for octet in octets):
        return False
    if any(text_value.startswith(prefix) for prefix in _LOOPBACK_PREFIXES):
        return False
    if any(text_value.startswith(prefix) for prefix in _LINK_LOCAL_PREFIXES):
        return False
    return not 224 <= octets[0] <= 255
def _rank(address: str) -> tuple[int, tuple[int, ...]]:
    octets = tuple(int(part) for part in address.split("."))
    first, second = octets[0], octets[1]
    private = (
        first == 10
        or (first == 172 and 16 <= second <= 31)
        or (first == 192 and second == 168)
    )
    return (0 if private else 1, octets)
def lan_addresses() -> list[str]:
    found: list[str] = []
    try:
        import psutil
    except ImportError:
        psutil = None  # type: ignore[assignment]
    if psutil is not None:
        try:
            for _name, addrs in psutil.net_if_addrs().items():
                for addr in addrs:
                    if getattr(addr, "family", None) == socket.AF_INET:
                        found.append(str(getattr(addr, "address", "")))
        except Exception:  # noqa: BLE001 - 枚举网卡失败不该让接口 500
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(str(info[4][0]))
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.settimeout(0.2)
            probe.connect(("223.5.5.5", 53))
            found.append(str(probe.getsockname()[0]))
    except OSError:
        pass
    unique = {address for address in found if _is_usable_ipv4(address)}
    return sorted(unique, key=_rank)
def shared_mode(db: Session | None = None) -> bool:
    if db is not None:
        try:
            from services import setting_service
            stored = setting_service.get(db, SHARED_MODE_KEY)
            if isinstance(stored, bool):
                return stored
        except Exception:  # noqa: BLE001 - 表读失败就退回环境变量
            pass
    return bool(getattr(get_settings(), "shared_mode", False))
def effective_bind_host(shared: bool) -> str:
    declared = str(getattr(get_settings(), "bind_host", "") or "").strip()
    if declared:
        return declared
    return "0.0.0.0" if shared else "127.0.0.1"
def effective_port() -> int:
    settings = get_settings()
    for name in ("AOHUANG_API_PORT", "AOHUANG_PORT"):
        raw = (os.environ.get(name) or "").strip()
        if raw.isdigit():
            return int(raw)
    return int(getattr(settings, "api_port", 8812))
def db_path() -> Path:
    return Path(get_settings().db_path)
def _database_label() -> str:
    if engine.dialect.name == "sqlite":
        return str(db_path())
    url = engine.url
    host = url.host or "local socket"
    port = f":{url.port}" if url.port else ""
    database = url.database or ""
    return f"PostgreSQL {host}{port}/{database}"
def db_size_bytes() -> int:
    if engine.dialect.name == "postgresql":
        try:
            with engine.connect() as connection:
                return int(connection.execute(
                    text("SELECT pg_database_size(current_database())")
                ).scalar_one())
        except Exception:  # noqa: BLE001 - health facts must not expose connection details
            return 0
    total = 0
    base = db_path()
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(base) + suffix)
        try:
            total += candidate.stat().st_size
        except OSError:
            continue
    return total
def wal_enabled() -> bool:
    if engine.dialect.name == "postgresql":
        return True
    try:
        con = sqlite3.connect(str(db_path()), timeout=2.0)
    except sqlite3.Error:
        return False
    try:
        row = con.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower() == "wal" if row else False
    except sqlite3.Error:
        return False
    finally:
        con.close()
def probe_writable(force: bool = False) -> dict[str, Any]:
    path = _database_label()
    now = time.time()
    with _write_probe_lock:
        cached = dict(_write_probe_cache)
        fresh = (
            not force
            and cached.get("path") == path
            and (now - float(cached.get("at") or 0.0)) < WRITE_PROBE_TTL
        )
    if fresh:
        return {**cached, "cached": True}
    result: dict[str, Any] = {"at": time.time(), "writable": True, "busy": False,
                              "error": "", "path": path, "cached": False}
    if engine.dialect.name == "postgresql":
        try:
            with engine.connect() as connection:
                transaction = connection.begin()
                try:
                    probe_key = f"__db_write_probe_{uuid.uuid4().hex}"
                    connection.execute(text(
                        "INSERT INTO settings (key, value, updated_at) "
                        "VALUES (:key, CAST('null' AS JSON), 0)"
                    ), {"key": probe_key})
                    connection.execute(text(
                        "UPDATE settings SET updated_at = updated_at WHERE key = :key"
                    ), {"key": probe_key})
                    connection.execute(text(
                        "DELETE FROM settings WHERE key = :key"
                    ), {"key": probe_key})
                finally:
                    if transaction.is_active:
                        transaction.rollback()
        except Exception as exc:  # noqa: BLE001 - keep credentials and server details private
            original = getattr(exc, "orig", None)
            sqlstate = (getattr(original, "sqlstate", None)
                        or getattr(original, "pgcode", None))
            busy = sqlstate in {"55P03", "57014"}
            result.update(
                writable=busy,
                busy=busy,
                error=("PostgreSQL write probe timed out" if busy else
                       f"PostgreSQL write probe failed ({type(exc).__name__})"),
            )
    elif not Path(path).exists():
        result.update(writable=False, error="数据库文件不存在")
    else:
        try:
            con = sqlite3.connect(path, timeout=0.25)
            try:
                con.execute("PRAGMA busy_timeout=250")
                con.execute("BEGIN IMMEDIATE")
                con.execute("ROLLBACK")
            finally:
                con.close()
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "locked" in message or "busy" in message:
                result.update(writable=True, busy=True, error=str(exc))
            else:
                result.update(writable=False, error=str(exc))
        except sqlite3.Error as exc:
            result.update(writable=False, error=str(exc))
    with _write_probe_lock:
        _write_probe_cache.clear()
        _write_probe_cache.update(result)
    return result
def db_facts(force_probe: bool = False) -> dict[str, Any]:
    probe = probe_writable(force=force_probe)
    return {
        "dbEngine": engine.dialect.name,
        "dbPath": _database_label(),
        "dbSizeBytes": db_size_bytes(),
        "walEnabled": wal_enabled(),
        "dbWritable": bool(probe.get("writable")),
        "dbBusy": bool(probe.get("busy")),
        "dbError": str(probe.get("error") or ""),
        "dbProbeCached": bool(probe.get("cached")),
    }
def busy_timeout_ms(db: Session | None = None) -> int:
    if engine.dialect.name == "postgresql":
        owned_connection = db is None
        connection = engine.connect() if owned_connection else db
        try:
            row = connection.execute(text(
                "SELECT ceil(extract(epoch FROM "
                "current_setting('lock_timeout')::interval) * 1000)::bigint"
            )).fetchone()
            return int(row[0]) if row and row[0] is not None else 0
        except Exception:  # noqa: BLE001 - omit connection details
            return 0
        finally:
            if owned_connection:
                connection.close()
    try:
        if db is not None:
            row = db.execute(text("PRAGMA busy_timeout")).fetchone()
        else:
            con = sqlite3.connect(str(db_path()), timeout=1.0)
            try:
                row = con.execute("PRAGMA busy_timeout").fetchone()
            finally:
                con.close()
        return int(row[0]) if row else 0
    except Exception:  # noqa: BLE001 - 读不到就报 0，不抛
        return 0
def _client_key(request: Any) -> tuple[str, str]:
    headers = getattr(request, "headers", None)
    client_id = ""
    version = ""
    if headers is not None:
        client_id = str(headers.get("X-Client-Id") or "").strip()
        version = str(headers.get("X-Client-Version") or "").strip()
    ip = ""
    client = getattr(request, "client", None)
    if client is not None:
        ip = str(getattr(client, "host", "") or "")
    if not ip:
        ip = str(getattr(getattr(request, "url", None), "hostname", "") or "")
    return (client_id or ip or "unknown"), version
def note_client(request: Any, *, authenticated: bool = False) -> None:
    key, version = _client_key(request)
    now = time.time()
    with _clients_lock:
        row = _clients.get(key)
        if row is None:
            row = {"clientId": key, "ip": "", "clientVersion": version,
                   "firstSeen": now, "requests": 0, "authenticated": authenticated}
            _clients[key] = row
        row["lastSeen"] = now
        row["requests"] = int(row.get("requests") or 0) + 1
        row["ip"] = str(getattr(getattr(request, "client", None), "host", "") or "")
        if version:
            row["clientVersion"] = version
        if authenticated:
            row["authenticated"] = True
        cutoff = now - CLIENT_WINDOW_SECONDS * 4
        for stale in [name for name, item in _clients.items()
                      if float(item.get("lastSeen") or 0) < cutoff]:
            _clients.pop(stale, None)
def active_operators(window: float = CLIENT_WINDOW_SECONDS) -> list[dict[str, Any]]:
    now = time.time()
    cutoff = now - max(1.0, float(window))
    with _clients_lock:
        rows = [dict(item) for item in _clients.values()
                if float(item.get("lastSeen") or 0) >= cutoff]
    for row in rows:
        row["idleSeconds"] = round(now - float(row.get("lastSeen") or now), 1)
        row["lastSeen"] = round(float(row.get("lastSeen") or now), 3)
        row["firstSeen"] = round(float(row.get("firstSeen") or now), 3)
    rows.sort(key=lambda item: float(item.get("lastSeen") or 0), reverse=True)
    return rows
def share_view(db: Session | None = None) -> dict[str, Any]:
    shared = shared_mode(db)
    host = effective_bind_host(shared)
    port = effective_port()
    addresses = lan_addresses()
    facts = db_facts()
    operators = active_operators()
    settings = get_settings()
    return {
        "sharedMode": shared,
        "bindHost": host,
        "port": port,
        "portRange": [int(getattr(settings, "api_port", 8812)),
                      int(getattr(settings, "api_port_max", 8822))],
        "lanAddresses": addresses,
        "clientCount": len(operators),
        "activeOperators": operators,
        "dbPath": facts["dbPath"],
        "dbEngine": facts["dbEngine"],
        "dbSizeBytes": facts["dbSizeBytes"],
        "walEnabled": facts["walEnabled"],
        "dbWritable": facts["dbWritable"],
        "dbBusy": facts["dbBusy"],
        "dbError": facts["dbError"],
        "busyTimeoutMs": busy_timeout_ms(db),
        "serverVersion": APP_VERSION,
        "shareUrls": [f"http://{address}:{port}" for address in addresses],
        "restartRequired": False,
        "warnings": share_warnings(shared, host, addresses, facts),
    }
def share_warnings(shared: bool, host: str, addresses: list[str],
                   facts: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    if shared and host.startswith("127."):
        warnings.append(
            "sharedMode 已开，但 bindHost 仍是回环地址：别的机器连不上，"
            "需要重启后端让 bind_host 生效")
    if not shared and host in ("0.0.0.0", "::"):
        warnings.append(
            "sharedMode 已关，但 bindHost 是 0.0.0.0：端口对整个局域网开放，"
            "确认这是你要的")
    if shared and not addresses:
        warnings.append("本机没有可对外的 IPv4（只有回环/169.254），同事无法连接")
    db_engine = facts.get("dbEngine", "sqlite")
    if db_engine == "sqlite" and not facts.get("walEnabled"):
        warnings.append("journal_mode 不是 WAL：多人同时读写会互相阻塞")
    if (db_engine == "sqlite"
            and int(facts.get("dbSizeBytes") or 0) > 512 * 1024 * 1024):
        warnings.append("数据库已超过 512 MB：SQLite 还能用，但备份与 checkpoint 会明显变慢")
    return warnings
def health_view(db: Session | None = None) -> dict[str, Any]:
    from services import system_service
    facts = db_facts()
    operators = active_operators()
    base = system_service.health(db_ok=bool(facts.get("dbWritable")), db_state="ok")
    shared = shared_mode(db)
    return {
        "ok": bool(facts.get("dbWritable")) and not facts.get("dbBusy"),
        "serverVersion": APP_VERSION,
        "uptimeSeconds": base.get("uptimeSeconds"),
        "dbWritable": bool(facts.get("dbWritable")),
        "dbBusy": bool(facts.get("dbBusy")),
        "operatorCount": len(operators),
        "sharedMode": shared,
        "bindHost": effective_bind_host(shared),
        "port": effective_port(),
        "name": base.get("name"),
    }
def set_shared_mode(db: Session, value: bool) -> dict[str, Any]:
    from services import setting_service
    setting_service.put(db, SHARED_MODE_KEY, bool(value))
    before_host = effective_bind_host(not bool(value))
    after_host = effective_bind_host(bool(value))
    return {
        "sharedMode": bool(value),
        "bindHost": after_host,
        "port": effective_port(),
        "restartRequired": before_host != after_host,
        "appliesAfterRestart": True,
        "previousBindHost": before_host,
        "note": (
            "监听地址是 uvicorn 的启动参数，改完必须重启后端才生效；"
            f"重启后应监听 {after_host}:{effective_port()}。"
            "客户端不需要跟着重启，但重启窗口内会短暂断连。"
        ),
        "lanAddresses": lan_addresses(),
        "shareUrls": [f"http://{address}:{effective_port()}"
                      for address in lan_addresses()],
    }
