"""Station name compatibility shared by payroll engines and deduction matching."""
import re

CITY_PREFIXES = (
    "惠州", "惠州市", "汕头", "汕头市", "潮州", "潮州市", "深圳", "深圳市",
    "广州", "广州市", "东莞", "东莞市", "宁波", "宁波市", "上海", "上海市",
    "北京", "北京市", "天津", "天津市", "台州", "台州市", "韶关", "韶关市",
    "大连", "大连市", "保定", "保定市", "泉州", "泉州市", "三亚", "三亚市",
)


def station_clean(name):
    value = str("" if name is None else name)
    for char in (" ", "\u3000", "\xa0", "\n", "\t", "\r"):
        value = value.replace(char, "")
    value = value.replace("店", "站")
    if value.startswith("小象超市"):
        rest = value[len("小象超市"):].lstrip("-_－")
        if len(rest) >= 2:
            value = rest
    for prefix in CITY_PREFIXES:
        if value.startswith(prefix):
            rest = value[len(prefix):].lstrip("-_－")
            if len(rest) >= 3:
                value = rest
            break
    value = re.sub(r"[（(].*?[)）]", "", value)
    value = re.sub(r"[-_－](?:UB|新专送|取分离).*$", "", value, flags=re.IGNORECASE)
    value = re.sub(r"[-_－][A-Za-z]{1,5}\d{2,}.*$", "", value)
    return value.strip("-_－ ")


def station_code(name):
    match = re.search(r"([A-Za-z]{1,5}\d{2,})(?:\D|$)", str("" if name is None else name))
    return match.group(1).upper() if match else ""


def station_core(name):
    return station_clean(name)


def station_key(name):
    return station_code(name) or station_core(name)


def station_match(left, right):
    left_code, right_code = station_code(left), station_code(right)
    if left_code and right_code:
        return left_code == right_code
    left_core, right_core = station_core(left), station_core(right)
    return bool(left_core) and left_core == right_core


PAYROLL_MATCH_MODES = ("station_id", "id_only", "cross_station")


def normalize_match_mode(value):
    text = str("" if value is None else value).strip().lower()
    if text == "cross_station":
        return "cross_station"
    return "id_only" if text == "id_only" else "station_id"


def clean_station_cell(value):
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in ("", "nan", "none"):
        return ""
    return text


def find_station_column_index(columns):
    lower = [str(c).replace("\n", "").strip().lower() for c in columns]
    for exact in ("团队名称", "所属站点", "站点名称", "站点", "团队"):
        for i, name in enumerate(lower):
            if name == exact:
                return i
    for kw in ("团队名称", "所属站点", "站点名称", "团队", "站点"):
        for i, name in enumerate(lower):
            if kw in name and "id" not in name and "编码" not in name and "编号" not in name:
                return i
    return -1


def build_applicant_match_mask(rider_list, date_list, site_values, valid_sites_by_rider_date,
                               valid_dates_by_rider, match_mode="station_id"):
    mode = normalize_match_mode(match_mode)
    empty_dates = frozenset()
    get_dates = valid_dates_by_rider.get
    if mode in ("id_only", "cross_station") or site_values is None:
        return [d in get_dates(r, empty_dates) for r, d in zip(rider_list, date_list)]

    sig_cache = {}

    def _sig(name):
        sig = sig_cache.get(name)
        if sig is None:
            sig = (station_code(name), station_core(name))
            sig_cache[name] = sig
        return sig

    def _matched(site_text, allowed_sites):
        if "" in allowed_sites:
            return True
        clean = clean_station_cell(site_text)
        if not clean:
            return True
        l_code, l_core = _sig(clean)
        for target in allowed_sites:
            r_code, r_core = _sig(target)
            if l_code and r_code:
                if l_code == r_code:
                    return True
            elif l_core and l_core == r_core:
                return True
        return False

    get_sites = valid_sites_by_rider_date.get
    mask = []
    for r, d, site in zip(rider_list, date_list, site_values):
        allowed = get_sites((r, d))
        if not allowed:
            mask.append(False)
        else:
            mask.append(_matched(site, allowed))
    return mask