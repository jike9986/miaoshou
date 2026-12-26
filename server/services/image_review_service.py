from __future__ import annotations  # noqa: I001
import contextlib
import gc
import logging
import hashlib
import json
import re
import subprocess
import threading
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler
from core.config import get_settings
logger = logging.getLogger("aohuang.image_review")
OCR_TIMEOUT = 30
OCR_MAX_BYTES = 15 * 1024 * 1024
import os as _os  # noqa: E402, I001
OCR_CONCURRENCY = max(2, min(8, (_os.cpu_count() or 4)))
OCR_CACHE_VERSION = 3
ANALYZE_LIMIT = 20
ALLOWED_HOSTS = {
    "cbu01.alicdn.com", "img.alicdn.com", "gd1.alicdn.com", "gd2.alicdn.com",
    "gd3.alicdn.com", "gd4.alicdn.com", "img.chengji-inc.com",
    "earth-rt.chengji-inc.com", "static.chengji-inc.com",
}
ALLOWED_SUFFIXES = (".alicdn.com", ".chengji-inc.com", ".taobao.com", ".tmall.com")
OWN_IMAGE_HOSTS = {"aohuang888.com", "www.aohuang888.com"}
BLOCKED_HOSTS = {"localhost", "metadata.google.internal", "169.254.169.254"}
CHINESE = re.compile(r"[\u4e00-\u9fff]")
_SCRIPT = Path(__file__).with_name("windows_ocr.ps1")
def _is_private_host(host: str) -> bool:
    import ipaddress
    import socket
    if host in BLOCKED_HOSTS:
        return True
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except OSError:
        return False
    benchmark = ipaddress.ip_network("198.18.0.0/15")
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue
        if ip.version == 4 and ip in benchmark:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return True
    return False
def _cache_dir() -> Path:
    path = get_settings().data_dir / "images" / "ocr"
    path.mkdir(parents=True, exist_ok=True)
    return path
def _key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()
def allowed_source(url: str) -> bool:
    parts = urlsplit(str(url or ""))
    if parts.scheme != "https" or parts.username:
        return False
    host = (parts.hostname or "").lower()
    if not host or parts.port not in (None, 443):
        return False
    known = (host in ALLOWED_HOSTS or host in OWN_IMAGE_HOSTS
             or host.endswith(ALLOWED_SUFFIXES))
    if not known:
        return False
    return not _is_private_host(host)
FACTORY_PHRASES = (
    "厂家直销", "工厂直销", "源头工厂", "实力工厂", "工厂实拍", "工厂展示",
    "生产车间", "生产基地", "厂房展示", "厂家介绍", "工厂介绍", "公司简介",
    "招商加盟", "招收代理", "一件代发", "来图定制", "来样定制",
    "厂家", "工厂", "厂价", "出厂价", "货源", "拿货", "大量拿货", "批发",
    "诚招代理", "招代理", "代理加盟", "支持定制", "来样加工", "OEM", "ODM",
    "欢迎咨询", "联系电话", "客服电话", "扫码", "二维码", "微信号",
    "加微信", "微信", "WhatsApp", "Quality Assurance", "Best Price",
)
BRAND_WORDS = (
    "nike", "adidas", "puma", "reebok", "under armour", "new balance",
    "jordan", "yeezy", "converse", "vans", "asics", "skechers",
    "louis vuitton", "gucci", "chanel", "dior", "prada", "hermes",
    "burberry", "versace", "fendi", "balenciaga", "rolex", "cartier",
    "apple", "iphone", "ipad", "airpods", "samsung", "xiaomi", "huawei",
    "sony", "jbl", "bose", "beats", "dyson", "lego",
    "barbie", "disney", "marvel", "pokemon", "nintendo", "supreme",
    "耐克", "阿迪达斯", "香奈儿", "迪奥", "古驰", "爱马仕", "路易威登",
    "普拉达", "巴黎世家", "卡地亚", "劳力士",
)
PLATFORM_WORDS = (
    "1688", "taobao", "tmall", "lazada", "shopee", "amazon",
    "aliexpress", "alibaba", "shein", "shopify", "ebay", "wish",
    "pinduoduo", "jd.com", "淘宝", "天猫", "拼多多", "京东", "抖音",
    "一键代发", "代发",
)
ABSOLUTE_WORDS = (
    "terlaris", "terbaik", "paling murah", "paling bagus", "paling laku",
    "pilihan terbaik", "no.1", "no 1", "nomor 1", "nombor 1", "number 1",
    "number one", "best seller", "bestseller", "100% guaranteed",
    "最畅销", "最好", "第一品牌", "销量第一", "国家级", "世界级",
)
_FAKE_RATING = re.compile(r"\b5[.,]0\b\s*[★⭐]?|★★★★★", re.UNICODE)
_CHINESE_RUN = re.compile(r"[\u4e00-\u9fff]{3,}")
SIZE_CHART_PHRASES = (
    "尺码对照", "尺码表", "尺寸对照", "尺寸表", "尺码说明", "尺码参考",
    "如何测量", "测量方法", "脚长", "内长", "鞋码对照",
    "size chart", "size guide", "size table", "how to measure",
)
_SIZE_RUN = re.compile(r"(?:\b\d{2}\b[\s,，/\n]*){4,}")
def _brand_hit(text: str) -> str:
    lower = text.lower()
    for word in BRAND_WORDS:
        if re.search(r"[\u4e00-\u9fff]", word) or re.search(r"[^a-z0-9]", word):
            if word in lower:
                return word
        elif re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", lower):
            return word
    return ""
def _platform_hit(text: str) -> str:
    lower = text.lower()
    for word in PLATFORM_WORDS:
        if re.search(r"[\u4e00-\u9fff]", word) or re.search(r"[^a-z0-9]", word):
            if word in lower:
                return word
        elif re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", lower):
            return word
    return ""
def _absolute_hit(text: str) -> str:
    lower = text.lower()
    for word in ABSOLUTE_WORDS:
        if re.search(r"[\u4e00-\u9fff]", word) or re.search(r"[^a-z0-9]", word):
            if word in lower:
                return word
        elif re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", lower):
            return word
    if _FAKE_RATING.search(text):
        return "伪造评分徽章"
    return ""
def classify_text(text: str) -> dict[str, Any]:
    clean = re.sub(r"\s+", "", text or "")
    chinese = " ".join(CHINESE.findall(text or ""))
    if not clean:
        return {"action": "review", "reason": "图上没识别到文字，可保留或人工看图",
                "hasChinese": None, "chineseText": ""}
    brand = _brand_hit(text or "")
    if brand:
        return {"action": "remove", "reason": f"图上出现注册商标「{brand}」，无授权即品牌侵权",
                "hasChinese": bool(CHINESE.search(text or "")), "chineseText": chinese,
                "brandPhrases": [brand]}
    platform = _platform_hit(text or "")
    if platform:
        return {"action": "remove",
                "reason": f"图上出现他平台引流「{platform}」，平台明令禁止",
                "hasChinese": bool(CHINESE.search(text or "")), "chineseText": chinese,
                "platformPhrases": [platform]}
    lower = clean.lower()
    hits = [phrase for phrase in FACTORY_PHRASES if phrase.lower() in lower]
    if hits:
        return {"action": "remove", "reason": "疑似厂家宣传：" + "、".join(hits),
                "hasChinese": True, "chineseText": chinese, "factoryPhrases": hits}
    size_hits = [phrase for phrase in SIZE_CHART_PHRASES if phrase.lower() in lower]
    if size_hits or _SIZE_RUN.search(text or ""):
        return {"action": "remove",
                "reason": "疑似尺码对照图：" + ("、".join(size_hits) or "密集尺码数字"),
                "hasChinese": bool(CHINESE.search(text or "")), "chineseText": chinese,
                "sizeChartPhrases": size_hits}
    absolute = _absolute_hit(text or "")
    if absolute:
        return {"action": "remove",
                "reason": f"图上绝对化用语/荣誉标「{absolute}」，无法举证即虚假宣传",
                "hasChinese": bool(CHINESE.search(text or "")), "chineseText": chinese,
                "absolutePhrases": [absolute]}
    if set(CHINESE.findall(text or "")) == {"一"}:
        return {"action": "review",
                "reason": "仅识别到「一」，可能是尺码横线，请看图复核",
                "hasChinese": True, "chineseText": chinese}
    if _CHINESE_RUN.search(text or ""):
        return {"action": "translate", "reason": "识别到中文文案，发海外前必须翻译",
                "hasChinese": True, "chineseText": chinese}
    if CHINESE.search(text or ""):
        return {"action": "review",
                "reason": f"疑似单个汉字「{chinese[:6]}」，多为误读图案，请人工看图",
                "hasChinese": True, "chineseText": chinese}
    return {"action": "keep", "reason": "未识别到中文", "hasChinese": False,
            "chineseText": ""}
class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None
def _download_cache_path(url: str) -> Path:
    return _cache_dir() / f"{_key(url)}.image"
def _download(url: str) -> Path:
    import urllib.error
    import urllib.request
    directory = _cache_dir()
    image = directory / f"{_key(url)}.image"
    if image.exists() and image.stat().st_size > 0:
        return image
    request = urllib.request.Request(url, headers={"User-Agent": "AOHUANG-Image-Review/1.0"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=15) as response:  # noqa: S310 - host 已校验且禁跳转
            status = int(getattr(response, "status", 0) or response.getcode() or 0)
            if 300 <= status < 400:
                raise ValueError("图片地址发生重定向，已拒绝")
            content_type = str(response.headers.get("Content-Type") or "")
            if not content_type.startswith("image/"):
                raise ValueError("返回内容不是图片")
            raw = response.read(OCR_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if 300 <= int(getattr(exc, "code", 0) or 0) < 400:
            raise ValueError("图片地址发生重定向，已拒绝") from exc
        raise ValueError(
            f"图片下载失败（HTTP {getattr(exc, 'code', '?')}），可重试或看图复核") from exc
    if len(raw) > OCR_MAX_BYTES:
        raise ValueError("图片超过 15 MB，无法识别")
    image.write_bytes(raw)
    return image
OCR_MAX_EDGE = 1280
OCR_JPEG_QUALITY = 82
def _prepare_for_ocr(image: Path) -> Path:
    try:
        from PIL import Image
        with Image.open(image) as img:
            img = img.convert("RGB")
            width, height = img.size
            longest = max(width, height)
            if longest > OCR_MAX_EDGE:
                scale = OCR_MAX_EDGE / float(longest)
                img = img.resize(
                    (max(1, int(width * scale)), max(1, int(height * scale))),
                    Image.LANCZOS)
            compact = image.with_name(f"{image.stem}.ocr.jpg")
            img.save(compact, "JPEG", quality=OCR_JPEG_QUALITY, optimize=True)
            return compact
    except Exception as exc:  # noqa: BLE001 - 缩图失败退回原图
        logger.warning("OCR 预处理缩图失败，改用原图 %s：%s", image.name, exc)
        return image
def _script_path() -> Path:
    candidates = [_SCRIPT]
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        candidates.append(Path(bundle) / "services" / "windows_ocr.ps1")
    for path in candidates:
        if path.is_file():
            return path
    raise ValueError("缺少 windows_ocr.ps1（OCR 脚本未随程序发布），请看图复核")
_RAPIDOCR_ENGINE: Any = None
_RAPIDOCR_LOCK = threading.Lock()
_RAPIDOCR_RUN_LOCK = threading.Lock()
def _ocr_thread_limit() -> int:
    return max(1, int(_os.environ.get("AOHUANG_OCR_THREADS", "1") or 1))
def _rapidocr_engine() -> Any:
    global _RAPIDOCR_ENGINE
    if _RAPIDOCR_ENGINE is not None:
        return _RAPIDOCR_ENGINE
    with _RAPIDOCR_LOCK:
        if _RAPIDOCR_ENGINE is not None:
            return _RAPIDOCR_ENGINE
        from rapidocr import RapidOCR
        threads = _ocr_thread_limit()
        try:
            _RAPIDOCR_ENGINE = RapidOCR(params={
                "EngineConfig.onnxruntime.intra_op_num_threads": threads,
                "EngineConfig.onnxruntime.inter_op_num_threads": threads,
            })
            logger.info("RapidOCR 引擎已加载（线程数=%s）", threads)
        except Exception as exc:  # noqa: BLE001 - 参数名变了也不能让 OCR 完全不可用
            logger.warning("RapidOCR 线程数设置失败，退回默认：%s", exc)
            _RAPIDOCR_ENGINE = RapidOCR()
        logger.info("RapidOCR 引擎已加载（服务器端 OCR 后端）")
        return _RAPIDOCR_ENGINE
def _run_ocr_rapidocr(image: Path) -> dict[str, Any]:
    engine = _rapidocr_engine()
    compact = _prepare_for_ocr(image)
    try:
        with _RAPIDOCR_RUN_LOCK:
            result = engine(str(compact.resolve()))
            lines = [str(t) for t in (getattr(result, "txts", None) or [])
                     if str(t).strip()]
            del result
    finally:
        if compact != image:
            with contextlib.suppress(OSError):
                compact.unlink()
        gc.collect()
    return {"text": "\n".join(lines), "lines": lines, "version": OCR_CACHE_VERSION}
def _run_ocr(image: Path) -> dict[str, Any]:
    if sys.platform != "win32":
        return _run_ocr_rapidocr(image)
    script = _script_path()
    executable = "powershell.exe" if sys.platform == "win32" else "pwsh"
    process = subprocess.run(  # noqa: S603 - 固定参数，无 shell
        [executable, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(script), "-ImagePath", str(image.resolve())],
        capture_output=True, timeout=OCR_TIMEOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    raw = process.stdout or b""
    text = ""
    for encoding in ("utf-8-sig", "utf-8", "gbk", "cp936", "mbcs"):
        try:
            text = raw.decode(encoding)
            break
        except (UnicodeDecodeError, LookupError):
            continue
    if not text:
        text = raw.decode("utf-8", "replace")
    try:
        payload = json.loads(text or "{}")
    except json.JSONDecodeError:
        raise ValueError("本地 OCR 输出无法解析，请看图复核或重试") from None
    if process.returncode or not isinstance(payload.get("text"), str):
        raise ValueError("本地 OCR 未完成，请看图复核或重试")
    payload["version"] = OCR_CACHE_VERSION
    return payload
def recognize(url: str, *, retry: bool = False) -> dict[str, Any]:
    if not allowed_source(url):
        raise ValueError("该图片来源暂未接入本地识别（只支持 cbu01.alicdn.com 原图）")
    cached = _cache_dir() / f"{_key(url)}.json"
    if cached.exists() and not retry:
        try:
            data = json.loads(cached.read_text(encoding="utf-8"))
            if data.get("version") == OCR_CACHE_VERSION and isinstance(data.get("text"), str):
                return data
        except (OSError, ValueError):
            pass
    image = _download(url)
    result = _run_ocr(image)
    with contextlib.suppress(OSError):
        cached.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return result
def analyze_one(url: str, *, retry: bool = False) -> dict[str, Any]:
    try:
        result = recognize(url, retry=retry)
    except ValueError as exc:
        return {"action": "review", "reason": str(exc), "hasChinese": None,
                "chineseText": "", "text": "", "error": True}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        reason = f"本地 OCR 不可用（{type(exc).__name__}），请看图复核"
        return {"action": "review", "reason": reason,
                "hasChinese": None, "chineseText": "", "text": "", "error": True}
    return {**classify_text(str(result.get("text") or "")),
            "text": str(result.get("text") or ""), "error": False}
def analyze(images: Iterable[str], *, limit: int = ANALYZE_LIMIT, retry: bool = False,
            max_workers: int = OCR_CONCURRENCY,
            on_complete: Callable[[int, int], None] | None = None) -> list[dict[str, Any]]:
    selected = [str(url or "").strip() for url in images if str(url or "").strip()][:limit]
    unique = list(dict.fromkeys(selected))
    if not unique:
        return []
    prepared: dict[str, Path] = {}
    for url in unique:
        try:
            if not allowed_source(url):
                raise ValueError("该图片来源暂未接入本地识别")
            image = _download(url)
            prepared[url] = _prepare_for_ocr(image)
        except Exception as exc:  # noqa: BLE001 - 单张下载失败不影响其他
            logger.warning("OCR 取图失败 %s：%s", url[:80], exc)
    results: dict[str, dict[str, Any]] = {}
    if prepared:
        from services import ocr_runner
        paths = list(dict.fromkeys(str(p) for p in prepared.values()))
        raw = ocr_runner.run_ocr_batch([Path(p) for p in paths])
        by_path = {str(p): url for url, p in prepared.items()}
        for path, payload in raw.items():
            url = by_path.get(str(path))
            if not url or not isinstance(payload, dict):
                continue
            text = str(payload.get("text") or "")
            results[url] = {**classify_text(text), "text": text,
                            "error": bool(payload.get("error"))}
    for index, url in enumerate(unique, 1):
        results.setdefault(url, {"action": "review",
                                 "reason": "本地 OCR 未完成，请看图复核",
                                 "hasChinese": None, "chineseText": "",
                                 "text": "", "error": True})
        if on_complete:
            on_complete(index, len(unique))
    for url, path in prepared.items():
        try:
            original = _download_cache_path(url)
            if path != original:
                path.unlink(missing_ok=True)
        except OSError:
            pass
    return [{"index": index, "url": url, **results.get(url, {})}
            for index, url in enumerate(selected, 1)]
def check_local_file(path: Path, *, retry: bool = False) -> dict[str, Any]:
    try:
        if not Path(path).is_file():
            raise ValueError("结果图文件不存在")
        cached = _cache_dir() / f"local-{_key(str(Path(path).resolve()))}.json"
        if cached.exists() and not retry:
            try:
                data = json.loads(cached.read_text(encoding="utf-8"))
                if data.get("version") == OCR_CACHE_VERSION and isinstance(data.get("text"), str):
                    return {**classify_text(str(data.get("text") or "")),
                            "text": str(data.get("text") or ""), "error": False}
            except (OSError, ValueError):
                pass
        result = _run_ocr(Path(path))
        with contextlib.suppress(OSError):
            cached.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    except ValueError as exc:
        return {"action": "review", "reason": str(exc), "hasChinese": None,
                "chineseText": "", "text": "", "error": True}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        return {"action": "review",
                "reason": f"本地 OCR 不可用（{type(exc).__name__}），请看图复核",
                "hasChinese": None, "chineseText": "", "text": "", "error": True}
    text = str(result.get("text") or "")
    return {**classify_text(text), "text": text, "error": False}
def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {"keep": 0, "translate": 0, "review": 0}
    for row in rows:
        action = str(row.get("action") or "review")
        counts[action] = counts.get(action, 0) + 1
    return {
        "total": len(rows),
        "keep": counts.get("keep", 0),
        "translate": counts.get("translate", 0),
        "review": counts.get("review", 0),
        "withChinese": sum(1 for row in rows if row.get("hasChinese") is True),
        "errors": sum(1 for row in rows if row.get("error")),
    }
