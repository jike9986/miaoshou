from __future__ import annotations  # noqa: I001
import contextlib
import hashlib
import logging
import os
import re
import secrets
import socket
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any
from urllib.request import Request, urlopen
logger = logging.getLogger("aohuang.image_upload")
__all__ = ["ImageUploadError", "upload_image", "image_type", "SIZE_CHART_UPLOAD_LIMIT"]
class ImageUploadError(ValueError):
    pass
SIZE_CHART_UPLOAD_LIMIT = 8 * 1024 * 1024
DEFAULT_SFTP_HOST = "38.95.75.47"
DEFAULT_SFTP_REMOTE_DIR = "/var/www/tk-product-automation/auto-temp"
DEFAULT_SFTP_PUBLIC_BASE = "https://aohuang888.com/tk-product-automation/auto-temp/"
PRODUCT_REMOTE_DIR = "/var/www/tk-product-automation/products"
PRODUCT_PUBLIC_BASE = "https://aohuang888.com/tk-product-automation/products/"
AUTO_TEMP_RETENTION_DAYS = 14
def _zone_paths(zone: str) -> tuple[str, str, str, str]:
    if zone == "product":
        return (PRODUCT_REMOTE_DIR, PRODUCT_PUBLIC_BASE,
                "AOHUANG_IMAGE_PRODUCT_DIR", "AOHUANG_IMAGE_PRODUCT_BASE")
    return (DEFAULT_SFTP_REMOTE_DIR, DEFAULT_SFTP_PUBLIC_BASE,
            "AOHUANG_IMAGE_LOCAL_DIR", "AOHUANG_IMAGE_LOCAL_BASE")
def image_type(raw: bytes) -> tuple[str, str]:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", "webp"
    raise ImageUploadError("请选择 PNG、JPEG 或 WebP 图片")
def _sftp_credentials() -> tuple[str, str, str, int]:
    host = os.environ.get("IMAGE_SFTP_HOST", DEFAULT_SFTP_HOST).strip()
    user = os.environ.get("IMAGE_SFTP_USER", "").strip()
    password = os.environ.get("IMAGE_SFTP_PASSWORD", "").strip()
    credential_file = os.environ.get(
        "IMAGE_SFTP_CREDENTIAL_FILE",
        str(Path.home() / "Desktop" / "雨云.txt"),
    ).strip()
    if not user or not password:
        try:
            lines = [
                line.strip()
                for line in Path(credential_file).read_text(encoding="utf-8-sig").splitlines()
                if line.strip()
            ]
        except OSError as exc:
            raise ImageUploadError("图片服务器凭据文件无法读取") from exc
        if len(lines) >= 2:
            user = user or lines[0]
            password = password or lines[1]
        elif len(lines) == 1:
            password = password or lines[0]
    if not host or not user or not password:
        raise ImageUploadError("未配置图片服务器凭据")
    try:
        port = int(os.environ.get("IMAGE_SFTP_PORT", "22"))
    except ValueError as exc:
        raise ImageUploadError("图片服务器端口无效") from exc
    if not 1 <= port <= 65535:
        raise ImageUploadError("图片服务器端口无效")
    return host, user, password, port
def _sftp_remote_settings() -> tuple[str, str]:
    remote_dir = (os.environ.get("IMAGE_SFTP_REMOTE_DIR", DEFAULT_SFTP_REMOTE_DIR)
                  .strip().rstrip("/"))
    public_base = os.environ.get("IMAGE_SFTP_PUBLIC_BASE_URL", DEFAULT_SFTP_PUBLIC_BASE).strip()
    if not remote_dir.startswith("/") or ".." in remote_dir.split("/"):
        raise ImageUploadError("图片服务器远程目录无效")
    parts = urlsplit(public_base)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or parts.password
        or not public_base.endswith("/")
    ):
        raise ImageUploadError("图片服务器公开地址必须是以斜杠结尾的 HTTPS 地址")
    return remote_dir, public_base
def _safe_filename(source: Path, raw: bytes | None = None) -> str:
    filename = source.name
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", filename) and not filename.endswith("."):
        return filename
    digest = hashlib.sha256(raw if raw is not None else source.read_bytes()).hexdigest()
    extension = source.suffix.casefold()
    if extension not in {".png", ".jpg", ".jpeg", ".webp"}:
        extension = ".bin"
    return digest + extension
def _public_url(value: object) -> str:
    if not isinstance(value, str):
        raise ImageUploadError("上传没有返回图片地址")
    url = value.strip()
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ImageUploadError("图片地址必须是 HTTPS")
    host = parts.hostname.casefold().rstrip(".")
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        raise ImageUploadError("图片地址是无效的本机地址")
    try:
        addresses = socket.getaddrinfo(host, parts.port or 443, type=socket.SOCK_STREAM)
    except OSError:
        addresses = []
    for address in addresses:
        ip = address[4][0]
        if ip.startswith(("10.", "192.168.", "127.")):
            raise ImageUploadError("图片地址是无效的局域网地址")
        if ip.startswith("172."):
            try:
                second = int(ip.split(".")[1])
            except (IndexError, ValueError):
                continue
            else:
                if 16 <= second <= 31:
                    raise ImageUploadError("图片地址是无效的局域网地址")
    return url
def _find_url(payload: object) -> str | None:
    if isinstance(payload, dict):
        for key in ("url", "imageUrl", "image_url", "downloadUrl"):
            if payload.get(key):
                return payload[key]
        for value in payload.values():
            found = _find_url(value)
            if found:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _find_url(value)
            if found:
                return found
    return None
def _upload_http(source: Path, *, timeout: int = 30) -> str:
    import json
    endpoint = os.environ.get("IMAGE_UPLOAD_URL", "").strip()
    if not endpoint:
        raise ImageUploadError("未配置图片上传地址")
    parts = urlsplit(endpoint)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ImageUploadError("图片上传地址必须是公开 HTTPS")
    try:
        raw = source.read_bytes()
    except OSError as exc:
        raise ImageUploadError("图片文件无法读取") from exc
    if not raw:
        raise ImageUploadError("图片文件为空")
    boundary = "----aohuang" + secrets.token_hex(12)
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{source.name}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    body = head + raw + tail
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    token_file = os.environ.get("IMAGE_UPLOAD_TOKEN_FILE", "").strip()
    if token_file:
        try:
            token = Path(token_file).read_text(encoding="utf-8-sig").strip()
        except OSError as exc:
            raise ImageUploadError("图片上传 token 文件无法读取") from exc
        if not token:
            raise ImageUploadError("图片上传 token 为空")
        headers["Authorization"] = f"Bearer {token}"
    request = Request(endpoint, data=body, headers=headers, method="POST")
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except (OSError, ValueError) as exc:
        raise ImageUploadError("图片上传失败") from exc
    url = _find_url(payload)
    if not url:
        raise ImageUploadError("上传接口没有返回图片地址")
    return _public_url(url)
def _upload_sftp(source: Path, *, timeout: int = 30,
                 remote_dir: str = "", public_base: str = "") -> str:
    try:
        import paramiko
    except ImportError as exc:
        raise ImageUploadError("图片上传组件缺失（paramiko）") from exc
    host, user, password, port = _sftp_credentials()
    default_dir, default_base = _sftp_remote_settings()
    remote_dir = (remote_dir or default_dir).rstrip("/")
    public_base = public_base or default_base
    local_size = source.stat().st_size
    if local_size <= 0:
        raise ImageUploadError("图片文件为空")
    filename = _safe_filename(source)
    remote_path = remote_dir + "/" + filename
    temporary_path = remote_dir + "/." + filename + "." + secrets.token_hex(8) + ".uploading"
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    sftp = None
    temporary_exists = False
    try:
        client.connect(
            hostname=host,
            port=port,
            username=user,
            password=password,
            timeout=timeout,
            banner_timeout=timeout,
            auth_timeout=timeout,
            look_for_keys=False,
            allow_agent=False,
        )
        sftp = client.open_sftp()
        try:
            sftp.stat(remote_dir)
        except OSError as exc:
            raise ImageUploadError("图片服务器远程目录不存在") from exc
        sftp.put(str(source), temporary_path)
        temporary_exists = True
        if sftp.stat(temporary_path).st_size != local_size:
            raise ImageUploadError("图片服务器文件校验失败")
        try:
            existing_size = sftp.stat(remote_path).st_size
        except OSError:
            existing_size = None
        if existing_size == local_size:
            sftp.remove(temporary_path)
            temporary_exists = False
        elif hasattr(sftp, "posix_rename"):
            sftp.posix_rename(temporary_path, remote_path)
            temporary_exists = False
        else:
            sftp.rename(temporary_path, remote_path)
            temporary_exists = False
    except ImageUploadError:
        raise
    except (OSError, paramiko.SSHException) as exc:
        raise ImageUploadError("图片服务器上传失败") from exc
    finally:
        if sftp is not None and temporary_exists:
            with contextlib.suppress(OSError):
                sftp.remove(temporary_path)
        if sftp is not None:
            sftp.close()
        client.close()
    return _public_url(public_base + filename)
def cleanup_auto_temp(*, days: int = AUTO_TEMP_RETENTION_DAYS, dry_run: bool = False,
                      referenced: set[str] | None = None) -> dict[str, Any]:
    import time
    from pathlib import Path as _Path
    local_auto = os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", "").strip()
    report: dict[str, Any] = {"scanned": 0, "deleted": 0, "freedBytes": 0,
                              "kept": 0, "skippedReferenced": 0,
                              "days": days, "dryRun": dry_run}
    if not local_auto:
        report["error"] = "未配置本地图床目录（AOHUANG_IMAGE_LOCAL_DIR），无法清理"
        return report
    root = _Path(local_auto)
    if not root.is_dir():
        report["error"] = "图床目录不存在"
        return report
    protected = referenced or set()
    cutoff = time.time() - max(1, int(days)) * 86400
    for entry in root.iterdir():
        if not entry.is_file() or entry.name.startswith("."):
            continue
        report["scanned"] += 1
        try:
            stat = entry.stat()
        except OSError:
            continue
        if stat.st_mtime >= cutoff:
            report["kept"] += 1
            continue
        if entry.name in protected:
            report["skippedReferenced"] += 1
            continue
        if dry_run:
            report["deleted"] += 1
            report["freedBytes"] += stat.st_size
            continue
        try:
            entry.unlink()
            report["deleted"] += 1
            report["freedBytes"] += stat.st_size
        except OSError:
            continue
    return report
def referenced_temp_names(db: Any) -> set[str]:
    from models.product import Product
    auto_dir, auto_base, _l, _b = _zone_paths("auto")
    names: set[str] = set()
    base = auto_base.rstrip("/") + "/"
    def _collect(value: Any) -> None:
        text = str(value or "").strip()
        if not text or base not in text:
            return
        for chunk in text.split(base)[1:]:
            name = chunk.split("?")[0].split('"')[0].split("'")[0]
            name = name.split()[0] if name.split() else ""
            if name and "/" not in name and "." in name:
                names.add(name)
    def _walk(node: Any, depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(node, dict):
            for key, value in node.items():
                _collect(key)
                _walk(value, depth + 1)
        elif isinstance(node, list):
            for value in node:
                _walk(value, depth + 1)
        elif isinstance(node, str):
            _collect(node)
    try:
        rows = db.query(Product).all()
    except Exception:  # noqa: BLE001 - 查询失败时保守返回空，由调用方决定是否清理
        return names
    for row in rows:
        payload = row.payload if isinstance(row.payload, dict) else {}
        _walk(payload)
        _collect(getattr(row, "cover", None))
        images = getattr(row, "images", None)
        if isinstance(images, list):
            for url in images:
                _collect(url)
    return names
PRODUCT_JPEG_QUALITY = 92
THUMB_MAX_SIDE = 200
THUMB_JPEG_QUALITY = 82
THUMB_SUBDIR = "thumbs"
MID_MAX_SIDE = 900
MID_JPEG_QUALITY = 80
MID_SUBDIR = "mid"
def _flatten_alpha(image: Any) -> Any:
    from PIL import Image
    has_alpha = image.mode in ("RGBA", "LA") or (
        image.mode == "P" and "transparency" in image.info)
    if not has_alpha:
        return image.convert("RGB")
    if image.mode != "RGBA":
        image = image.convert("RGBA")
    background = Image.new("RGB", image.size, (255, 255, 255))
    background.paste(image, mask=image.split()[3])
    return background
def _encode_jpeg(image: Any, quality: int) -> bytes:
    import io
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality, optimize=True,
                progressive=True)
    return buffer.getvalue()
def optimize_product_image(raw: bytes) -> tuple[bytes, str]:
    if not raw:
        return raw, ""
    if raw.startswith(b"\xff\xd8\xff"):
        return raw, ".jpg"
    try:
        import io
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
            converted = _flatten_alpha(image)
            encoded = _encode_jpeg(converted, PRODUCT_JPEG_QUALITY)
        if len(encoded) >= len(raw):
            return raw, ""
        return encoded, ".jpg"
    except Exception as exc:  # noqa: BLE001 - 优化失败绝不阻断入库
        logger.warning("商品图转 JPEG 失败（保留原格式）：%s", str(exc)[:120])
        return raw, ""
def make_thumbnail(raw: bytes) -> bytes | None:
    if not raw:
        return None
    try:
        import io
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
            converted = _flatten_alpha(image)
            converted.thumbnail((THUMB_MAX_SIDE, THUMB_MAX_SIDE), Image.LANCZOS)
            return _encode_jpeg(converted, THUMB_JPEG_QUALITY)
    except Exception as exc:  # noqa: BLE001 - 缩略图失败不影响原图
        logger.warning("生成缩略图失败：%s", str(exc)[:120])
        return None
def make_mid_image(raw: bytes) -> bytes | None:
    if not raw:
        return None
    try:
        import io
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
            converted = _flatten_alpha(image)
            if max(converted.size) > MID_MAX_SIDE:
                converted.thumbnail((MID_MAX_SIDE, MID_MAX_SIDE), Image.LANCZOS)
            return _encode_jpeg(converted, MID_JPEG_QUALITY)
    except Exception as exc:  # noqa: BLE001 - 中等图失败不影响原图
        logger.warning("生成中等图失败：%s", str(exc)[:120])
        return None
def mid_url_of(url: str) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    _dir, product_base, _l, _b = _zone_paths("product")
    if not text.startswith(product_base):
        return ""
    name = text[len(product_base):]
    if not name or "/" in name:
        return ""
    stem = name.rsplit(".", 1)[0]
    return f"{product_base}{MID_SUBDIR}/{stem}.jpg"
def thumb_url_of(url: str) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    _dir, product_base, _l, _b = _zone_paths("product")
    if not text.startswith(product_base):
        return ""
    name = text[len(product_base):]
    if not name or "/" in name:
        return ""
    stem = name.rsplit(".", 1)[0]
    return f"{product_base}{THUMB_SUBDIR}/{stem}.jpg"
def promote_to_product_zone(url: str, *, timeout: int = 30) -> str:
    text = str(url or "").strip()
    if not text or not text.startswith("https://"):
        return url
    auto_dir, auto_base, _local_env, _base_env = _zone_paths("auto")
    product_dir, product_base, _pl, _pb = _zone_paths("product")
    if not text.startswith(auto_base):
        return url
    name = text[len(auto_base):]
    if not name or "/" in name:
        return url
    local_auto = os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", "").strip().rstrip("/")
    local_product = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip().rstrip("/")
    if not local_product and local_auto:
        local_product = re.sub(r"(/?)auto-temp/?$", r"\1products", local_auto)
    if local_auto and local_product:
        from pathlib import Path as _Path  # noqa: I001
        source = _Path(local_auto) / name
        if not source.is_file():
            stem_guess = name.rsplit(".", 1)[0]
            for candidate in (name, f"{stem_guess}.jpg", f"{stem_guess}.png",
                              f"{stem_guess}.webp"):
                if (_Path(local_product) / candidate).is_file():
                    return product_base + candidate
            return url
        try:
            raw = source.read_bytes()
        except OSError:
            return url
        optimized, new_ext = optimize_product_image(raw)
        stem = name.rsplit(".", 1)[0]
        final_name = f"{stem}{new_ext}" if new_ext else name
        target = _Path(local_product) / final_name
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            if not target.exists() or target.read_bytes() != optimized:
                target.write_bytes(optimized)
                os.chmod(target, 0o644)
        except OSError:
            return url
        for subdir, maker in ((THUMB_SUBDIR, make_thumbnail),
                              (MID_SUBDIR, make_mid_image)):
            derived = maker(optimized)
            if not derived:
                continue
            try:
                target_dir = _Path(local_product) / subdir
                target_dir.mkdir(parents=True, exist_ok=True)
                derived_path = target_dir / f"{stem}.jpg"
                if not derived_path.exists() or derived_path.read_bytes() != derived:
                    derived_path.write_bytes(derived)
                    os.chmod(derived_path, 0o644)
            except OSError:
                logger.warning("派生图写入失败（不影响原图）：%s/%s", subdir, stem)
        _ = (new_ext, target)
        return product_base + final_name
    try:
        import paramiko
        host, user, password, port = _sftp_credentials()
        client = paramiko.SSHClient()
        client.load_system_host_keys()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(hostname=host, port=port, username=user, password=password,
                           timeout=timeout, banner_timeout=timeout, auth_timeout=timeout,
                           look_for_keys=False, allow_agent=False)
            sftp = client.open_sftp()
            try:
                import tempfile
                product_remote = _zone_paths("product")[0].rstrip("/")
                with tempfile.TemporaryDirectory() as tmp:
                    local = Path(tmp) / name
                    sftp.get(auto_dir + "/" + name, str(local))
                    raw = local.read_bytes()
                    optimized, new_ext = optimize_product_image(raw)
                    stem = name.rsplit(".", 1)[0]
                    staged = Path(tmp) / (f"{stem}{new_ext}" if new_ext else name)
                    if staged != local:
                        staged.write_bytes(optimized)
                    new_url = upload_image(staged, timeout=timeout, zone="product")
                    import io as _io
                    for subdir, maker in ((THUMB_SUBDIR, make_thumbnail),
                                          (MID_SUBDIR, make_mid_image)):
                        derived = maker(optimized)
                        if not derived:
                            continue
                        try:
                            target_dir = f"{product_remote}/{subdir}"
                            try:
                                sftp.stat(target_dir)
                            except OSError:
                                sftp.mkdir(target_dir)
                            sftp.putfo(_io.BytesIO(derived), f"{target_dir}/{stem}.jpg")
                        except Exception as exc:  # noqa: BLE001 - 派生图失败不影响原图
                            logger.warning("派生图 SFTP 上传失败 %s：%s", subdir,
                                           str(exc)[:120])
                    return new_url
            finally:
                sftp.close()
        finally:
            client.close()
    except ImageUploadError:
        raise
    except Exception:  # noqa: BLE001 - 单个文件搬不动不影响入库
        return url
def auto_temp_name(url: str) -> str:
    auto_dir, auto_base, _l, _b = _zone_paths("auto")
    text = str(url or "").strip()
    if text.startswith(auto_base):
        name = text[len(auto_base):]
        if name and "/" not in name:
            return name
    return ""
def zone_equivalent(left: str, right: str) -> bool:
    a = str(left or "").strip()
    b = str(right or "").strip()
    if not a or not b:
        return False
    if a == b:
        return True
    name_a = auto_temp_name(a) or _basename(a)
    name_b = auto_temp_name(b) or _basename(b)
    return bool(name_a) and name_a == name_b
def _basename(url: str) -> str:
    text = str(url or "").strip()
    if not text.startswith("http"):
        return ""
    tail = text.rsplit("/", 1)[-1]
    return tail.split("?", 1)[0]
def _ensure_derived(url: str) -> None:
    global _DERIVED_DONE
    try:
        text = str(url or "").strip()
        if not text:
            return
        _dir, product_base, _local_env, _b = _zone_paths("product")
        if not text.startswith(product_base):
            return
        local_product = os.environ.get(_local_env, "").strip().rstrip("/")
        if not local_product:
            return
        name = text[len(product_base):]
        if not name or "/" in name:
            return
        stem = name.rsplit(".", 1)[0]
        if stem in _DERIVED_DONE:
            return
        from pathlib import Path as _P
        src = _P(local_product) / name
        if not src.is_file():
            return
        need = []
        for subdir, maker in ((THUMB_SUBDIR, make_thumbnail),
                              (MID_SUBDIR, make_mid_image)):
            if not (_P(local_product) / subdir / f"{stem}.jpg").is_file():
                need.append((subdir, maker))
        if not need:
            return
        raw = src.read_bytes()
        for subdir, maker in need:
            data = maker(raw)
            if not data:
                continue
            target_dir = _P(local_product) / subdir
            target_dir.mkdir(parents=True, exist_ok=True)
            path = target_dir / f"{stem}.jpg"
            path.write_bytes(data)
            os.chmod(path, 0o644)
        _DERIVED_DONE.add(stem)
    except Exception as exc:  # noqa: BLE001
        logger.warning("补生成派生图失败（不影响主流程）：%s", str(exc)[:120])
_DERIVED_DONE: set[str] = set()
def promote_payload_images(payload: dict[str, Any]) -> dict[str, Any]:
    from services import pre_save_check, warehouse_service
    report = {"moved": 0, "failed": 0}
    if not isinstance(payload, dict):
        return report
    _renames: dict[str, str] = {}
    def _swap(url: str) -> str:
        if not auto_temp_name(url):
            _ensure_derived(url)
            return url
        new = promote_to_product_zone(url)
        if new and new != url:
            report["moved"] += 1
            _renames[url] = new
            _ensure_derived(new)
        elif new:
            report["failed"] += 1
        return new or url
    main = payload.get("imgUrls")
    if isinstance(main, list) and main:
        payload["imgUrls"] = [_swap(str(u)) if isinstance(u, str) else u for u in main]
    notes = payload.get("notes")
    if isinstance(notes, str) and notes:
        new_notes = notes
        for old in dict.fromkeys(pre_save_check.extract_detail_image_urls(notes)):
            new_notes = new_notes.replace(old, _swap(old))
        payload["notes"] = new_notes
    try:
        sku_sources = warehouse_service.sku_image_sources(payload)
    except Exception:  # noqa: BLE001 - 枚举失败不该阻断入库
        sku_sources = []
    if sku_sources:
        replacements = {}
        for source in sku_sources:
            old = str(source.get("url") or "")
            if not old:
                continue
            new = _swap(old)
            if new and new != old:
                replacements[old] = new
                report["moved"] += 1
        if replacements:
            try:
                payload["skuPropertyList"] = warehouse_service.rewrite_sku_image_urls(
                    payload.get("skuPropertyList"), replacements)
            except Exception as exc:  # noqa: BLE001
                report["failed"] += 1
                logger.warning("SKU 图地址替换失败：%s", exc)
    chart = payload.get("sizeChart")
    if isinstance(chart, str) and chart:
        payload["sizeChart"] = _swap(chart)
    color_map = payload.get("colorMap")
    if isinstance(color_map, dict):
        for color_name, entry in list(color_map.items()):
            if isinstance(entry, str):
                color_map[color_name] = _swap(entry)
            elif isinstance(entry, dict):
                for field in ("imgUrl", "imageUrl"):
                    value = entry.get(field)
                    if isinstance(value, str) and value:
                        entry[field] = _swap(value)
                multi = entry.get("imgUrls")
                if isinstance(multi, list):
                    entry["imgUrls"] = [
                        _swap(url) if isinstance(url, str) else url for url in multi]
                elif isinstance(multi, str) and multi:
                    entry["imgUrls"] = _swap(multi)
    if _renames:
        _rewrite_all(payload, _renames)
    return report
def _rewrite_all(node: Any, renames: dict[str, str], depth: int = 0) -> Any:
    if depth > 24:
        return node
    if isinstance(node, str):
        text = node
        for old, new in renames.items():
            if old and old in text:
                text = text.replace(old, new)
        return text
    if isinstance(node, list):
        for index, item in enumerate(node):
            replaced = _rewrite_all(item, renames, depth + 1)
            if replaced is not item:
                node[index] = replaced
        return node
    if isinstance(node, dict):
        for key in list(node.keys()):
            replaced = _rewrite_all(node[key], renames, depth + 1)
            if replaced is not node[key]:
                node[key] = replaced
        return node
    return node
def upload_image(path: str | Path, *, timeout: int = 30, zone: str = "auto") -> str:
    source = Path(path)
    if not source.is_file():
        raise ImageUploadError("图片文件无法读取")
    remote_dir, public_base, local_env, base_env = _zone_paths(zone)
    local_dir = os.environ.get(local_env, "").strip()
    if not local_dir and zone == "product":
        auto_dir = os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", "").strip()
        if auto_dir:
            local_dir = re.sub(r"(/?)auto-temp/?$", r"products/", auto_dir)
    if local_dir:
        return _copy_to_local_dir(source, local_dir, public_base)
    if os.environ.get("IMAGE_UPLOAD_URL", "").strip():
        return _upload_http(source, timeout=timeout)
    return _upload_sftp(source, timeout=timeout, remote_dir=remote_dir,
                        public_base=public_base)
def _copy_to_local_dir(source: Path, local_dir: str, public_base: str = "") -> str:
    import shutil
    base = (public_base or os.environ.get(
        "AOHUANG_IMAGE_LOCAL_BASE",
        DEFAULT_SFTP_PUBLIC_BASE,
    )).strip()
    if not base.endswith("/"):
        base += "/"
    target_dir = Path(local_dir)
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ImageUploadError("图床目录无法创建") from exc
    raw = source.read_bytes()
    name = _safe_filename(source, raw)
    target = target_dir / name
    if not target.exists() or target.stat().st_size != len(raw):
        try:
            shutil.copyfile(source, target)
            os.chmod(target, 0o644)
        except OSError as exc:
            raise ImageUploadError("写入图床目录失败") from exc
    return base + name
