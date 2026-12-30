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


def _parse_single_positive_decimal(value):
    """Parse a single positive numeric value strictly using Decimal; reject formulas/multi-price/zero."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        text = str(value).strip()
    else:
        text = str(value).strip()
        if not text or text.startswith("=") or text.lower() in ("nan", "none", "inf", "-inf"):
            return None
        if any(sep in text for sep in (";", "；", "+", "/", "无单价")):
            return None
    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    return dec


def _format_decimal_label(dec: Decimal) -> str:
    normalized = dec.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _to_excel_number(dec: Decimal):
    return int(dec) if dec == int(dec) else float(dec)


def _locate_delivery_col(ws, exact_names, contains_names=(), exclude_tokens=()):
    for row_idx in (3, 2, 1):
        if row_idx > ws.max_row:
            continue
        for col_idx in range(1, ws.max_column + 1):
            label = str(ws.cell(row=row_idx, column=col_idx).value or "").strip()
            if label in exact_names:
                return col_idx
    for row_idx in (3, 2, 1):
        if row_idx > ws.max_row:
            continue
        for col_idx in range(1, ws.max_column + 1):
            label = str(ws.cell(row=row_idx, column=col_idx).value or "").strip()
            if not label:
                continue
            if any(ex in label for ex in exclude_tokens):
                continue
            if any(kw in label for kw in contains_names):
                return col_idx
    return None


def apply_min_salary_with_lanorange(ws, log=None) -> int:
    """Clamp delivery-sheet '薪资方案' to min(薪资方案, 蓝橙单价) and record change in '备注'.

    Rules:
    - Applies only when both '薪资方案' and '蓝橙单价' are single positive numbers and 蓝橙单价 < 薪资方案.
    - Leaves '无单价', blank, formula, or multi-price strings (e.g. '4.5;5') untouched.
    - Appends change note to '备注' column using '；' if existing remark text is present.
    """
    if ws is None:
        return 0
    sal_col = _locate_delivery_col(
        ws, ("薪资方案",), ("薪资方案",), exclude_tokens=("备注", "线上", "名称", "ID", "id")
    )
    lc_col = _locate_delivery_col(ws, ("蓝橙单价",), ("蓝橙单价",))
    remark_col = _locate_delivery_col(ws, ("备注",), ("备注",), exclude_tokens=("离职", "扣回", "打款"))
    if sal_col is None or lc_col is None:
        return 0

    adjusted = 0
    for row_idx in range(4, ws.max_row + 1):
        rid_val = ws.cell(row=row_idx, column=3).value
        if rid_val is None or str(rid_val).strip() == "":
            continue
        sal_dec = _parse_single_positive_decimal(ws.cell(row=row_idx, column=sal_col).value)
        lc_dec = _parse_single_positive_decimal(ws.cell(row=row_idx, column=lc_col).value)
        if sal_dec is None or lc_dec is None or lc_dec >= sal_dec:
            continue

        ws.cell(row=row_idx, column=sal_col).value = _to_excel_number(lc_dec)
        note = f"薪资方案变更：{_format_decimal_label(sal_dec)}→{_format_decimal_label(lc_dec)}（按蓝橙单价取小）"
        if remark_col is not None:
            cur_val = ws.cell(row=row_idx, column=remark_col).value
            cur_text = "" if cur_val is None else str(cur_val).strip()
            if cur_text and not cur_text.startswith("="):
                if note not in cur_text:
                    ws.cell(row=row_idx, column=remark_col).value = f"{cur_text}；{note}"
            else:
                ws.cell(row=row_idx, column=remark_col).value = note
        adjusted += 1

    if adjusted and log is not None:
        log(f">>> 📌 配送所得表薪资方案已按蓝橙单价取最小值回调 {adjusted} 行，并写入薪资变更备注", "INFO")
    return adjusted

