MALAY_COLORS = {
    "hitam": "Black", "putih": "White", "kelabu": "Grey", "kelabu tua": "Dark Grey",
    "merah": "Red", "merah jambu": "Pink", "merah tua": "Dark Red",
    "biru": "Blue", "biru tua": "Dark Blue", "biru muda": "Light Blue",
    "biru langit": "Sky Blue", "hijau": "Green", "hijau tua": "Dark Green",
    "hijau muda": "Light Green", "kuning": "Yellow", "oren": "Orange",
    "jingga": "Orange", "ungu": "Purple", "violet": "Purple",
    "perang": "Brown", "coklat": "Brown", "cokelat": "Brown",
    "koko": "Brown", "kopi": "Brown", "emas": "Gold", "perak": "Silver",
    "kelabu perak": "Silver", "krim": "Cream", "krem": "Cream",
    "kuning air": "Beige", "pasir": "Beige", "beige": "Beige",
    "aprikot": "Apricot", "peach": "Peach", "pudin": "Pudding",
    "matcha": "Matcha", "kunyit": "Turmeric", "aurora": "Aurora",
    "lagoon": "Lagoon", "milan": "Milan", "bluesingle": "Blue",
    "gunabiru": "Blue", "rosered": "Rose Red", "rose": "Rose",
    "putih hitam": "Black White", "hitam putih": "Black White",
    "putih biru": "White Blue", "putih merah jambu": "White Pink",
    "hitam kelabu": "Black Grey", "hitam ungu": "Black Purple",
    "biru hitam": "Blue Black", "merah hitam": "Red Black",
    "stoking": None, "stokin": None, "socks": None, "socksn": None,
    "empat roda": None, "model stand": None, "model boleh": None,
    "boleh tang": None, "kipas yang": None, "kain atas": None,
    "warna kamu": None, "warna koko": "Brown", "berwarna": None,
    "bogel": None, "tepung aka": None, "flip-flops": None,
    "dz-g-pezip": None,
}
_COLOR_KEYS = sorted(
    (k for k, v in MALAY_COLORS.items() if v),
    key=len, reverse=True,
)
ENGLISH_COLORS = {
    "black": "Black", "white": "White", "grey": "Grey", "gray": "Grey",
    "red": "Red", "pink": "Pink", "blue": "Blue", "green": "Green",
    "yellow": "Yellow", "orange": "Orange", "purple": "Purple",
    "brown": "Brown", "gold": "Gold", "silver": "Silver", "cream": "Cream",
    "beige": "Beige", "khaki": "Khaki", "navy": "Navy", "maroon": "Maroon",
    "apricot": "Apricot", "peach": "Peach", "matcha": "Matcha",
    "violet": "Purple", "rose": "Rose", "coffee": "Brown",
    "army": "Army Green", "olive": "Olive",
}
_ZH_COLOR_MAP: dict[str, dict[str, str]] = {
    "玫瑰金": {"ms": "Emas Ros", "en": "Rose Gold"},
    "荧光绿": {"ms": "Hijau Neon", "en": "Neon Green"},
    "荧光黄": {"ms": "Kuning Neon", "en": "Neon Yellow"},
    "海军蓝": {"ms": "Biru Tua", "en": "Navy Blue"},
    "象牙白": {"ms": "Putih Gading", "en": "Ivory White"},
    "奶油白": {"ms": "Putih Krim", "en": "Cream White"},
    "香槟金": {"ms": "Emas Champagne", "en": "Champagne Gold"},
    "天空蓝": {"ms": "Biru Langit", "en": "Sky Blue"},
    "草坪绿": {"ms": "Hijau Rumput", "en": "Grass Green"},
    "巧克力": {"ms": "Coklat", "en": "Chocolate"},
    "卡其色": {"ms": "Khaki", "en": "Khaki"},
    "深紫色": {"ms": "Ungu Tua", "en": "Dark Purple"},
    "淡紫色": {"ms": "Ungu Muda", "en": "Light Purple"},
    "浅灰色": {"ms": "Kelabu Muda", "en": "Light Grey"},
    "暗灰色": {"ms": "Kelabu Gelap", "en": "Dark Grey"},
    "深棕色": {"ms": "Coklat Tua", "en": "Dark Brown"},
    "咖啡色": {"ms": "Coklat", "en": "Coffee Brown"},
    "米黄色": {"ms": "Krim Kuning", "en": "Cream Yellow"},
    "肤色":   {"ms": "Warna Kulit", "en": "Skin"},
    "肉色":   {"ms": "Warna Kulit", "en": "Flesh"},
    "黑红": {"ms": "Hitam Merah", "en": "Black Red"},
    "黑白": {"ms": "Hitam Putih", "en": "Black White"},
    "黑蓝": {"ms": "Hitam Biru", "en": "Black Blue"},
    "黑灰": {"ms": "Hitam Kelabu", "en": "Black Grey"},
    "黑绿": {"ms": "Hitam Hijau", "en": "Black Green"},
    "白蓝": {"ms": "Putih Biru", "en": "White Blue"},
    "米白": {"ms": "Putih Susu", "en": "Off White"},
    "米色": {"ms": "Krim", "en": "Cream"},
    "米黄": {"ms": "Krim Kuning", "en": "Cream Yellow"},
    "奶白": {"ms": "Putih Susu", "en": "Milk White"},
    "象牙": {"ms": "Gading", "en": "Ivory"},
    "玫红": {"ms": "Merah Ros", "en": "Rose Red"},
    "玫瑰": {"ms": "Ros", "en": "Rose"},
    "香槟": {"ms": "Champagne", "en": "Champagne"},
    "深蓝": {"ms": "Biru Tua", "en": "Dark Blue"},
    "藏蓝": {"ms": "Biru Tua", "en": "Navy Blue"},
    "藏青": {"ms": "Biru Tua", "en": "Navy"},
    "浅蓝": {"ms": "Biru Muda", "en": "Light Blue"},
    "天蓝": {"ms": "Biru Langit", "en": "Sky Blue"},
    "宝蓝": {"ms": "Biru Royal", "en": "Royal Blue"},
    "深绿": {"ms": "Hijau Tua", "en": "Dark Green"},
    "墨绿": {"ms": "Hijau Tua", "en": "Dark Green"},
    "草绿": {"ms": "Hijau Rumput", "en": "Grass Green"},
    "浅绿": {"ms": "Hijau Muda", "en": "Light Green"},
    "深红": {"ms": "Merah Tua", "en": "Dark Red"},
    "粉红": {"ms": "Merah Jambu", "en": "Pink"},
    "粉色": {"ms": "Merah Jambu", "en": "Pink"},
    "卡其": {"ms": "Khaki", "en": "Khaki"},
    "咖啡": {"ms": "Coklat", "en": "Brown"},
    "深灰": {"ms": "Kelabu Gelap", "en": "Dark Grey"},
    "浅灰": {"ms": "Kelabu Muda", "en": "Light Grey"},
    "银灰": {"ms": "Kelabu Perak", "en": "Silver Grey"},
    "荧光": {"ms": "Neon", "en": "Neon"},
    "透明": {"ms": "Telus", "en": "Transparent"},
    "黑": {"ms": "Hitam", "en": "Black"},
    "白": {"ms": "Putih", "en": "White"},
    "红": {"ms": "Merah", "en": "Red"},
    "蓝": {"ms": "Biru", "en": "Blue"},
    "绿": {"ms": "Hijau", "en": "Green"},
    "黄": {"ms": "Kuning", "en": "Yellow"},
    "橙": {"ms": "Oren", "en": "Orange"},
    "紫": {"ms": "Ungu", "en": "Purple"},
    "粉": {"ms": "Merah Jambu", "en": "Pink"},
    "灰": {"ms": "Kelabu", "en": "Grey"},
    "棕": {"ms": "Coklat", "en": "Brown"},
    "金": {"ms": "Emas", "en": "Gold"},
    "银": {"ms": "Perak", "en": "Silver"},
    "米": {"ms": "Krim", "en": "Cream"},
}
_ZH_SORTED_KEYS = sorted(_ZH_COLOR_MAP.keys(), key=len, reverse=True)
def translate_chinese_color(text: str, language: str = "ms") -> str | None:
    s = str(text or "").strip()
    if not s:
        return None
    if not any("一" <= c <= "鿿" for c in s):
        return None
    lang = (language or "ms").lower()[:2]
    if lang not in ("ms", "en"):
        lang = "ms"
    for candidate in (s, s.rstrip("色")):
        entry = _ZH_COLOR_MAP.get(candidate)
        if entry:
            return entry.get(lang)
    parts: list[str] = []
    remaining = s.rstrip("色")
    while remaining:
        matched = False
        for key in _ZH_SORTED_KEYS:
            if remaining.startswith(key):
                val = _ZH_COLOR_MAP[key].get(lang)
                if val:
                    parts.append(val)
                remaining = remaining[len(key):]
                matched = True
                break
        if not matched:
            remaining = remaining[1:]
    if parts:
        return " ".join(parts)
    return None
def to_standard_color(raw: str) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    low = text.casefold()
    if low in MALAY_COLORS:
        return MALAY_COLORS[low]
    if low in ENGLISH_COLORS:
        return ENGLISH_COLORS[low]
    hits: list[str] = []
    for key in _COLOR_KEYS:
        if key in low and MALAY_COLORS[key]:
            value = MALAY_COLORS[key]
            if value not in hits:
                hits.append(value)
    for key, value in ENGLISH_COLORS.items():
        if key in low and value not in hits:
            hits.append(value)
    if hits:
        return " ".join(hits[:2])
    for key, value in MALAY_COLORS.items():
        if value is None and key in low:
            return None
    return None
