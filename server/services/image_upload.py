"""把本地图片传到公开 HTTPS 图床（移植自老项目 src/image_upload.py）。

老版 `POST /api/upload-size-chart` 的真实链路是：
    读字节 → 校验类型 → 存临时文件 → upload_image() → 得到图床 URL → 记成书签
新版之前只做了最后一步「登记 URL」，所以界面上只能贴地址、不能选文件。
这里把上传补上，口径与老版一致：

  · 优先走 IMAGE_UPLOAD_URL（HTTP multipart），未配置则走 SFTP
  · SFTP 默认 host / 远程目录 / 公开前缀与老版完全相同，指向同一个图床
  · 凭据从环境变量读，缺省回落到桌面「雨云.txt」前两行（用户名 / 密码）
  · 任何异常都只报中文短语，绝不把凭据写进异常或日志

安全边界（沿用老版）：
  · 远程目录必须以 / 开头且不含 ..
  · 公开前缀必须是 HTTPS、不含账号密码、以 / 结尾
  · 返回的 URL 不接受 localhost / 内网地址
"""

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
    """上传失败。message 是可以直接展示给用户的中文短语。"""


# 尺码图上限 8 MB（老版 SIZE_CHART_UPLOAD_LIMIT）
SIZE_CHART_UPLOAD_LIMIT = 8 * 1024 * 1024

DEFAULT_SFTP_HOST = "38.95.75.47"
# 图床分两个区（负责人 2026-11-09 定）：
#   · auto-temp  自动化处理产生的临时图，14 天后自动清理
#   · products   已入库成品仓的商品图，长期保留
# 分成两个目录而不是靠数据库标记，是因为清理要能**按目录删文件**：
# 混在一个目录里每次清理都得扫全库反查引用，图一多就慢了。
DEFAULT_SFTP_REMOTE_DIR = "/var/www/tk-product-automation/auto-temp"
DEFAULT_SFTP_PUBLIC_BASE = "https://aohuang888.com/tk-product-automation/auto-temp/"
# 成品仓分区
PRODUCT_REMOTE_DIR = "/var/www/tk-product-automation/products"
PRODUCT_PUBLIC_BASE = "https://aohuang888.com/tk-product-automation/products/"
# 临时图保留天数
AUTO_TEMP_RETENTION_DAYS = 14

def _zone_paths(zone: str) -> tuple[str, str, str, str]:
    """按分区取 (远程/本地目录, 公开前缀, 本地目录环境变量名, 公开前缀环境变量名)。

    zone: "auto"（自动化临时）或 "product"（成品仓）。
    """
    if zone == "product":
        return (PRODUCT_REMOTE_DIR, PRODUCT_PUBLIC_BASE,
                "AOHUANG_IMAGE_PRODUCT_DIR", "AOHUANG_IMAGE_PRODUCT_BASE")
    return (DEFAULT_SFTP_REMOTE_DIR, DEFAULT_SFTP_PUBLIC_BASE,
            "AOHUANG_IMAGE_LOCAL_DIR", "AOHUANG_IMAGE_LOCAL_BASE")

def image_type(raw: bytes) -> tuple[str, str]:
    """按魔数判真实类型，返回 (mime, extension)。判不出就报错。"""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", "webp"
    raise ImageUploadError("请选择 PNG、JPEG 或 WebP 图片")


def _sftp_credentials() -> tuple[str, str, str, int]:
    """读 SFTP 凭据。异常里只给短语，不回显任何凭据内容。"""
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
    """文件名安全化：不合法就用内容 sha256 命名，扩展名限定在白名单里。"""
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
            # 只把解析失败算掉，不能在 try 里 raise：
            # ImageUploadError 继承 ValueError，会被自己的 except 吞掉，
            # 172.16.0.0/12 这段私网就漏过去了（真实回归）。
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
    """POST multipart 到 IMAGE_UPLOAD_URL，取回图片地址。"""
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
    """SFTP 上传：先写隐藏临时名，校验大小后再改名，避免半截文件被访问。"""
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
            # 同名同大小：内容相同，直接丢弃临时文件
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
            # 临时文件删不掉不影响上传结果，静默放过（原来就是 except: pass）
            with contextlib.suppress(OSError):
                sftp.remove(temporary_path)
        if sftp is not None:
            sftp.close()
        client.close()
    return _public_url(public_base + filename)


def cleanup_auto_temp(*, days: int = AUTO_TEMP_RETENTION_DAYS, dry_run: bool = False,
                      referenced: set[str] | None = None) -> dict[str, Any]:
    """清理临时区超过 N 天的图片，返回统计。

    负责人 2026-11-09 定：自动化临时图保留 14 天，每天清理一次。

    两道保险，缺一都不能删：
      1. 文件 mtime 必须早于 cutoff（默认 14 天前）。刚上传/刚搬进来的图
         一定比 cutoff 新，不会被删。
      2. referenced 里的文件名（数据库里任何商品正在引用的图）一律跳过。
         必须有这道：入库搬运失败时商品仍指向临时区地址，只按时间删
         就会把在售商品的图删掉，商品变挂图。

    只扫临时区（auto-temp）；成品区（products）连目录都不碰。
    """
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
    """数据库里任何商品正在引用的临时区图片文件名。

    清理前必须拿到这份清单：入库时把图搬到成品区**失败**的商品仍指向
    临时区地址（搬运失败不阻断入库），只按时间删会把在售商品的图删掉。

    ## 2026-12-01 事故：漏了 colorMap，删掉 413 张在用的图
    #
    # 负责人：「这些图片是不是丢失了，为什么上传妙手发布都没有报错了」
    # —— 妙手发布报「获取图片失败」，几百件商品的主图全是 404。
    #
    # 根因：这个函数原来只扫 4 个字段（imgUrls / notes / skuPropertyList /
    # sizeChart），**完全没扫 `colorMap`**。而 `colorMap` 里存着每个颜色的
    # 主图和图集（`colorMap.<颜色>.imgUrls` / `.imgUrl`），是真实在用的引用。
    #
    # 于是那些图既没被「引用保护」拦下，又过了 14 天保留期 ——
    # 20:09:53 那轮清理直接删了 413 张（80 MB），全是在售商品的图。
    #
    # 教训：**白名单式扫字段必然漏**。改为整份 payload 递归扫描：
    # 任何字符串里出现临时区地址就记为引用，宁可多留（清理只是省磁盘），
    # 不可错删（删了就是商品挂图、发布失败、要重爬重翻）。
    """
    from models.product import Product

    auto_dir, auto_base, _l, _b = _zone_paths("auto")
    names: set[str] = set()
    base = auto_base.rstrip("/") + "/"

    def _collect(value: Any) -> None:
        text = str(value or "").strip()
        if not text or base not in text:
            return
        # 一个字符串里可能拼了多个地址（notes 是富文本），全部提取
        for chunk in text.split(base)[1:]:
            name = chunk.split("?")[0].split('"')[0].split("'")[0]
            name = name.split()[0] if name.split() else ""
            if name and "/" not in name and "." in name:
                names.add(name)

    def _walk(node: Any, depth: int = 0) -> None:
        # 递归整份 payload：字典键、数组元素、字符串都扫。
        # depth 上限防异常深的脏数据把递归打爆。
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
        # 商品行上的独立字段也可能指着临时区（封面、图片列表）
        _collect(getattr(row, "cover", None))
        images = getattr(row, "images", None)
        if isinstance(images, list):
            for url in images:
                _collect(url)
    return names




# --- 成品图优化：转 JPEG + 生成缩略图 -----------------------------------
#
# 背景（负责人 2026-11-18）：
#   · 图床里 1,067 张商品图存成了 PNG，单张最大 3.8 MB —— PNG 是无损格式，
#     为截图设计，照片用它纯属浪费。同尺寸 JPG 只有它的 1/20。
#   · 列表页一张卡片显示 200×200，却加载 654 KB 原图，一页 20 件 = 13 MB 流量。
#   · 用户看的是软件里的列表，这些图全走服务器带宽。
#
# 做法：只在「临时库 → 成品库」搬文件时转一次。
#   · 不在翻译前转：翻译 API 返回什么格式不确定，前面转了可能白转；
#   · 不在前端转：原图必须保真，发布到妙手用的就是原图。
#
# 缩略图放 products/thumbs/ 子目录，不另建顶级目录 —— 公开前缀不用改两套。
PRODUCT_JPEG_QUALITY = 92      # 原图转码质量，视觉无损
THUMB_MAX_SIDE = 200           # 缩略图最长边（列表卡片 200×200）
THUMB_JPEG_QUALITY = 82        # 缩略图质量
THUMB_SUBDIR = "thumbs"
# 详情页中等尺寸图。负责人 2026-11-19 明确「我都是给国内用户用的」：
# 服务器在香港，跨境带宽是瓶颈，而详情页平均要加载 15 张原图（平均 216 KB）
# ＝ 3.3 MB 一件。900px 够看清商品，体积只有原图的 1/3 左右。
# 大图查看器仍然用原图，这里只服务详情页的画廊和抽屉主图。
MID_MAX_SIDE = 900
MID_JPEG_QUALITY = 80
MID_SUBDIR = "mid"


def _flatten_alpha(image: Any) -> Any:
    """把带透明通道的图合成到白底上。

    直接转 RGB 会把透明区域填成黑色，商品图背景就毁了（白底变黑底）。
    image_service._shrink 里有一份同样的逻辑，这里复用同一个思路。
    """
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
    """把 PIL Image 编码成 JPEG 字节。"""
    import io

    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality, optimize=True,
                progressive=True)
    return buffer.getvalue()


def optimize_product_image(raw: bytes) -> tuple[bytes, str]:
    """把原图转成 JPEG；返回 (字节, 扩展名)。已经是 JPEG 的原样返回。

    **永不失败**：Pillow 没装、图损坏、转完反而更大 —— 一律返回原字节，
    让入库继续。图片优化不能把商品入库搞挂。
    """
    if not raw:
        return raw, ""
    # 已经是 JPEG 的不重复压 —— 二次压缩只会掉画质，省不下多少体积
    if raw.startswith(b"\xff\xd8\xff"):
        return raw, ".jpg"
    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(raw)) as image:
            image.load()
            converted = _flatten_alpha(image)
            encoded = _encode_jpeg(converted, PRODUCT_JPEG_QUALITY)
        # 转完更大就保留原样（小图/已高度压缩的图会这样）
        if len(encoded) >= len(raw):
            return raw, ""
        return encoded, ".jpg"
    except Exception as exc:  # noqa: BLE001 - 优化失败绝不阻断入库
        logger.warning("商品图转 JPEG 失败（保留原格式）：%s", str(exc)[:120])
        return raw, ""


def make_thumbnail(raw: bytes) -> bytes | None:
    """生成最长边 THUMB_MAX_SIDE 的 JPEG 缩略图；失败返回 None。"""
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
    """生成最长边 MID_MAX_SIDE 的 JPEG 中等图；失败返回 None。"""
    if not raw:
        return None
    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(raw)) as image:
            image.load()
            converted = _flatten_alpha(image)
            # 本来就比 900 小的图不放大：放大只会变糊还更大
            if max(converted.size) > MID_MAX_SIDE:
                converted.thumbnail((MID_MAX_SIDE, MID_MAX_SIDE), Image.LANCZOS)
            return _encode_jpeg(converted, MID_JPEG_QUALITY)
    except Exception as exc:  # noqa: BLE001 - 中等图失败不影响原图
        logger.warning("生成中等图失败：%s", str(exc)[:120])
        return None


def mid_url_of(url: str) -> str:
    """成品区图片地址 → 对应的中等图地址；非成品区返回空串。

    https://.../products/abc.jpg → https://.../products/mid/abc.jpg
    前端取不到就回退原图（RemoteImage 的 fallbackSrc）。
    """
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
    """成品区图片地址 → 对应缩略图地址；非成品区返回空串。

    https://.../products/abc.jpg → https://.../products/thumbs/abc.jpg
    前端拿这个字段做 src，取不到就回退原图。
    """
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
    """把临时区的图搬到成品区，返回新的公开地址。

    为什么要真的搬文件而不是只改数据库标记：临时区 14 天后按目录整批清理，
    只改标记的话成品商品的图会在清理时被一起删掉，商品全变挂图。
    同一份内容在成品区已存在时直接复用，不重复占用空间。
    """
    text = str(url or "").strip()
    if not text or not text.startswith("https://"):
        return url
    auto_dir, auto_base, _local_env, _base_env = _zone_paths("auto")
    product_dir, product_base, _pl, _pb = _zone_paths("product")
    # 已经在成品区（或别的地址）就不动
    if not text.startswith(auto_base):
        return url
    name = text[len(auto_base):]
    if not name or "/" in name:
        return url

    local_auto = os.environ.get("AOHUANG_IMAGE_LOCAL_DIR", "").strip().rstrip("/")
    local_product = os.environ.get("AOHUANG_IMAGE_PRODUCT_DIR", "").strip().rstrip("/")
    if not local_product and local_auto:
        local_product = re.sub(r"(/?)auto-temp/?$", r"\1products", local_auto)

    # 本机模式：直接处理并写入成品区
    if local_auto and local_product:
        from pathlib import Path as _Path  # noqa: I001

        source = _Path(local_auto) / name
        if not source.is_file():
            # 临时区源文件已经不在（上一轮搬运搬走了原文件、或已被 14 天清理），
            # 但成品区可能已经有同一份内容 —— 那种情况只需把地址改过来。
            #
            # 2026-11-19 实测：成品仓 95 件商品的图都是这个状态。
            # 入库时文件搬成功了（promote_to_product_zone 里 source.unlink()
            # 删掉了临时区原件），但 payload 里的 URL 没跟着换
            # —— 因为 promote_payload_images 遍历 SKU 图时用的是
            # `item.get("imgUrl")`，而那个函数返回的字典里没有这个 key，
            # 循环体从来没执行过。文件在 products、地址还指着 auto-temp。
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

        # 成品图统一转 JPEG + 生成缩略图（负责人 2026-11-18）
        optimized, new_ext = optimize_product_image(raw)
        stem = name.rsplit(".", 1)[0]
        final_name = f"{stem}{new_ext}" if new_ext else name
        target = _Path(local_product) / final_name
        target.parent.mkdir(parents=True, exist_ok=True)

        # 原图：内容不同才写（重复入库不重复写盘）
        try:
            if not target.exists() or target.read_bytes() != optimized:
                target.write_bytes(optimized)
                os.chmod(target, 0o644)
        except OSError:
            return url          # 写不进去就保留临时地址，至少图还在

        # 派生图：缩略图（列表页）+ 中等图（详情页）。
        # 两个都是「有就用、没有前端回退原图」，失败不影响入库主流程。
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

        # ## 临时区原文件暂时不删（2026-12-15）
        #
        # 原来这里 `source.unlink()`。问题：`image_store` 存图用的是**内容哈希**
        # 文件名（`store-<digest>.jpg`），同一张图在多个商品之间共享 ——
        # 商品 A 入库（promote）删掉 auto-temp 原件时，还停在自动化结果里的
        # 商品 B 仍指着 auto-temp URL → 404。
        #
        # 实测 product 1081（未入成品仓库）有 5 张 store-*.jpg 404，
        # 而同名文件在 products/ 里好好的 —— 被 1089 的 promote 删了。
        #
        # 现在保留原件；真占用空间时由每日清理按「数据库是否还引用」决定，
        # 被引用的（含 1081 这种还在自动化结果里的）会自动跳过。
        # 删源文件是纯优化，不能以「让别的商品挂图」为代价。
        _ = (new_ext, target)

        return product_base + final_name
    # 远程模式：用 SFTP 读回来再传到成品区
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
                    # 与本地模式保持一致：先转 JPEG 再传，否则新商品在这里绕过优化
                    raw = local.read_bytes()
                    optimized, new_ext = optimize_product_image(raw)
                    stem = name.rsplit(".", 1)[0]
                    staged = Path(tmp) / (f"{stem}{new_ext}" if new_ext else name)
                    if staged != local:
                        staged.write_bytes(optimized)
                    new_url = upload_image(staged, timeout=timeout, zone="product")
                    # 派生图：upload_image 只会传到分区根目录，这里单独放子目录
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
    """如果这个地址在临时区，返回文件名；否则空串。"""
    auto_dir, auto_base, _l, _b = _zone_paths("auto")
    text = str(url or "").strip()
    if text.startswith(auto_base):
        name = text[len(auto_base):]
        if name and "/" not in name:
            return name
    return ""


def zone_equivalent(left: str, right: str) -> bool:
    """两个图片地址是否指向同一份文件（允许一个在临时区、一个在成品区）。

    入库会把图从 auto-temp 搬到 products，URL 随之改变；而 ImageJob.source_url
    记的是提交翻译时的旧地址。两边分区不同但文件名相同时，它们是同一张图，
    必须视为等价，否则译文图写回会匹配不上（2026-11-09 实测：
    apply_image_results 的 replacements 按 source_url 精确匹配，搬完就失配）。
    """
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
    """确保成品区某张图有 thumbs/ 和 mid/ 派生图；缺就补生成。

    幂等且静默：已有的跳过，失败只记日志 —— 派生图是性能优化，
    不能因为它让入库失败。
    """
    global _DERIVED_DONE
    try:
        text = str(url or "").strip()
        if not text:
            return
        # 注意：`_zone_paths()` 的第 3 个返回值是**环境变量名**
        # （"AOHUANG_IMAGE_PRODUCT_DIR"），不是路径。真正的本地目录要从
        # 环境变量读出来 —— 直接拿名字当目录会拼出
        # "AOHUANG_IMAGE_PRODUCT_DIR/xxx.jpg" 这种不存在的路径，
        # is_file() 恒为 False，派生图一个都生不出来。
        _dir, product_base, _local_env, _b = _zone_paths("product")
        if not text.startswith(product_base):
            return
        local_product = os.environ.get(_local_env, "").strip().rstrip("/")
        if not local_product:
            # 没配本地目录说明走的是远程模式，这条路不负责（远程搬运在
            # promote_to_product_zone 里另有处理）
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
        # 只有真写成了才记进缓存：先前放在函数开头，一旦中途失败
        # （比如路径算错）这个 stem 就被永久标记「处理过」，之后永远不再补
        _DERIVED_DONE.add(stem)
    except Exception as exc:  # noqa: BLE001
        logger.warning("补生成派生图失败（不影响主流程）：%s", str(exc)[:120])


# 同一进程内已经确认过派生图存在的 stem 缓存，避免反复 stat 磁盘
_DERIVED_DONE: set[str] = set()


def promote_payload_images(payload: dict[str, Any]) -> dict[str, Any]:
    """把商品 payload 里所有临时区图片搬到成品区（入库时调用）。

    覆盖四处：主图、详情图、SKU 图、尺码图。任何一处搬不动就保留原地址，
    不会让商品入库失败。
    """
    from services import pre_save_check, warehouse_service

    report = {"moved": 0, "failed": 0}
    if not isinstance(payload, dict):
        return report

    # 本次搬运产生的「旧地址 → 新地址」映射（2026-12-07）。
    #
    # ## 为什么需要它：白名单式替换必然漏
    #
    # `promote_to_product_zone()` 把文件搬进成品区后会**删掉临时区原件**
    # （`source.unlink()`）。所以「URL 有没有跟着换」直接决定商品挂不挂图：
    # 漏掉任何一处引用，那处就永久 404。
    #
    # 现场（2026-12-07 负责人：「成品仓库采集到妙手采集箱，为什么里面的图片
    # 全部是裂图」）：nginx 日志里 98 个 auto-temp 图片 404，请求方是阿里云
    # 的妙手抓图机；而那 98 个文件**在 products/ 里都好好地存在**。
    # 也就是文件搬成功了、地址没换 —— 26 件成品仓商品的引用停在临时区。
    #
    # 历史上已经踩过两次同类坑（本文件 2026-11-19 的 SKU 图、
    # 2026-12-01 的 colorMap），每次都是「再补一个字段」。补到第 5 个字段
    # 还是可能漏第 6 个（payload 结构由妙手决定，我们无法穷举）。
    #
    # 所以改成双保险：
    #   1. 保留下面按字段的精确替换（它知道每个字段的语义）；
    #   2. 最后再对**整份 payload 递归做字符串替换**，用本次收集到的映射
    #      把所有残留的旧地址换掉。这一层不依赖字段名，任何嵌套结构都覆盖。
    _renames: dict[str, str] = {}

    def _swap(url: str) -> str:
        # 只处理「确实在临时区」的地址。上游地址（cbu01 等）和已经在成品区的
        # 一律原样返回 —— 碰它们会把 payload 里的图片地址改成别的东西，
        # 下游按原地址做的替换/比对全部失配（2026-11-09 实测：
        # probe_img_wire 的 imageApplied 归零）。
        if not auto_temp_name(url):
            # 已经在成品区但可能缺派生图 —— 补齐（幂等，有就跳过）。
            #
            # 为什么必须在这里做：派生图原来只在 promote_to_product_zone()
            # 里生成，那只在「首次搬进成品区」时跑一次。先入库、派生图机制
            # 后来才上线的图就永远没有缩略图（2026-11-24 实测：3060 处图片里
            # 203 处缺 thumbs/mid，尺码图 221/222 全缺）。
            _ensure_derived(url)
            return url
        new = promote_to_product_zone(url)
        if new and new != url:
            report["moved"] += 1
            _renames[url] = new          # 记下来，末尾做整份 payload 兜底替换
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

    # SKU 图：按 `sku_image_sources` 给出的地址做映射替换。
    #
    # **2026-11-19 修**：这里原来写的是
    #     for item in sku_image_sources(payload):
    #         for field in ("imgUrl", "imageUrl", "image"):
    #             if item.get(field): item[field] = _swap(...)
    # —— `sku_image_sources` 返回的是 {path, kind, url, propertyIndex, ...}，
    # 里面**没有** imgUrl/imageUrl/image 这些 key，`item.get(field)` 恒为 None，
    # 循环体从来没执行过。SKU 图一张都没搬过。
    # 后果：95/180 件成品仓商品的 SKU 图 URL 停在 auto-temp 临时区，
    # 而那个目录 14 天自动清理 —— 到点商品图全部变挂图。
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

    # colorMap：颜色名 → {imgUrl, imgUrls[]}（或直接是 URL 字符串）。
    #   {"红色": {"imgUrl": "…", "imgUrls": ["…"]}, "蓝色": "…"}
    # 这个字段原来完全没被搬运覆盖 —— 实测 #511 搬走 24 处后还剩 8 处全在这里，
    # 14 天后临时区清理，这些颜色图就全挂。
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

    # ## 兜底：整份 payload 递归替换（2026-12-07）
    #
    # 上面按字段的替换覆盖了我们已知的 5 个位置，但 payload 的结构由妙手
    # 决定，随时可能多出第 6 个放图地址的字段。而 `promote_to_product_zone`
    # 已经把临时区原件删了 —— 漏一处就是一处永久 404（妙手抓图机拿到 404，
    # 采集箱里显示裂图）。
    #
    # 这里用本次真正发生的 `旧地址 → 新地址` 映射，对整份 payload 做递归
    # 字符串替换：不认字段名，任何嵌套的对象/数组/字符串都会被扫到。
    # 只替换「确实搬过的地址」，其它（上游 cbu01 地址、已在成品区的）原样不动。
    if _renames:
        _rewrite_all(payload, _renames)
    return report


def _rewrite_all(node: Any, renames: dict[str, str], depth: int = 0) -> Any:
    """把 node 里所有出现过的旧地址换成新地址（递归，原地改）。

    只做字符串级 `str.replace`，不理解结构 —— 这正是它的价值：
    无论 payload 怎么嵌套、字段叫什么，只要里面写着那个旧地址就会换掉。
    """
    if depth > 24:                      # 防御异常深的结构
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
    """把本地图片传到图床，返回公开 HTTPS 地址。

    zone: "auto"（自动化临时图，14 天清理）或 "product"（成品仓，长期保留）。

    三种模式（按优先级）：
      1. AOHUANG_IMAGE_LOCAL_DIR —— 图床就在本机时直接复制文件，最快
         （服务器端部署用这个：/var/www/... 就是 nginx 的静态目录）
      2. IMAGE_UPLOAD_URL —— 走 HTTP 上传接口
      3. SFTP —— 默认，需要凭据文件
    """
    source = Path(path)
    if not source.is_file():
        raise ImageUploadError("图片文件无法读取")

    remote_dir, public_base, local_env, base_env = _zone_paths(zone)
    # 1) 本地目录模式：图床目录就在这台机器上
    local_dir = os.environ.get(local_env, "").strip()
    if not local_dir and zone == "product":
        # 成品区没单独配目录时，跟着自动化区推导：把末尾的 auto-temp 换成 products。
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
    """把图片复制到本机图床目录，返回公开地址。"""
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
