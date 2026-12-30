from __future__ import annotations
APP_NAME = "奥皇上品"
APP_NAME_EN = "AOHUANG Listing"
SERVER_NAME = "aohuang-listing-server"
def _package_version() -> str:
    import json
    from pathlib import Path
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "package.json"
        if not candidate.is_file():
            continue
        try:
            value = str(json.loads(candidate.read_text(encoding="utf-8")).get("version") or "")
        except (OSError, ValueError):
            continue
        if value:
            return value
    return "0.1.119"
APP_VERSION = _package_version()
UPDATE_MANIFEST_URL = "https://aohuang888.com/miaoshou-downloads/version.json"
UPDATE_HOST_WHITELIST = {
    "aohuang888.com",
    "www.aohuang888.com",
    "aohuang888.xyz",
    "www.aohuang888.xyz",
}
UPDATE_CHANNEL = "stable"
SITE_LANGUAGES: dict[str, list[str]] = {
    "MY": ["ms", "en"],
    "SG": ["en", "zh"],
    "PH": ["en"],
    "TH": ["th"],
    "VN": ["vi"],
    "ID": ["id"],
}
SITE_NAMES = {
    "MY": "马来西亚",
    "SG": "新加坡",
    "PH": "菲律宾",
    "TH": "泰国",
    "VN": "越南",
    "ID": "印尼",
}
SUPPORTED_LANGUAGES = ["ms", "en", "th", "vi", "id", "zh"]
LANGUAGE_LABELS = {
    "ms": "马来语",
    "en": "英语",
    "th": "泰语",
    "vi": "越南语",
    "id": "印尼语",
    "zh": "简体中文",
    "zh-tw": "繁体中文",
}
MAIN_IMAGE_LIMIT = 9
DETAIL_IMAGE_LIMIT = 9
DETAIL_IMAGE_HARD_LIMIT = 30
IMAGE_CONCURRENCY = 1000
COLLECT_BOX_MAX_ITEMS = 100
COLLECT_BOX_PAGE_MAX = 100
COLLECT_BOX_UPSTREAM_PAGE = 500
WAREHOUSE_MAX_ITEMS = 2000
NEAR_LIMIT_RATIO = 0.8
PUBLISH_MAX_ITEMS = 200
TITLE_MIN_LENGTH = 25
TITLE_MAX_LENGTH = 255
WORD_LIMIT = 500
UNIT_MILLIYUAN = 24
IMAGE_BUDGET_MILLIYUAN = 100000
IMAGE_MAX_BYTES = 15 * 1024 * 1024
IMAGE_MODEL = "gpt-image-2.6"
IMAGE_SIZES = ("1:1", "16:9", "9:16")
IMAGE_RATE_LIMITS = {"minute": 600, "hour": 6000, "day": 60000}
GROUP_COLORS = ("slate", "rose", "amber", "emerald", "sky", "violet")
GROUP_COLOR_DEFAULT = "slate"
FREQUENCIES = ("once", "daily", "weekly", "monthly", "range")
SCHEDULE_MAX_RANGE_DAYS = 180
SCHEDULE_MAX_ATTEMPTS_PER_DAY = 3
MIAOSHOU_SHOP_PAGE_SIZE = 100
MIAOSHOU_COLLECT_PAGE_SIZE = 20
UPSTREAM_PACE_SECONDS = 0.90
UPSTREAM_PACE_MAX_SECONDS = 1.5
UPSTREAM_PACE_MIN_SECONDS = 0.55
UPSTREAM_RATE_LIMIT_RETRIES = 5
UPSTREAM_RATE_LIMIT_BACKOFF = 1.5
GATEWAY_RETRIES = 5
GATEWAY_RETRY_BACKOFF = 1.5
GATEWAY_RETRY_BACKOFF_MAX_SECONDS = 24.0
BREAKER_FAIL_THRESHOLD = 3
BREAKER_COOLDOWN_SECONDS = 60.0
GATEWAY_FAIL_THRESHOLD = 3
GATEWAY_COOLDOWN_SECONDS = 30.0
GATEWAY_COOLDOWN_MAX_SECONDS = 300.0
CARRIER_ITEM_RETRY_ROUNDS = 3
CARRIER_ITEM_RETRY_PAUSE_SECONDS = 20.0
HEALTH_INTERVAL_MS = 200
SLOW_REQUEST_MS = 800
CATEGORY_STALE_SECONDS = 7 * 86400
