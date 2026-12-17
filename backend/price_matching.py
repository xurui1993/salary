"""Daily price lookup with identity-first matching and unique-name fallback."""

from decimal import Decimal, InvalidOperation


def _price_number(value):
    try:
        number = Decimal(str(value).strip())
        return number if number.is_finite() and number != 0 else None
    except (InvalidOperation, ValueError):
        return None


def price_rider_column(columns):
    labels = [str(column).strip().lower() for column in columns]
    for i, label in enumerate(labels):
        if "风神骑手id" in label:
            return i
    for i, label in enumerate(labels):
        if label in ("骑手id", "员工id"):
            return i
    return next((i for i, label in enumerate(labels)
                 if ("id" in label or "编号" in label) and ("骑手" in label or "员工" in label)), None)


def record_daily_name(groups, date, station, name, rider_id):
    site = str(station).replace(' ', '').replace('\u3000', '').replace('\xa0', '').replace('\n', '').replace('\t', '').strip()
    key = (date, site, str(name).strip())
    groups.setdefault(key, set()).add(str(rider_id).replace('.0', '').strip())


def record_price_station(site_by_date_core, date, station):
    """按日期与站点核心名（店/站归一、去前缀与编码）登记价格档案中的原始站点名。"""
    from station_names import station_core
    core = station_core(station)
    if date and core and station:
        site_by_date_core.setdefault(date, {}).setdefault(core, set()).add(station)


def resolve_price_station(date, station, site_by_date_core=None, keyword_map=None):
    """精准匹配未命中时，按同日唯一同核心名回退站点（排除自身，兼容同店新旧名并存），再回退关键字映射表。"""
    from station_names import station_core
    core = station_core(station)
    if core and site_by_date_core:
        candidates = site_by_date_core.get(date, {}).get(core)
        if candidates:
            others = {c for c in candidates if c != station}
            if len(others) == 1:
                return next(iter(others))
            if len(candidates) == 1:
                return next(iter(candidates))
    if keyword_map:
        mapped = keyword_map.get(station)
        if mapped:
            return mapped
        alt_key = station.replace("店", "站") if "店" in station else station.replace("站", "店")
        mapped_alt = keyword_map.get(alt_key)
        if mapped_alt:
            return mapped_alt
    return station


class UniqueNamePrices:
    def __init__(self):
        self.prices = {}
        self.identities = {}
        self.sequence = 0

    def add(self, key, value, identity=None):
        self.sequence += 1
        identities = self.identities.setdefault(key, set())
        identities.add(identity if identity is not None else ("unknown_row", self.sequence))
        number = _price_number(value)
        if number is None:
            return
        if key not in self.prices:
            self.prices[key] = value
        elif _price_number(self.prices[key]) != number:
            self.prices[key] = None

    def get(self, key):
        if len(self.identities.get(key, ())) != 1:
            return None
        return self.prices.get(key)


def match_daily_price(date, station, rider_id, name, idcards, by_id, by_idcard, by_name,
                      alternate_station=None, prefer_idcard=False, name_is_unique=True):
    stations = [(station, "")]
    if alternate_station and alternate_station != station:
        stations.append((alternate_station, "(关键字)"))
    cards = list(dict.fromkeys(str(card).strip().upper() for card in idcards if card))
    kinds = ("card", "id") if prefer_idcard else ("id", "card")
    for kind in (*kinds, "name"):
        if kind == "name" and not name_is_unique:
            continue
        candidates = cards if kind == "card" else [rider_id if kind == "id" else name]
        mapping = by_idcard if kind == "card" else by_id if kind == "id" else by_name
        label = {"id": "风神骑手ID", "card": "身份证", "name": "骑手姓名"}[kind]
        for candidate in candidates:
            if not candidate:
                continue
            for site, suffix in stations:
                value = mapping.get(f"{date}_{site}_{candidate}")
                if _price_number(value) is not None:
                    return value, f"【日期 + 站点名称 + {label}{suffix}】", candidate if kind == "card" else ""
    return None, "", ""
