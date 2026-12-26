from __future__ import annotations
import re
from collections.abc import Mapping
from typing import Any
MAX_COLORS = 9
COLOR_NAMES = frozenset({"颜色", "色彩", "color", "colour", "warna"})
COLOR_WORDS_EXTENDED = (
    "丁子茶", "中春绿", "中暗蓝", "亚麻布", "亮天蓝", "亮菊黄", "亮蓝灰", "亮钢蓝",
    "仙斎茶", "兰花紫", "军服蓝", "军校蓝", "利休鼠", "勿忘草", "千歳緑", "午夜蓝",
    "卡其布", "卡叽布", "印度红", "古代紫", "古董白", "向日葵", "土著白", "宝石绿",
    "巧克力", "幽灵白", "御纳戸", "旧蕾丝", "暗灰蓝", "暗瓦灰", "暗黄褐", "李子紫",
    "板岩蓝", "柠檬绸", "森林绿", "橄榄褐", "水浅葱", "江戸紫", "浅玫瑰", "浅粉红",
    "浅苏芳", "海军蓝", "海洋绿", "海老茶", "海贝壳", "淡珊瑚", "淡紫红", "淡钢蓝",
    "深天蓝", "深洋红", "深粉红", "深鲑鱼", "火药蓝", "火药青", "灰菊黄", "玉米丝",
    "玫瑰棕", "玫瑰红", "琉璃绀", "番木瓜", "番茄红", "皇军蓝", "皇家蓝", "石板灰",
    "秋麒麟", "紫罗兰", "纳瓦白", "绀桔梗", "绿宝石", "老饰带", "耐火砖", "花的白",
    "苍麒麟", "茄子绀", "草坪绿", "葡萄鼠", "蒲公英", "薄红梅", "藤纳戸", "赤白橡",
    "路考茶", "道奇蓝", "酸橙绿", "金菊黄", "银煤竹", "锖浅葱", "闪光绿", "陶坯黄",
    "青白橡", "马鞍棕", "鸠羽鼠", "鹿皮靴", "鹿皮鞋", "黄土赭", "黄枯茶", "丁子",
    "中紫", "中蓝", "中黄", "乳白", "二蓝", "亜麻", "亮蓝", "今様",
    "代赭", "伽罗", "军蓝", "刈安", "利久", "千草", "国防", "土器",
    "天蓝", "媚茶", "宝蓝", "小豆", "小麦", "山吹", "山鸠", "常盘",
    "弁柄", "弱绿", "抹茶", "新桥", "春绿", "晒黑", "暗紫", "暗红",
    "暗绿", "暗蓝", "暗青", "木兰", "木贼", "朽叶", "李子", "杜若",
    "松叶", "枯茶", "柑子", "栀子", "栗梅", "桃肉", "桔梗", "桦茶",
    "桧皮", "梅染", "橄榄", "橙红", "水绿", "水鸭", "沙棕", "洋李",
    "洋红", "洗朱", "洗柿", "浅灰", "浅緑", "浅绿", "浅缥", "浅葱",
    "浅褐", "浅黄", "浓蓝", "浓鼠", "海松", "淡灰", "淡紫", "淡绿",
    "淡蓝", "淡青", "淡黄", "深橙", "深灰", "深粉", "深緑", "深红",
    "深绯", "深绿", "深蓝", "深青", "火砖", "灭紫", "灰棕", "灰白",
    "灰石", "灰茶", "炼瓦", "焦茶", "焦香", "煤竹", "牡丹", "猩红",
    "玉米", "珊瑚", "琥珀", "瑠璃", "瓮覗", "生壁", "生成", "番木",
    "番茄", "白杏", "白烟", "白緑", "白群", "真红", "真赭", "石竹",
    "石蓝", "硬木", "碧绿", "秘鲁", "粉红", "粉蓝", "紫兰", "紫红",
    "紫绀", "紫黒", "緑青", "緑黄", "红桦", "红梅", "红绯", "红赤",
    "纯白", "纯红", "纯绿", "纯蓝", "纯黄", "纯黑", "绀蓝", "绀青",
    "绿玉", "绿黄", "群青", "老花", "肉桂", "胡桃", "胡粉", "臙脂",
    "芥子", "苏芳", "若竹", "若緑", "若草", "茶鼠", "草绿", "莺茶",
    "菖蒲", "萌葱", "萌黄", "萱草", "葡萄", "蓝铁", "蓝鼠", "蔚蓝",
    "蔷薇", "薄墨", "薄柿", "薄緑", "薄缥", "薄花", "薄钝", "薄鼠",
    "藤紫", "蜂蜜", "蜜柑", "蜜瓜", "褐返", "象牙", "赤丹", "赤橙",
    "赤紫", "赤茶", "赤褐", "赤铜", "赤锖", "踯躅", "退红", "郁金",
    "酸橙", "重褐", "金茶", "金赤", "钢蓝", "铁绀", "铁青", "铅丹",
    "银朱", "银灰", "银白", "银鼠", "锖鼠", "闪兰", "雪白", "露草",
    "青丹", "青磁", "青竹", "青紫", "青緑", "青蓝", "青褐", "青钝",
    "靛青", "韩红", "骆驼", "鲑鱼", "鶸茶", "鸟子", "鸠羽", "鹿皮",
    "麹尘", "黄丹", "黄土", "黄栌", "黄橡", "黄檗", "黄緑", "黄绿",
    "黄茶", "黄褐", "黄赤", "黄金", "黒橡", "黒茶", "黒铁", "丹",
    "人", "卵", "土", "墨", "曙", "朱", "杏", "枯",
    "柳", "柿", "栗", "桃", "桜", "桦", "棕", "橙",
    "水", "油", "浓", "涅", "灰", "狐", "白", "砂",
    "秘", "空", "米", "紫", "緑", "红", "绀", "练",
    "绯", "缥", "肉", "肌", "胜", "花", "苔", "苗",
    "茜", "茶", "草", "莺", "菫", "蓝", "蓟", "薄",
    "藤", "蜜", "蝋", "褐", "赤", "赭", "金", "钝",
    "铁", "铅", "锖", "雪", "青", "革", "饴", "香",
    "鶸", "鸢", "鸨", "黄", "黒", "鼠",
)
COLOR_WORDS_COMPOUND = (
    "雾霾蓝", "雾霾灰", "烟灰", "烟蓝", "烟粉", "烟紫", "烟绿",
    "藕粉", "藕荷", "豆沙", "奶白", "奶黄", "奶咖", "奶茶",
    "抹茶绿", "抹茶灰", "抹茶", "牛油果绿", "牛油果", "焦糖",
    "燕麦", "燕麦色", "燕麦灰", "水泥灰", "岩灰", "石墨灰",
    "香槟金", "玫瑰金", "古铜", "古铜色", "琥珀",
    "樱花粉", "蜜桃粉", "珊瑚粉", "珊瑚橘", "珊瑚红",
    "天空蓝", "雾蓝", "冰蓝", "冰白", "月光白", "珍珠白",
    "森林绿", "橄榄绿", "军旅绿", "薄荷绿", "薄荷",
    "酒红", "枣红", "砖红", "铁锈红", "枫叶红",
    "藏蓝", "冥蓝", "宝蓝", "湖蓝", "海蓝", "牛仔蓝",
    "柠檬黄", "芥末黄", "姜黄", "鹅黄", "香芋紫", "葡萄紫",
    "黑兰", "黑蓝", "黑橘", "白绿", "白橘", "白蓝", "白粉",
    "红黑", "蓝白", "灰白", "黑白", "黑红", "黑金", "黑银",
    "米白", "米灰", "米黄", "米咖", "杏色", "杏粉",
)
COLOR_WORDS = (
    *COLOR_WORDS_COMPOUND,
    *COLOR_WORDS_EXTENDED,
    "咖啡", "卡其", "藏青", "米白", "乳白", "玫红", "酒红", "天蓝",
    "军绿", "墨绿", "杏", "棕", "褐", "驼", "青", "黑", "白", "灰",
    "红", "橙", "黄", "绿", "蓝", "紫", "粉", "金", "银", "米", "橘",
)
_COLOR_MODIFIER_CHARS = frozenset(
    "雾霾烟藕粉奶抹茶焦糖燕麦水泥岩石墨香槟玫瑰古铜琥珀樱花蜜桃珊瑚"
    "天空冰月珍珠森林橄榄军旅薄荷柠檬芥末姜鹅香芋葡萄牛油果"
    "深浅暗亮荧光明暗淡浓灰白黑红橙黄绿蓝紫金银米杏咖棕褐驼青"
    "彩色高级低调新款款版加厚加绒网面透气防滑软底厚"
)
COLOR_TOKEN = re.compile(r"(?:浅|深|暗|亮|荧光)?(?:" + "|".join(COLOR_WORDS) + r")色?")
ENGLISH_COLOR = re.compile(
    r"\b(?:black|white|beige|grey|gray|apricot|nude|pink|red|blue|green|brown|khaki"
    r"|navy|purple|yellow|orange|silver|gold|cream|coffee|wine|rose|leopard|camel"
    r"|ivory|burgundy|olive|tan|multicolor)\b", re.I)
MALAY_COLOR_WORDS = (
    "hitam", "putih", "kelabu", "merah", "biru", "hijau", "kuning", "ungu",
    "oren", "jingga", "emas", "perak", "perang", "coklat", "krem",
    "merah jambu", "biru muda", "hijau muda",
    "kuning air", "kuning muda", "kuning pekat", "kuning tua",
    "hitam pekat", "hitam muda", "putih susu", "putih tulang",
    "biru tua", "biru laut", "merah hati", "merah tua", "merah bata",
    "hijau tua", "hijau army", "kelabu tua", "kelabu muda", "perang muda",
    "emas tua", "perak muda", "coklat muda", "coklat tua",
)
MALAY_COLOR = re.compile(
    r"\b(?:" + "|".join(sorted(MALAY_COLOR_WORDS, key=len, reverse=True)) + r")\b", re.I)
_MALAY_FULL = re.compile(
    r"^\s*(?:[A-Za-z]*\d+[A-Za-z0-9_*-]*\s+)?"
    r"(" + "|".join(sorted(MALAY_COLOR_WORDS, key=len, reverse=True)) + r")\s*$",
    re.I)
_CODE_SUFFIX = re.compile(
    r"^.*[一-鿿].*[（(【\[]\s*[A-Za-z]{0,4}\d{1,6}[A-Za-z0-9-]*\s*[）)】\]]\s*$")
COLOR_CODE = re.compile(
    r"[A-Za-z]+[-_ ]*\d+[A-Za-z0-9_*-]*"
    r"|\d+[-_ ]*[A-Za-z]+[A-Za-z0-9_*-]*"
    r"|\d+[A-Za-z0-9_*-]*[*#]+[-_ ]*"
    r"|[-_ ]+\d{3,}[-_ ]*"
)
_MODEL_BRACKET_COLOR = re.compile(
    r"[A-Za-z0-9\-_*#\s]*[（(【\[]\s*(.+?)\s*[）)】\]]")
LEADING_CODE = re.compile(r"^(\d[\dA-Za-z_*-]*[-_ ]*)+(?=[\u4e00-\u9fff])")
COLOR_VARIANTS = (
    "加厚", "加绒", "加棉", "保暖", "毛里", "棉里", "绒里",
    "绒面", "毛绒", "网面", "透气", "防滑", "软底", "厚底", "加宽",
    "宽版", "轻便", "轻量",
)
COLOR_VARIANT_PATTERN = "|".join(sorted(COLOR_VARIANTS, key=len, reverse=True))
_SHOE_PREFIX = re.compile(r"([\u4e00-\u9fffA-Za-z]{1,12}鞋)\s*[-－—_:：/]\s*(.+)")
_PACK_BRACKET = re.compile(r"[（(【\[][^）)】\]]*(?:盒装|袋装|包装|装盒)[^）)】\]]*[）)】\]]")
_PACK_WORDS = re.compile(
    r"盒装|袋装|礼盒装|礼盒|套装|组合装|两双装|一双装|单只装|独立包装|普通包装|纸盒包装|包装")
_BRACKET_VARIANT = re.compile(
    rf"[（(【\[]\s*({COLOR_VARIANT_PATTERN})(?:版|款)?\s*[）)】\]]")
_BRACKET_ENGLISH = re.compile(r"[（(【\[]\s*([A-Za-z][A-Za-z\s-]{1,24})\s*[）)】\]]")
_BRACKET_COLOR = re.compile(
    r"[（(【\[]\s*((?:浅|深|暗|亮|荧光)?(?:" + "|".join(COLOR_WORDS) + r")色?)\s*[）)】\]]")
_BRACKET_ANY = re.compile(r"[（(【\[][^）)】\]]*[）)】\]]")
_STYLE_WORDS = re.compile(
    r"升级版|标准版|新款|款|"
    r"踩屎感|正版|原版|官方|专柜|同款|爆款|网红|热卖|包邮|"
    r"加厚款|特价|限时|断码清仓|工厂直发|一件代发|"
    r"【男款】|【女款】|男款|女款|标准码|加大码|小码|均码"
)
_VARIANT_VERSION = re.compile(rf"({COLOR_VARIANT_PATTERN})(?:版|款)")
_COLOR_NAME_HINT = re.compile(r"颜色|色彩|色|colo(?:u)?r|warna", re.I)
_SIZE_NAME_HINT = re.compile(r"尺码|尺寸|码数|规格|型号|size|saiz", re.I)
class ColorError(ValueError):
    pass
def clean_color_strict(value: Any) -> str:
    original = str(value or "").strip()
    if not original:
        raise ColorError(f"颜色为空，无法确定：{value!r}")
    if _MALAY_FULL.match(original):
        return " ".join(original.split())
    stripped = original.strip()
    stripped = re.sub(r"^[【\[（(]?\s*(?:男款|女款|男|女|情侣|中性)\s*[】\]）)]?", "", stripped)
    stripped = re.sub(r"[（(]\s*(?:标准码|加大码|小码|均码|偏大一码|偏小一码)\s*[）)]", "", stripped)  # noqa: E501
    stripped = stripped.strip()
    if stripped and stripped != original.strip():
        try:
            return clean_color_strict(stripped)
        except ColorError:
            pass
    bracketed = _MODEL_BRACKET_COLOR.fullmatch(original.strip())
    if bracketed:
        inner = bracketed.group(1).strip()
        if inner and inner != original.strip():
            try:
                return clean_color_strict(inner)
            except ColorError:
                return inner
    if _CODE_SUFFIX.match(original):
        return " ".join(original.split())
    text = re.sub(r"\s+", "", original)
    text = COLOR_CODE.sub("", text)
    leading = LEADING_CODE.match(text)
    if leading and COLOR_TOKEN.match(text[leading.end():]):
        text = text[leading.end():]
    prefix = _SHOE_PREFIX.fullmatch(text)
    if prefix and not COLOR_TOKEN.search(prefix.group(1)) and COLOR_TOKEN.match(prefix.group(2)):
        text = prefix.group(2)
    text = _PACK_BRACKET.sub("", text)
    text = _PACK_WORDS.sub("", text)
    text = _BRACKET_VARIANT.sub(lambda match: match.group(1), text)
    text = _BRACKET_ENGLISH.sub(lambda match: match.group(1), text)
    text = _BRACKET_COLOR.sub(lambda match: match.group(1), text)
    text = _BRACKET_ANY.sub("", text)
    text = _STYLE_WORDS.sub("", text)
    text = _VARIANT_VERSION.sub(r"\1", text)
    text = text.strip(" -_/:：,，()（）[]【】")
    variant = next((suffix for suffix in COLOR_VARIANTS if text.endswith(suffix)), "")
    if variant:
        text = text[:-len(variant)]
    tokens = COLOR_TOKEN.findall(text)
    residue = COLOR_TOKEN.sub("", text)
    if not tokens:
        found = ENGLISH_COLOR.findall(original)
        if found:
            return " ".join(dict.fromkeys(word.capitalize() for word in found))
        found_my = MALAY_COLOR.findall(original)
        if found_my:
            return " ".join(dict.fromkeys(word.capitalize() for word in found_my))
        scanned = COLOR_TOKEN.findall(original)
        if scanned:
            scanned = sorted(set(scanned), key=lambda w: (-len(w), original.find(w)))
            picked: list[str] = []
            for word in scanned:
                if not any(word in kept for kept in picked):
                    picked.append(word)
            picked.sort(key=lambda w: original.find(w))
            if picked:
                return "".join(picked)
        raise ColorError(f"认不出颜色，需要人工确认：{value!r}")
    leftover = residue.strip(" -_+/、,，配拼撞色")
    if leftover and not all(ch in _COLOR_MODIFIER_CHARS for ch in leftover):
        if tokens:
            return "".join(dict.fromkeys(tokens))
        raise ColorError(f"认不出颜色，需要人工确认：{value!r}")
    return "".join(tokens) + variant
def _derived_value_id(attr_id: Any, label: str) -> str:
    import hashlib
    seed = "%s|%s" % (str(attr_id or ""), str(label or ""))  # noqa: UP031
    return hashlib.md5(seed.encode("utf-8")).hexdigest()[:10]
def _problem_text(names: list[str], matched: int, *, category_selected: bool) -> str:
    if matched > 1:
        return f"商品有 {matched} 个颜色属性（{'、'.join(names)}），无法确定用哪一个"
    merged = [name for name in names
              if name.casefold() in {"规格型号", "规格", "型号", "specification"}
              or (_COLOR_NAME_HINT.search(name) and _SIZE_NAME_HINT.search(name))]
    if not category_selected:
        detail = f"现有属性是「{'、'.join(names)}」，" if names else ""
        return ("该商品还没有选择类目，妙手因此没有展开颜色/尺码/重量"
                f"（{detail}属性被压成一个）。请先在妙手给这件商品选好类目，再来处理")
    if not names:
        return "商品没有 SKU 属性，无法按颜色处理"
    if merged:
        return (f"商品的 SKU 属性只有「{'、'.join(names)}」，没有独立的颜色属性。"
                "这类商品把颜色和尺码合并在同一个属性里（例如「蓝色牛皮款;35」），"
                "无法自动拆分，请在妙手改成独立的颜色属性后再处理")
    return f"商品没有名为「颜色」的 SKU 属性，现有属性是「{'、'.join(names)}」，无法按颜色处理"
def _as_props(props: Any) -> list[dict[str, Any]]:
    if isinstance(props, Mapping):
        props = props.get("skuPropertyList")
    if not isinstance(props, list):
        return []
    return [prop for prop in props if isinstance(prop, dict)]
def _color_matches(props: Any) -> list[dict[str, Any]]:
    return [prop for prop in _as_props(props)
            if str(prop.get("attrName") or "").casefold() in COLOR_NAMES]
def color_attribute_problem(props: Any, *, category_selected: bool = True) -> str:
    properties = _as_props(props)
    matched = len(_color_matches(properties))
    if matched == 1:
        return ""
    names = [str(prop.get("attrName") or "(无名)") for prop in properties]
    return _problem_text(names, matched, category_selected=category_selected)
def normalize_colors(props: Any, sku_map: Mapping[str, Any] | None = None, *,
                     category_selected: bool | None = None) -> dict[str, Any]:
    payload: dict[str, Any] | None = props if isinstance(props, Mapping) else None
    properties = _as_props(props)
    if payload is not None:
        if sku_map is None:
            candidate = payload.get("skuMap")
            sku_map = candidate if isinstance(candidate, Mapping) else None
        if category_selected is None:
            category_selected = bool(str(payload.get("cid") or "").strip())
    if category_selected is None:
        category_selected = True
    matches = _color_matches(properties)
    if len(matches) != 1:
        raise ColorError(_problem_text(
            [str(prop.get("attrName") or "(无名)") for prop in properties],
            len(matches), category_selected=bool(category_selected)))
    attr = matches[0]
    values = attr.get("attrValueList") or []
    if not isinstance(values, list) or not values:
        raise ColorError("颜色属性没有取值，无法按颜色处理")
    if any(not isinstance(value, Mapping) or not value.get("attrValueId") for value in values):
        raise ColorError("颜色取值缺少 attrValueId，无法安全去重或剪 SKU")
    ids = [str(value["attrValueId"]) for value in values]
    if len(set(ids)) != len(ids):
        raise ColorError("颜色 attrValueId 有重复，无法安全去重或剪 SKU")
    groups: dict[str, list[tuple[int, Mapping[str, Any], str]]] = {}
    dropped_remarks: list[tuple[str, str]] = []
    for index, value in enumerate(values):
        raw = value.get("attrValue")
        try:
            name = clean_color_strict(raw)
        except ColorError as exc:
            dropped_remarks.append((str(raw or "")[:40], str(exc)[:80]))
            continue
        groups.setdefault(name.replace("色", ""), []).append((index, value, name))
    if not groups:
        for index, value in enumerate(values):
            raw_name = " ".join(str(value.get("attrValue") or "").split())
            if raw_name:
                groups.setdefault(raw_name, []).append((index, value, raw_name))
        if groups:
            dropped_remarks.clear()
    if not groups:
        detail = "；".join(f"{text}（{why}）" for text, why in dropped_remarks[:3]) or "颜色属性为空"  # noqa: E501
        raise ColorError(f"颜色全部无法识别，需要人工确认：{detail}")
    chosen: list[tuple[int, dict[str, Any]]] = []
    id_remap: dict[str, str] = {}
    for candidates in list(groups.values())[:MAX_COLORS]:
        index, value, name = min(
            candidates,
            key=lambda pair: str(pair[1].get("attrValue") or "").strip() != pair[2])
        item = {**dict(value), "attrValue": name}
        original_id = str(value.get("attrValueId") or "")
        original_label = str(value.get("attrValue") or "").strip()
        if original_id and original_label != name:
            item["attrValueId"] = _derived_value_id(attr.get("attrId"), name)
            id_remap[original_id] = item["attrValueId"]
        chosen.append((index, item))
    chosen.sort(key=lambda pair: pair[0])
    chosen_values = [item for _, item in chosen]
    colors = [item["attrValue"] for item in chosen_values]
    messages: list[str] = []
    if dropped_remarks:
        messages.append(
            "颜色里混入 %d 条非颜色备注，已剔除：%s" % (  # noqa: UP031
                len(dropped_remarks),
                "、".join(text for text, _ in dropped_remarks[:5])))
    if len(groups) > MAX_COLORS:
        messages.append(
            f"颜色 {len(groups)} 个超过上限 {MAX_COLORS}，已按顺序保留前 {MAX_COLORS} 个")
    kept_ids = {str(item["attrValueId"]) for item in chosen_values}
    removed_ids = [value_id for value_id in ids
                   if value_id not in kept_ids and value_id not in id_remap]
    sku_map_out: dict[str, Any] | None = None
    removed_sku_keys: list[str] = []
    if sku_map is not None:
        id_set = set(ids)
        sku_map_out = {}
        for key, sku in sku_map.items():
            color_ids = set(str(key).strip(";").split(";")) & id_set
            if len(color_ids) != 1:
                raise ColorError(f"SKU 键与颜色取值的对应关系不明确：{key}")
            if color_ids & set(removed_ids):
                removed_sku_keys.append(str(key))
                continue
            parts = [part for part in str(key).strip(";").split(";") if part]
            parts = [id_remap.get(part, part) for part in parts]
            new_key = ";" + ";".join(parts) + ";"
            sku_map_out[new_key] = sku
        if not any(str((sku or {}).get("isDelete", "0")) != "1"
                   for sku in sku_map_out.values() if isinstance(sku, Mapping)):
            raise ColorError("颜色清理会删掉所有在售 SKU，已停止")
    else:
        messages.append("未提供 skuMap，本次跳过 SKU 剪枝与全删保护")
    attr["attrValueList"] = chosen_values
    if payload is not None:
        payload["skuPropertyList"] = properties
        if sku_map_out is not None:
            payload["skuMap"] = sku_map_out
    return {
        "properties": properties,
        "skuMap": sku_map_out if sku_map_out is not None else (sku_map or {}),
        "colors": colors,
        "removed": removed_ids,
        "removedSkuKeys": removed_sku_keys,
        "message": "；".join(messages),
    }
