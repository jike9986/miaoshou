from __future__ import annotations
import contextlib
import hashlib
import ipaddress
import os
import socket
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
import httpx
from core import errors
from core.config import get_settings
from core.constants import APP_VERSION
DOWNLOAD_TIMEOUT = 900.0
CONNECT_TIMEOUT = 15.0
CHUNK_SIZE = 262144
MAX_REDIRECTS = 3
BLOCKED_HOSTS = {"localhost", "metadata.google.internal", "169.254.169.254", "0.0.0.0"}
_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")
def _is_private_host(host: str) -> bool:
    if host in BLOCKED_HOSTS:
        return True
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except OSError:
        return False
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue
        if ip.version == 4 and ip in _BENCHMARK_NET:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return True
    return False
def validate_download_url(url: str, *, host_whitelist: set[str] | None = None) -> str:
    text = str(url or "").strip()
    if not text:
        raise errors.validation("更新包地址不能为空", field="url")
    parts = urlsplit(text)
    if parts.scheme != "https":
        raise errors.validation("更新包地址必须是 https", field="url", value=text)
    if parts.username or parts.password:
        raise errors.validation("更新包地址不能带账号密码", field="url")
    host = (parts.hostname or "").lower()
    if not host:
        raise errors.validation("更新包地址缺少域名", field="url", value=text)
    if parts.port not in (None, 443):
        raise errors.AppError(
            errors.FORBIDDEN_ORIGIN,
            f"更新包端口 {parts.port} 不允许（只允许 443）",
            status=403, details={"host": host, "port": parts.port},
        )
    if host_whitelist and host not in host_whitelist:
        raise errors.AppError(
            errors.FORBIDDEN_ORIGIN,
            f"更新包域名 {host} 不在白名单",
            status=403, details={"host": host, "whitelist": sorted(host_whitelist)},
        )
    if _is_private_host(host):
        raise errors.AppError(
            errors.FORBIDDEN_ORIGIN,
            f"更新包域名 {host} 指向内网/回环地址，已拒绝",
            status=403, details={"host": host},
        )
    return text
def _filename_for(url: str) -> str:
    raw = Path(urlsplit(url).path).name
    cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in "._-").lstrip(".")
    stem = Path(cleaned).stem[:100] or "setup"
    suffix = Path(cleaned).suffix.lower() or ".exe"
    return f"{stem}{suffix}"
def updates_dir() -> Path:
    return get_settings().data_dir / "updates"
def can_install() -> bool:
    return sys.platform == "win32"
@contextlib.contextmanager
def _stream(url: str, *, host_whitelist: set[str] | None) -> Iterator[httpx.Response]:
    headers = {"User-Agent": f"AOHUANG-Listing/{APP_VERSION}",
               "Accept": "application/octet-stream,*/*"}
    timeout = httpx.Timeout(DOWNLOAD_TIMEOUT, connect=CONNECT_TIMEOUT)
    current = url
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        for hop in range(MAX_REDIRECTS + 1):
            validate_download_url(current, host_whitelist=host_whitelist if hop == 0 else None)
            request = client.build_request("GET", current, headers=headers)
            response = client.send(request, stream=True)
            if response.is_redirect:
                location = response.headers.get("location") or ""
                response.close()
                if not location:
                    raise errors.AppError(errors.UPSTREAM_ERROR,
                                          "更新包地址返回了空跳转", status=502)
                current = str(httpx.URL(current).join(location))
                continue
            if response.status_code != 200:
                status = response.status_code
                response.close()
                raise errors.AppError(
                    errors.UPSTREAM_ERROR,
                    f"下载更新包失败（HTTP {status}）", status=502,
                    details={"url": current, "status": status})
            try:
                yield response
            finally:
                response.close()
            return
    raise errors.AppError(errors.UPSTREAM_ERROR,
                          f"更新包地址重定向超过 {MAX_REDIRECTS} 次，已放弃", status=502)
def download_and_install(
    url: str,
    sha256: str = "",
    *,
    host_whitelist: set[str] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    safe_url = validate_download_url(url, host_whitelist=host_whitelist)
    expected = str(sha256 or "").strip().lower()
    if expected and (len(expected) != 64
                     or any(ch not in "0123456789abcdef" for ch in expected)):
        raise errors.validation("sha256 必须是 64 位十六进制", field="sha256", value=sha256)
    target_dir = updates_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    final = target_dir / _filename_for(safe_url)
    part = final.with_name(final.name + ".part")
    digest = hashlib.sha256()
    written = 0
    try:
        with _stream(safe_url, host_whitelist=host_whitelist) as response:
            total = int(response.headers.get("Content-Length") or 0)
            with part.open("wb") as stream:
                for chunk in response.iter_bytes(CHUNK_SIZE):
                    if not chunk:
                        continue
                    stream.write(chunk)
                    digest.update(chunk)
                    written += len(chunk)
                    if progress is not None and total:
                        progress(written, total)
                stream.flush()
                os.fsync(stream.fileno())
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    actual = digest.hexdigest()
    if written <= 0:
        part.unlink(missing_ok=True)
        raise errors.AppError(errors.UPSTREAM_ERROR, "更新包为空，已删除", status=502)
    if expected and actual != expected:
        part.unlink(missing_ok=True)
        raise errors.AppError(
            errors.DIGEST_MISMATCH, "安装包校验失败，已删除", status=422,
            details={"expected": expected, "actual": actual, "size": written})
    os.replace(part, final)
    return {
        "downloaded": True,
        "path": str(final),
        "size": written,
        "sha256": actual,
        "sha256Verified": bool(expected),
        "canInstall": can_install(),
    }
def last_downloaded() -> str:
    directory = updates_dir()
    if not directory.is_dir():
        return ""
    candidates = [p for p in directory.iterdir()
                  if p.is_file() and p.suffix.lower() in {".exe", ".msi"}]
    if not candidates:
        return ""
    try:
        return str(max(candidates, key=lambda p: p.stat().st_mtime))
    except OSError:
        return ""
def install(path: str | Path, *, silent: bool = True) -> dict[str, Any]:
    target = Path(str(path))
    if not target.is_file():
        raise errors.not_found(f"安装包不存在：{target}", path=str(target))
    if not can_install():
        raise errors.AppError(
            "UNSUPPORTED_PLATFORM",
            "当前系统不支持静默安装（仅 Windows 桌面端可用）",
            status=400, details={"platform": sys.platform})
    if silent:
        try:
            subprocess.Popen([str(target), "/S"],
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             close_fds=True)
            return {"ok": True, "path": str(target), "silent": True}
        except OSError:
            pass
    try:
        os.startfile(str(target))  # type: ignore[attr-defined]  # 仅 Windows 存在
    except OSError as exc:
        raise errors.AppError(errors.INTERNAL_ERROR,
                              f"启动安装包失败：{exc}", status=500,
                              details={"path": str(target)}) from None
    return {"ok": True, "path": str(target), "silent": False}
