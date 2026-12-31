"""High-throughput Calamine + XlsxWriter engine for abnormal-rider follow-up workbooks."""
from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, time as dtime
import hashlib
from pathlib import Path
import sys
from xml.etree import ElementTree
from zipfile import ZipFile

import xlsxwriter
import xlsxwriter.worksheet
from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string, get_column_letter

from download_archive import archive_filename
from fast_xlsx import CalamineWorkbook
from fengshen_bill import BillCollectionError, column_width, display_width
from followup_workbook import (
    GROUPS,
    HEADERS,
    HEADER_STYLES,
    MERGES,
    PARTTIME_GROUPS,
    PARTTIME_HEADERS,
    PARTTIME_HEADER_STYLES,
    PARTTIME_MERGES,
    PARTTIME_SHEETS,
    PARTTIME_WIDTHS,
    SHEETS,
    WIDTHS,
)
from generation_performance import capture_tables, shared_cache, stage
from parttime_source import ID_COLUMNS, SourceError, label as ub_label
import price_archive
import rider_archive
from workbook_policy import compression


class _ExactWidthWorksheet(xlsxwriter.worksheet.Worksheet):
    """Write exact openpyxl-compatible column widths without Calibri +5px padding."""

    def _write_col_info(self, col_min, col_max, col_info) -> None:
        width, cell_format, hidden, level, collapsed, autofit = col_info
        custom_width = 1
        xf_index = cell_format._get_xf_index() if cell_format else 0
        if width is None:
            width = 0 if hidden else 8.43
            custom_width = 0
        elif width == 8.43:
            custom_width = 0
        for col_idx in range(col_min, col_max + 1):
            attributes = [
                ("min", col_idx + 1),
                ("max", col_idx + 1),
                ("width", f"{width:.16g}"),
            ]
            if xf_index:
                attributes.append(("style", xf_index))
            if hidden:
                attributes.append(("hidden", "1"))
            if autofit:
                attributes.append(("bestFit", "1"))
            if custom_width:
                attributes.append(("customWidth", "1"))
            if level:
                attributes.append(("outlineLevel", level))
            if collapsed:
                attributes.append(("collapsed", "1"))
            self._xml_empty_tag("col", attributes)


def _norm_cell(value):
    if value == "":
        return None
    if isinstance(value, float) and not isinstance(value, bool) and value.is_integer() and abs(value) < 10**15:
        return int(value)
    return value


def _norm_row(row):
    return tuple(_norm_cell(v) for v in row)


def _argb_to_hex(argb: str) -> str:
    text = str(argb or "").strip().lstrip("#")
    if len(text) == 8:
        text = text[2:]
    return "#" + text.upper()


def _parse_sheet_xml_meta(xlsx_path: Path) -> dict[str, dict]:
    """Read column widths and merged cell ranges from worksheet XML headers (<1ms)."""
    meta: dict[str, dict] = {}
    try:
        with ZipFile(xlsx_path) as zf:
            names = set(zf.namelist())
            if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
                return meta
            rels = {}
            rel_root = ElementTree.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rel_root:
                rid = rel.attrib.get("Id")
                target = rel.attrib.get("Target", "").lstrip("/")
                if rid and target:
                    if not target.startswith("xl/"):
                        target = "xl/" + target
                    rels[rid] = target
            wb_root = ElementTree.fromstring(zf.read("xl/workbook.xml"))
            sheet_targets = []
            for elem in wb_root.iter():
                if elem.tag.endswith("}sheet"):
                    title = elem.attrib.get("name", "")
                    rid = next((v for k, v in elem.attrib.items() if k.endswith("}id") or k == "r:id"), "")
                    state = elem.attrib.get("state", "visible")
                    target = rels.get(rid, "")
                    if title and target in names:
                        sheet_targets.append((title, target, state))
            for title, target, state in sheet_targets:
                widths = {}
                merges = []
                in_sheet_data = False
                with zf.open(target) as stream:
                    for event, elem in ElementTree.iterparse(stream, events=("start", "end")):
                        tag = elem.tag.rsplit("}", 1)[-1]
                        if event == "start":
                            if tag == "sheetData":
                                in_sheet_data = True
                            elif not in_sheet_data and tag == "col":
                                try:
                                    c_min = int(elem.attrib["min"])
                                    c_max = int(elem.attrib["max"])
                                    w = float(elem.attrib["width"])
                                    for col_idx in range(c_min, min(c_max, 256) + 1):
                                        widths[col_idx] = w
                                except (KeyError, ValueError):
                                    pass
                            elif tag == "mergeCell" and elem.attrib.get("ref"):
                                merges.append(elem.attrib["ref"])
                        elif event == "end":
                            if tag == "sheetData":
                                in_sheet_data = False
                            if in_sheet_data:
                                elem.clear()
                meta[title] = {"widths": widths, "merges": merges, "state": state}
    except Exception:
        return {}
    return meta


def _read_sheets_fast(path: Path) -> tuple[list[tuple[str, list[tuple]]], dict[str, dict]]:
    """Return ([(title, rows), ...], xml_meta) using python_calamine when available."""
    path = Path(path)
    xml_meta = _parse_sheet_xml_meta(path)
    if CalamineWorkbook is not None:
        cbook = CalamineWorkbook.from_path(str(path))
        sheets = []
        for title in cbook.sheet_names:
            if xml_meta.get(title, {}).get("state") not in (None, "visible"):
                continue
            raw_rows = cbook.get_sheet_by_name(title).to_python()
            sheets.append((title, [_norm_row(r) for r in raw_rows]))
        return sheets, xml_meta
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        sheets = []
        for ws in wb.worksheets:
            if ws.sheet_state != "visible":
                continue
            sheets.append((ws.title, [_norm_row(r) for r in ws.iter_rows(values_only=True)]))
        return sheets, xml_meta
    finally:
        wb.close()


def _pick_sheet(sheets: list[tuple[str, list[tuple]]], suffix: str | None) -> tuple[str, list[tuple]]:
    if suffix is None:
        for title, rows in sheets:
            if not title.startswith("options"):
                return title, rows
        raise BillCollectionError("来源成品无可用工作表")
    for title, rows in sheets:
        if title.endswith(suffix):
            return title, rows
    raise BillCollectionError(f"来源成品缺少工作表：{suffix}")


@dataclass
class _CachedPriceIndex:
    header: tuple
    total_before: int
    invalid_dates: int
    by_month: dict[str, tuple[int, dict[str, list[tuple]]]]
    has_city: bool
    nbytes: int


@dataclass
class _CachedArchiveIndex:
    by_city: dict[str, tuple[list[tuple], list[int], dict]]
    nbytes: int


def _load_price_index(path_str: str) -> _CachedPriceIndex:
    from abnormal_followup import _find_price_col
    from price_matching import price_rider_column

    sheets, _ = _read_sheets_fast(Path(path_str))
    _, rows = _pick_sheet(sheets, price_archive.SHEET_SUFFIX)
    if not rows:
        raise BillCollectionError("新蓝橙兼职价格档案缺少表头")
    header = rows[0]
    texts = [str(v).strip() if v is not None else "" for v in header]
    date_idx = _find_price_col(texts, price_archive.DATE_COLUMN, "业务日期", "出勤日期")
    city_idx = texts.index("城市名称") if "城市名称" in texts else (texts.index("城市") if "城市" in texts else None)
    if date_idx is None:
        raise BillCollectionError("新蓝橙兼职价格档案缺少字段：日期")
    price_col = _find_price_col(texts, "兼职价格", "价格", "单价", "蓝橙单价", "基础单价")
    card_col = _find_price_col(texts, "身份证号", "身份证", "骑手身份证")
    name_col = _find_price_col(texts, "骑手姓名", "姓名", "骑手名称")
    rider_col = price_rider_column(texts)
    missing_main = []
    if price_col is None:
        missing_main.append("兼职价格")
    if card_col is None and rider_col is None and name_col is None:
        missing_main.append("身份证号")
    if missing_main:
        raise BillCollectionError("新蓝橙兼职价格档案缺少字段：" + "、".join(missing_main))

    total_before = 0
    invalid_dates = 0
    by_month: dict[str, list] = {}
    approx_bytes = 4096
    for row in rows[1:]:
        if not any(v is not None for v in row):
            continue
        total_before += 1
        d_val = row[date_idx] if date_idx < len(row) else None
        m_key = price_archive.month_of(d_val)
        if m_key is None:
            invalid_dates += 1
            continue
        bucket = by_month.get(m_key)
        if bucket is None:
            bucket = [0, {}]
            by_month[m_key] = bucket
        bucket[0] += 1
        c_key = (
            rider_archive.normalize_city(row[city_idx] if city_idx < len(row) else None)
            if city_idx is not None
            else ""
        )
        bucket[1].setdefault(c_key, []).append(row)
        approx_bytes += sys.getsizeof(row) + len(row) * 16

    frozen_months = {m: (cnt, cities) for m, (cnt, cities) in by_month.items()}
    return _CachedPriceIndex(
        header=header,
        total_before=total_before,
        invalid_dates=invalid_dates,
        by_month=frozen_months,
        has_city=city_idx is not None,
        nbytes=approx_bytes,
    )


def _query_price_index(index: _CachedPriceIndex, month: str, city: str):
    from abnormal_followup import _build_daily_price_index

    if city is not None and not index.has_city:
        raise BillCollectionError("蓝橙价格档案缺少字段：城市名称")
    norm_city = rider_archive.normalize_city(city)
    m_total, by_city = index.by_month.get(month, (0, {}))
    kept_rows = by_city.get(norm_city, [])
    other_months = index.total_before - index.invalid_dates - m_total
    other_cities = m_total - len(kept_rows)
    stats = {
        "before": index.total_before,
        "after": len(kept_rows),
        "invalid": index.invalid_dates,
        "month": other_months,
        "city": other_cities,
        "months": [month],
    }
    widths = [display_width(v) for v in index.header]
    col_len = len(index.header)
    for row in kept_rows:
        for c_idx in range(min(len(row), col_len)):
            w = display_width(row[c_idx])
            if w > widths[c_idx]:
                widths[c_idx] = w
    daily_price_index = _build_daily_price_index(index.header, kept_rows)
    return index.header, kept_rows, widths, stats, daily_price_index


def _load_archive_index(path_str: str) -> _CachedArchiveIndex:
    from abnormal_followup import ARCHIVE_FIELDS

    sheets, _ = _read_sheets_fast(Path(path_str))
    _, rows = _pick_sheet(sheets, "骑手档案")
    if not rows:
        raise BillCollectionError("新蓝橙骑手档案缺少表头")
    order = rider_archive._positions(rows[0])
    raw_by_city: dict[str, list[tuple]] = {}
    approx_bytes = 4096
    for row in rows[1:]:
        row_len = len(row)
        selected = tuple(row[idx] if idx < row_len else None for idx in order)
        if not any(v is not None for v in selected):
            continue
        if not rider_archive.project_text(selected[0]):
            continue
        c_key = rider_archive.normalize_city(selected[1])
        raw_by_city.setdefault(c_key, []).append(selected)
        approx_bytes += sys.getsizeof(selected) + 14 * 16

    id_pos = rider_archive.COLUMNS.index("身份证号")
    field_positions = tuple(rider_archive.COLUMNS.index(name) for name in ARCHIVE_FIELDS)
    by_city: dict[str, tuple[list[tuple], list[int], dict]] = {}
    base_widths = [display_width(name) for name in rider_archive.COLUMNS]
    for c_key, city_rows in raw_by_city.items():
        city_rows.sort(key=lambda r: rider_archive.project_sort_key(r[0]))
        widths = list(base_widths)
        lookup = {}
        for r in city_rows:
            for idx, val in enumerate(r):
                w = display_width(val)
                if w > widths[idx]:
                    widths[idx] = w
            ident = r[id_pos]
            if ident is not None:
                try:
                    hash(ident)
                except TypeError:
                    continue
                if ident not in lookup:
                    lookup[ident] = tuple(r[pos] for pos in field_positions)
        by_city[c_key] = (city_rows, widths, lookup)
    return _CachedArchiveIndex(by_city=by_city, nbytes=approx_bytes)


def _read_ub_fast(ub_path: Path, cancelled=None):
    from abnormal_followup import (
        UB_KEEP_HEADERS,
        UB_PLAN_PREFIXES,
        _checkpoint,
        _header_key,
        _rider_key,
        _team_key,
        _ub_cell_width,
    )

    sheets, _ = _read_sheets_fast(ub_path)
    required = ID_COLUMNS | {"账单周期", "账单状态"}
    candidates = []
    for title, rows in sheets:
        for r_idx, row in enumerate(rows[:6], 1):
            fields = [ub_label(v) for v in row]
            if all(fields.count(name) == 1 for name in required):
                candidates.append((title, rows, r_idx))
                break
    if not candidates:
        raise SourceError("UB 骑手账单缺少完整关键表头（前 6 行内未识别）")
    if len(candidates) != 1:
        raise SourceError("UB 骑手账单存在多个匹配子表，需核对导出范围")
    _, src_rows, header_row = candidates[0]
    preamble = header_row - 1
    header_vals = src_rows[preamble]
    header_map = {}
    for idx, val in enumerate(header_vals):
        key = _header_key(val)
        if key and key not in header_map:
            header_map[key] = idx
    missing = [name for name in UB_KEEP_HEADERS if _header_key(name) not in header_map]
    if missing:
        raise BillCollectionError("风神薪资方案绑定缺少字段：" + "、".join(missing))
    src_indices = [header_map[_header_key(name)] for name in UB_KEEP_HEADERS]
    titles = [header_vals[idx] if idx < len(header_vals) else None for idx in src_indices]
    longest = [_ub_cell_width(v) for v in titles]

    # Locate plan binding columns within the 18 projected titles
    proj_header = {}
    for col_idx, val in enumerate(titles):
        text = str(val).strip() if val is not None else ""
        if text and text not in proj_header:
            proj_header[text] = col_idx
    rider_col = proj_header.get("骑手ID")
    team_col = proj_header.get("骑手所属站点名称")
    plan_cols = {
        kind: next((c for name, c in proj_header.items() if name.startswith(prefix)), None)
        for kind, prefix in UB_PLAN_PREFIXES
    }
    missing_plans = [k for k, c in plan_cols.items() if c is None]
    if rider_col is None or team_col is None or missing_plans:
        raise BillCollectionError("风神薪资方案绑定缺少字段：骑手ID、骑手所属站点名称/" + "、".join(missing_plans))

    kept_rows = []
    ub_pairs = {}
    for raw_row in src_rows[header_row:]:
        _checkpoint(cancelled)
        r_len = len(raw_row)
        proj = tuple(raw_row[idx] if idx < r_len else None for idx in src_indices)
        if all(v is None for v in proj):
            continue
        kept_rows.append(proj)
        for c_idx, val in enumerate(proj):
            if val is not None:
                w = _ub_cell_width(val)
                if w > longest[c_idx]:
                    longest[c_idx] = w
        rider = _rider_key(proj[rider_col])
        if rider:
            t_key = _team_key(proj[team_col])
            entry = ub_pairs.get((t_key, rider))
            if entry is None:
                entry = {"薪资方案": True, "扣款方案": True}
                ub_pairs[(t_key, rider)] = entry
            for kind, p_col in plan_cols.items():
                val = proj[p_col]
                bound = bool(str(val).strip()) if val is not None else False
                entry[kind] = entry[kind] and bound

    widths = [min(max(w + 2, 10), 60) for w in longest]
    return preamble, len(src_rows), titles, kept_rows, widths, ub_pairs


def _read_rental_fast(goods_path: Path, month: str):
    from abnormal_followup import _period_range, _rider_key, _team_key

    sheets, _ = _read_sheets_fast(goods_path)
    _, rows = _pick_sheet(sheets, None)
    if not rows:
        raise BillCollectionError("电动车住宿租用缺少表头")
    header = list(rows[0])
    while header and header[-1] is None:
        header.pop()
    columns = {}
    for idx, val in enumerate(header):
        text = str(val).strip() if val is not None else ""
        if text and text not in columns:
            columns[text] = idx
    lower = {t.lower(): idx for t, idx in columns.items()}
    missing = [name for name in ("租用时间", "状态") if name not in columns]
    if missing:
        raise BillCollectionError("电动车住宿租用缺少字段：" + "、".join(missing))
    period_col, status_col = columns["租用时间"], columns["状态"]
    team_col = lower.get("站点名称")
    rider_col = lower.get("骑手id")
    type_col = lower.get("物资类型")
    missing2 = [n for n, i in (("站点名称", team_col), ("骑手id", rider_col), ("物资类型", type_col)) if i is None]
    if missing2:
        raise BillCollectionError("电动车住宿租用缺少字段：" + "、".join(missing2) + "（主表租车/住宿天数需要按站点+骑手ID配对）")

    year, mon = (int(part) for part in str(month).split("-"))
    first = date(year, mon, 1)
    last = date(year, mon, monthrange(year, mon)[1])
    day_index = period_col + 1
    new_header = header[:day_index] + ["租用天数"] + header[day_index:]
    widths = [display_width(v) for v in new_header]
    totals = {}
    out_rows = []
    before = invalid = revoked = 0
    h_len = len(header)
    for row in rows[1:]:
        if not any(v is not None for v in row):
            continue
        before += 1
        status = row[status_col] if status_col < len(row) else None
        if str(status).strip() == "撤销":
            revoked += 1
            continue
        p_val = row[period_col] if period_col < len(row) else None
        period = _period_range(p_val)
        if period is None:
            invalid += 1
            continue
        if period[0] > last or period[1] < first:
            continue
        vals = list(row[:h_len])
        if len(vals) < h_len:
            vals.extend([None] * (h_len - len(vals)))
        days = (min(period[1], last) - max(period[0], first)).days + 1
        kind = str(vals[type_col]).strip() if vals[type_col] is not None else ""
        rider = _rider_key(vals[rider_col])
        if kind and rider:
            entry = totals.setdefault((_team_key(vals[team_col]), rider), {})
            entry[kind] = entry.get(kind, 0) + days
        vals.insert(day_index, days)
        out_t = tuple(vals)
        out_rows.append(out_t)
        for c_idx, v in enumerate(out_t):
            w = display_width(v)
            if w > widths[c_idx]:
                widths[c_idx] = w
    return new_header, out_rows, [column_width(w) for w in widths], totals, before, revoked, invalid


def _read_binding_fast(binding_path: Path, month_label: str):
    from binding_tables import verified_book

    tb = verified_book(capture_tables(), binding_path)
    if tb is not None:
        by_title = {}
        for ts in tb.worksheets:
            col_widths = {}
            for letter, dim in ts.column_dimensions.items():
                if dim.width is not None:
                    col_widths[column_index_from_string(letter)] = dim.width
            by_title[ts.title] = (ts.header, ts.values, col_widths, [])
        def pick_tb(suffix):
            for t, val in by_title.items():
                if t.endswith(suffix):
                    return val
            raise BillCollectionError(f"来源成品缺少工作表：{suffix}")
        return (
            pick_tb(month_label + "骑手绑定情况"),
            pick_tb("骑手详情表"),
            pick_tb("骑手信息表"),
        )

    sheets, xml_meta = _read_sheets_fast(binding_path)
    def pick_disk(suffix):
        title, rows = _pick_sheet(sheets, suffix)
        header = rows[0] if rows else ()
        data = rows[1:] if len(rows) > 1 else []
        meta = xml_meta.get(title, {})
        return header, data, meta.get("widths", {}), meta.get("merges", [])

    return (
        pick_disk(month_label + "骑手绑定情况"),
        pick_disk("骑手详情表"),
        pick_disk("骑手信息表"),
    )


def _write_cell_any(ws, r: int, c: int, val, fmt):
    if val is None:
        ws.write_blank(r, c, None, fmt)
    elif isinstance(val, bool):
        ws.write_boolean(r, c, val, fmt)
    elif isinstance(val, (int, float)):
        ws.write_number(r, c, val, fmt)
    elif isinstance(val, datetime):
        ws.write_datetime(r, c, val, fmt)
    elif isinstance(val, date):
        ws.write_datetime(r, c, datetime.combine(val, dtime.min), fmt)
    else:
        ws.write_string(r, c, str(val), fmt)


def _write_guide_xlsx(wb, ws, main_rows: list[list], main_headers: tuple[str, ...], city: str, month: str):
    from abnormal_followup import (
        ABNORMAL_FLAG_FIELD,
        ACTIVE_DAYS_FIELD,
        ANALYSIS_CITY_FIELD,
        ANALYSIS_TEAM_FIELD,
        ARCHIVE_UNJOINED,
        DEDUCTION_BINDING_FIELD,
        GUIDE_FIELDS,
        GUIDE_QA,
        GUIDE_RULES,
        NOTE_FIELD,
        PARTTIME,
        PRICE_FLAG_FIELD,
        SALARY_BINDING_FIELD,
        _detail_day,
        _order_value,
        _rider_key,
    )

    entries = _extract_analysis_entries(main_rows, main_headers, month)
    def riders_of(key):
        return {(e["city"], e["team"], e["rider"]) for e in entries if e[key]}

    all_riders = {(e["city"], e["team"], e["rider"]) for e in entries}
    running = riders_of("running")
    flagged = riders_of("flagged")
    abnormal = riders_of("abnormal")
    unmaintained = riders_of("noted")
    maintained = riders_of("maintained")
    first_run = riders_of("first_run")
    year, mon = int(month[:4]), int(month[5:7])
    month_label = f"{mon}月"
    stats = (
        ("城市", city),
        ("数据周期", f"{month}-01 至 {month}-{monthrange(year, mon)[1]:02d}"),
        ("骑手人数（按站点分行）", f"{len(all_riders)}"),
        ("明细行数", f"{len(entries)}"),
        ("跑单骑手", f"{len(running)}"),
        ("异常骑手", f"{len(flagged)}（在跑单 {len(abnormal)}）"),
        ("未维护 / 已维护", f"{len(unmaintained)} / {len(maintained)}"),
        ("首跑（含兼职转全职）", f"{len(first_run)}"),
    )

    title_fmt = wb.add_format({
        "font_name": "微软雅黑", "font_size": 15, "bold": True, "font_color": "#FFFFFF",
        "pattern": 1, "fg_color": "#00B0F0", "align": "center", "valign": "vcenter",
        "text_wrap": True, "border": 1,
    })
    sec_fmt = wb.add_format({
        "font_name": "微软雅黑", "font_size": 11, "bold": True,
        "pattern": 1, "fg_color": "#FBE5D6", "align": "left", "valign": "vcenter",
        "text_wrap": True, "border": 1,
    })
    th_fmt = wb.add_format({
        "font_name": "微软雅黑", "font_size": 10, "bold": True,
        "pattern": 1, "fg_color": "#F2F2F2", "align": "center", "valign": "vcenter",
        "text_wrap": True, "border": 1,
    })
    lbl_fmt = wb.add_format({
        "font_name": "微软雅黑", "font_size": 10, "bold": True,
        "pattern": 1, "fg_color": "#F2F2F2", "align": "left", "valign": "vcenter",
        "text_wrap": True, "border": 1,
    })
    td_fmt = wb.add_format({
        "font_name": "微软雅黑", "font_size": 10,
        "align": "left", "valign": "vcenter", "text_wrap": True, "border": 1,
    })

    for col_idx, w in enumerate((26.0, 46.0, 26.0, 46.0, 15.0)):
        ws.set_column(col_idx, col_idx, w)
    ws.freeze_panes(1, 0)
    ws.set_landscape()
    ws.fit_to_pages(1, 0)

    ws.set_row(0, 30)
    ws.merge_range(0, 0, 0, 4, f"{city} · {month_label}异常骑手跟进说明", title_fmt)

    def write_section(r0: int, text: str):
        ws.set_row(r0, 24)
        ws.merge_range(r0, 0, r0, 4, text, sec_fmt)

    def write_th(r0: int, values: tuple, merges: tuple = ()):
        ws.set_row(r0, 24)
        merged_cols = set()
        for first_c, last_c in merges:
            val = values[first_c - 1] if first_c - 1 < len(values) else ""
            ws.merge_range(r0, first_c - 1, r0, last_c - 1, val, th_fmt)
            merged_cols.update(range(first_c, last_c + 1))
        for c1 in range(1, 6):
            if c1 not in merged_cols:
                val = values[c1 - 1] if c1 - 1 < len(values) else None
                _write_cell_any(ws, r0, c1 - 1, val, th_fmt)

    def write_td(r0: int, values: tuple, merges: tuple = (), height: int = 30):
        ws.set_row(r0, height)
        merged_cols = set()
        for first_c, last_c in merges:
            val = values[first_c - 1] if first_c - 1 < len(values) else ""
            ws.merge_range(r0, first_c - 1, r0, last_c - 1, val, td_fmt)
            merged_cols.update(range(first_c, last_c + 1))
        for c1 in range(1, 6):
            if c1 not in merged_cols:
                val = values[c1 - 1] if c1 - 1 < len(values) else None
                _write_cell_any(ws, r0, c1 - 1, val, td_fmt)

    r = 2  # row 3 (1-based)
    write_section(r, "一、本期数据概览")
    r += 1
    for k_lbl, v_txt in stats:
        ws.set_row(r, 20)
        ws.write_string(r, 0, k_lbl, lbl_fmt)
        ws.merge_range(r, 1, r, 4, v_txt, td_fmt)
        r += 1

    r += 1
    write_section(r, "二、异常判定规则（命中任一即为异常；异常原因按下列顺序用「；」拼接）")
    r += 1
    write_th(r, ("异常原因", "判定逻辑", "数据来源", "建议跟进动作", "责任方"))
    r += 1
    for rule in GUIDE_RULES:
        write_td(r, rule, height=46)
        r += 1

    r += 1
    write_section(r, "三、关键字段口径")
    r += 1
    write_th(r, ("字段 / 位置", "口径说明"), merges=((2, 5),))
    r += 1
    for name, pos, desc in GUIDE_FIELDS:
        write_td(r, (f"{name}（{pos}）", desc), merges=((2, 5),), height=28)
        r += 1

    r += 1
    write_section(r, "四、常见口径 QA")
    r += 1
    write_th(r, ("问题", "说明"), merges=((2, 5),))
    r += 1
    for q, a in GUIDE_QA:
        write_td(r, (q, a), merges=((2, 5),), height=30)
        r += 1
    return entries


def _extract_analysis_entries(main_rows: list[list], main_headers: tuple[str, ...], month: str) -> list[dict]:
    from abnormal_followup import (
        ABNORMAL_FLAG_FIELD,
        ACTIVE_DAYS_FIELD,
        ANALYSIS_CITY_FIELD,
        ANALYSIS_TEAM_FIELD,
        ARCHIVE_UNJOINED,
        DEDUCTION_BINDING_FIELD,
        NOTE_FIELD,
        PARTTIME,
        PRICE_FLAG_FIELD,
        SALARY_BINDING_FIELD,
        _detail_day,
        _order_value,
        _rider_key,
    )

    h_map = {}
    for idx, name in enumerate(main_headers):
        if name not in h_map:
            h_map[name] = idx
    active_col = next((idx for name, idx in h_map.items() if name.endswith(ACTIVE_DAYS_FIELD)), 13)
    c_city = h_map[ANALYSIS_CITY_FIELD]
    c_team = h_map[ANALYSIS_TEAM_FIELD]
    c_rider = h_map["骑手ID"]
    c_coop = h_map["骑手类型"]
    c_status = h_map["在职状态"]
    c_note = h_map.get(NOTE_FIELD)
    c_sal = h_map.get(SALARY_BINDING_FIELD)
    c_ded = h_map.get(DEDUCTION_BINDING_FIELD)
    c_price = h_map[PRICE_FLAG_FIELD]
    c_pay = h_map["发薪工具是否绑定"]
    c_abn = h_map.get(ABNORMAL_FLAG_FIELD)
    c_join = h_map["入职日期"]

    first_day = date(int(str(month)[:4]), int(str(month)[5:7]), 1)
    entries = []
    for r in main_rows:
        rider = _rider_key(r[c_rider])
        if not rider:
            continue
        running = (_order_value(r[active_col]) or 0) > 0
        s_abn = str(r[c_abn] or "").strip() if c_abn is not None and c_abn < len(r) else ""
        s_note = str(r[c_note] or "").strip() if c_note is not None and c_note < len(r) else ""
        s_coop = str(r[c_coop] or "").strip()
        s_status = str(r[c_status] or "").strip()
        s_sal = str(r[c_sal] or "").strip() if c_sal is not None and c_sal < len(r) else ""
        s_ded = str(r[c_ded] or "").strip() if c_ded is not None and c_ded < len(r) else ""
        s_price = str(r[c_price] or "").strip()
        s_pay = str(r[c_pay] or "").strip()
        flagged = s_abn == "是"
        noted = running and bool(s_note)
        joined = _detail_day(r[c_join])
        entries.append({
            "city": str(r[c_city] or "").strip(),
            "team": str(r[c_team] or "").strip(),
            "rider": rider,
            "running": running,
            "flagged": flagged,
            "abnormal": running and flagged,
            "parttime": running and s_coop == PARTTIME,
            "fulltime": running and s_coop == "全职",
            "unjoined": running and s_status == ARCHIVE_UNJOINED,
            "noted": noted,
            "maintained": running and not noted,
            "plans": running and "否" in (s_sal, s_ded),
            "price_yes": running and s_price == "是",
            "left_running": running and s_status == "离职",
            "pay_unbound": running and "未绑" in s_pay,
            "first_run": joined is not None and joined >= first_day,
        })
    return entries


def _write_analysis_xlsx(wb, ws, entries: list[dict], month: str, summary: bool, col_center_fmt, *, parttime_only: bool = False):
    from abnormal_followup import (
        ANALYSIS_CITY_FIELD,
        ANALYSIS_DATA_COLUMNS,
        ANALYSIS_DEFAULT_WIDTH,
        ANALYSIS_GROUP_TITLES,
        ANALYSIS_HEADER_FILLS,
        ANALYSIS_MERGES,
        ANALYSIS_RATIO_COLUMN,
        ANALYSIS_RATIO_FORMAT,
        ANALYSIS_SUB_HEADERS,
        ANALYSIS_TOTAL,
        ANALYSIS_TOTAL_FILL,
        ANALYSIS_WIDTHS,
        PARTTIME_ANALYSIS_DATA_COLUMNS,
        PARTTIME_ANALYSIS_GROUP_TITLES,
        PARTTIME_ANALYSIS_HEADER_FILLS,
        PARTTIME_ANALYSIS_MERGES,
        PARTTIME_ANALYSIS_SUB_HEADERS,
        PARTTIME_ANALYSIS_WIDTHS,
        _analysis_groups,
        _zh_sort_key,
    )

    data_columns = PARTTIME_ANALYSIS_DATA_COLUMNS if parttime_only else ANALYSIS_DATA_COLUMNS
    group_defs = PARTTIME_ANALYSIS_GROUP_TITLES if parttime_only else ANALYSIS_GROUP_TITLES
    sub_headers = PARTTIME_ANALYSIS_SUB_HEADERS if parttime_only else ANALYSIS_SUB_HEADERS
    merges = PARTTIME_ANALYSIS_MERGES if parttime_only else ANALYSIS_MERGES
    widths_map = PARTTIME_ANALYSIS_WIDTHS if parttime_only else ANALYSIS_WIDTHS
    header_fills = PARTTIME_ANALYSIS_HEADER_FILLS if parttime_only else ANALYSIS_HEADER_FILLS

    month_label = f"{int(month[5:7])}月"
    city_rows = sorted(_analysis_groups(entries, True, parttime_only=parttime_only), key=lambda r: _zh_sort_key(r["city"]))
    station_rows = sorted(
        _analysis_groups(entries, False, parttime_only=parttime_only),
        key=lambda r: (_zh_sort_key(r["city"]), _zh_sort_key(r["team"] or "")),
    )
    totals = [0] * (data_columns - 2)
    for row in station_rows:
        for offset, val in enumerate(row["counts"]):
            if val is not None and offset != ANALYSIS_RATIO_COLUMN - 3:
                totals[offset] += val
    total_counts = list(totals)
    total_counts[ANALYSIS_RATIO_COLUMN - 3] = None
    if not parttime_only:
        total_counts[8] = None
    total_ratio = totals[1] / totals[0] if totals[0] else None

    for c1 in range(1, data_columns + 1):
        letter = get_column_letter(c1)
        w = widths_map.get(letter, ANALYSIS_DEFAULT_WIDTH)
        ws.set_column(c1 - 1, c1 - 1, w, col_center_fmt)
    ws.freeze_panes(2, 0)
    ws.set_row(0, 20)
    ws.set_row(1, 32)

    hdr_fmts = {}
    for (first_c, last_c), argb in header_fills:
        fmt = wb.add_format({
            "font_name": "微软雅黑", "font_size": 10, "bold": True,
            "pattern": 1, "fg_color": _argb_to_hex(argb),
            "align": "center", "valign": "vcenter", "text_wrap": True, "border": 1,
        })
        for c1 in range(first_c, last_c + 1):
            hdr_fmts[c1] = fmt

    data_fmt = wb.add_format({
        "font_name": "微软雅黑", "font_size": 10,
        "align": "center", "valign": "vcenter", "border": 1,
    })
    pct_fmt = wb.add_format({
        "font_name": "微软雅黑", "font_size": 10,
        "align": "center", "valign": "vcenter", "border": 1,
        "num_format": ANALYSIS_RATIO_FORMAT,
    })
    total_fmt = wb.add_format({
        "font_name": "微软雅黑", "font_size": 10, "bold": True,
        "pattern": 1, "fg_color": _argb_to_hex(ANALYSIS_TOTAL_FILL),
        "align": "center", "valign": "vcenter", "border": 1,
    })
    total_pct_fmt = wb.add_format({
        "font_name": "微软雅黑", "font_size": 10, "bold": True,
        "pattern": 1, "fg_color": _argb_to_hex(ANALYSIS_TOTAL_FILL),
        "align": "center", "valign": "vcenter", "border": 1,
        "num_format": ANALYSIS_RATIO_FORMAT,
    })

    group_titles = {col: text.replace("{month}", month_label) for col, text in group_defs}
    group_titles[1] = ANALYSIS_CITY_FIELD
    group_titles[2] = "站点"

    # Write merged header blocks in row 1 & 2
    for rng in merges:
        start_ref, end_ref = rng.split(":")
        c1 = column_index_from_string("".join(ch for ch in start_ref if ch.isalpha()))
        r1 = int("".join(ch for ch in start_ref if ch.isdigit()))
        c2 = column_index_from_string("".join(ch for ch in end_ref if ch.isalpha()))
        r2 = int("".join(ch for ch in end_ref if ch.isdigit()))
        ws.merge_range(r1 - 1, c1 - 1, r2 - 1, c2 - 1, group_titles.get(c1, ""), hdr_fmts[c1])

    for offset, text in enumerate(sub_headers):
        c1 = 3 + offset
        ws.write_string(1, c1 - 1, text, hdr_fmts[c1])

    def emit_row(r0: int, city_val, team_val, counts: list, ratio, base_f, ratio_f):
        _write_cell_any(ws, r0, 0, city_val if city_val else None, base_f)
        _write_cell_any(ws, r0, 1, team_val if team_val else None, base_f)
        for offset, val in enumerate(counts):
            c0 = 2 + offset
            if c0 == ANALYSIS_RATIO_COLUMN - 1:
                if ratio is not None:
                    ws.write_number(r0, c0, ratio, ratio_f)
                else:
                    ws.write_blank(r0, c0, None, base_f)
            else:
                _write_cell_any(ws, r0, c0, val, base_f)

    r0 = 2
    if summary:
        for row in city_rows:
            emit_row(r0, row["city"], row["city"], row["counts"], row["ratio"], data_fmt, pct_fmt)
            r0 += 1
        emit_row(r0, "汇总", None, total_counts, total_ratio, total_fmt, total_pct_fmt)
        r0 += 1
        for row in station_rows:
            emit_row(r0, row["city"], row["team"], row["counts"], row["ratio"], data_fmt, pct_fmt)
            r0 += 1
    else:
        for row in station_rows:
            emit_row(r0, row["city"], row["team"], row["counts"], row["ratio"], data_fmt, pct_fmt)
            r0 += 1
        emit_row(r0, None, ANALYSIS_TOTAL, total_counts, total_ratio, total_fmt, total_pct_fmt)
        r0 += 1

    last_row_1based = r0
    if last_row_1based >= 3:
        ws.conditional_format(
            2,
            ANALYSIS_RATIO_COLUMN - 1,
            last_row_1based - 1,
            ANALYSIS_RATIO_COLUMN - 1,
            {
                "type": "data_bar",
                "min_type": "num",
                "min_value": 0,
                "max_type": "num",
                "max_value": 1,
                "bar_color": "#FF7C80",
            },
        )
    return len(city_rows) + len(station_rows) if summary else len(station_rows)


def _write_main_xlsx(wb, ws, main_rows: list[list], month: str, col_center_fmt, *, parttime_only: bool = False):
    month_label = f"{int(month[5:7])}月"
    base_headers = PARTTIME_HEADERS if parttime_only else HEADERS
    base_groups = PARTTIME_GROUPS if parttime_only else GROUPS
    base_merges = PARTTIME_MERGES if parttime_only else MERGES
    base_widths = PARTTIME_WIDTHS if parttime_only else WIDTHS
    base_styles = PARTTIME_HEADER_STYLES if parttime_only else HEADER_STYLES

    main_headers = tuple(h.replace("10月", month_label) for h in base_headers)

    k_longest = display_width(main_headers[10])
    l_longest = display_width(main_headers[11])
    r_longest = display_width(main_headers[17]) if not parttime_only else 0
    y_longest = display_width(main_headers[24]) if not parttime_only else 0
    for r in main_rows:
        if r[10] is not None:
            w = display_width(r[10])
            if w > k_longest:
                k_longest = w
        if r[11] is not None:
            w = display_width(r[11])
            if w > l_longest:
                l_longest = w
        if not parttime_only:
            if r[17] is not None:
                w = display_width(r[17])
                if w > r_longest:
                    r_longest = w
            if r[24] is not None:
                w = display_width(r[24])
                if w > y_longest:
                    y_longest = w
    col_widths = dict(base_widths)
    col_widths["K"] = min(max(k_longest + 2, 12), 40)
    col_widths["L"] = min(max(l_longest + 2, 14), 60)
    if not parttime_only:
        col_widths["R"] = min(max(r_longest + 2, 10), 60)
        col_widths["Y"] = min(max(y_longest + 2, 10), 60)

    for c1 in range(1, len(main_headers) + 1):
        letter = get_column_letter(c1)
        ws.set_column(c1 - 1, c1 - 1, col_widths.get(letter, 8.43), col_center_fmt)

    ws.freeze_panes(3, 0)
    ws.set_row(0, 24.75)
    ws.set_row(1, 16.5)
    ws.set_row(2, 33)

    # Build header cell formats from HEADER_STYLES
    style_cache = {}
    def get_hdr_fmt(spec, bordered=True):
        key = (*spec, bordered)
        if key not in style_cache:
            fill, color, size, bold, wrap, num_fmt = spec
            props = {
                "font_name": "微软雅黑",
                "font_size": size,
                "bold": bold,
                "font_color": _argb_to_hex(color),
                "pattern": 1,
                "fg_color": _argb_to_hex(fill),
                "align": "center",
                "valign": "vcenter",
                "text_wrap": wrap,
            }
            if bordered:
                props["border"] = 1
            if num_fmt and num_fmt != "General":
                props["num_format"] = num_fmt
            style_cache[key] = wb.add_format(props)
        return style_cache[key]

    group_texts = {addr: txt.replace("10月", month_label) for addr, txt in base_groups}
    merge_by_start = {}
    merged_coords = set()
    for rng in base_merges:
        s_ref, e_ref = rng.split(":")
        c1 = column_index_from_string("".join(ch for ch in s_ref if ch.isalpha()))
        r1 = int("".join(ch for ch in s_ref if ch.isdigit()))
        c2 = column_index_from_string("".join(ch for ch in e_ref if ch.isalpha()))
        r2 = int("".join(ch for ch in e_ref if ch.isdigit()))
        merge_by_start[s_ref] = (r1 - 1, c1 - 1, r2 - 1, c2 - 1)
        for rr in range(r1, r2 + 1):
            for cc in range(c1, c2 + 1):
                merged_coords.add((rr, cc))

    # Row 1 & Row 2 group headers (keep non-empty anchor borders, avoid internal merge gridlines where unstyled)
    center_unbordered = wb.add_format({"font_name": "微软雅黑", "font_size": 10, "align": "center", "valign": "vcenter"})
    for addr, text in group_texts.items():
        spec = base_styles[addr]
        fmt = get_hdr_fmt(spec, bordered=True)
        if addr in merge_by_start:
            r1, c1, r2, c2 = merge_by_start[addr]
            ws.merge_range(r1, c1, r2, c2, text, fmt)
        else:
            c1 = column_index_from_string("".join(ch for ch in addr if ch.isalpha()))
            r1 = int("".join(ch for ch in addr if ch.isdigit()))
            ws.write_string(r1 - 1, c1 - 1, text, fmt)

    for rr in (1, 2):
        for cc in range(1, len(main_headers) + 1):
            addr = f"{get_column_letter(cc)}{rr}"
            if (rr, cc) not in merged_coords and addr not in group_texts:
                ws.write_blank(rr - 1, cc - 1, None, center_unbordered)

    # Row 3 column headers
    for cc, text in enumerate(main_headers, 1):
        addr = f"{get_column_letter(cc)}3"
        fmt = get_hdr_fmt(base_styles[addr], bordered=True)
        ws.write_string(2, cc - 1, text, fmt)

    # Data rows (row 4..N, 0-based 3..N-1)
    cell_fmt = wb.add_format({
        "font_name": "微软雅黑", "font_size": 10,
        "align": "center", "valign": "vcenter", "border": 1,
    })
    wrap_fmt = wb.add_format({
        "font_name": "微软雅黑", "font_size": 10,
        "align": "center", "valign": "vcenter", "text_wrap": True, "border": 1,
    })
    id_fmt = wb.add_format({
        "font_name": "微软雅黑", "font_size": 10,
        "align": "center", "valign": "vcenter", "border": 1, "num_format": "0",
    })
    date_fmt = wb.add_format({
        "font_name": "微软雅黑", "font_size": 10,
        "align": "center", "valign": "vcenter", "border": 1, "num_format": "yyyy-mm-dd",
    })

    date_cols = (15, 16) if parttime_only else (15, 32)
    wrap_cols = (11,) if parttime_only else (11, 17, 24)
    for offset, row in enumerate(main_rows):
        r0 = 3 + offset
        for c0, val in enumerate(row):
            if c0 == 2 and type(val) is int:
                ws.write_number(r0, c0, val, id_fmt)
            elif c0 in date_cols:
                _write_cell_any(ws, r0, c0, val, date_fmt)
            elif c0 in wrap_cols and val is not None:
                _write_cell_any(ws, r0, c0, val, wrap_fmt)
            else:
                _write_cell_any(ws, r0, c0, val, cell_fmt)
    return main_headers


def _write_sub_sheet_xlsx(
    wb,
    ws,
    header: tuple | list,
    rows: list[tuple],
    widths: list[float] | dict[int, float],
    col_center_fmt,
    *,
    wrap_header: bool = False,
    header_height: float | None = None,
    merges: list[str] = (),
):
    col_count = max(len(header), max((len(r) for r in rows), default=0))
    for c1 in range(1, col_count + 1):
        if isinstance(widths, dict):
            w = widths.get(c1, 8.43)
        else:
            w = widths[c1 - 1] if c1 - 1 < len(widths) else 8.43
        ws.set_column(c1 - 1, c1 - 1, w, col_center_fmt)

    ws.freeze_panes(1, 0)
    if header_height is not None:
        ws.set_row(0, header_height)

    hdr_fmt = wb.add_format({
        "font_name": "微软雅黑", "font_size": 10, "bold": True,
        "pattern": 1, "fg_color": "#FBE5D6",
        "align": "center", "valign": "vcenter",
        **({"text_wrap": True} if wrap_header else {}),
    })
    data_fmt = col_center_fmt

    for rng in merges:
        try:
            s_ref, e_ref = rng.split(":")
            c1 = column_index_from_string("".join(ch for ch in s_ref if ch.isalpha()))
            r1 = int("".join(ch for ch in s_ref if ch.isdigit()))
            c2 = column_index_from_string("".join(ch for ch in e_ref if ch.isalpha()))
            r2 = int("".join(ch for ch in e_ref if ch.isdigit()))
            if r1 == 1 and r2 == 1:
                val = header[c1 - 1] if c1 - 1 < len(header) else ""
                ws.merge_range(0, c1 - 1, 0, c2 - 1, val, hdr_fmt)
        except Exception:
            pass

    for c0 in range(col_count):
        val = header[c0] if c0 < len(header) else None
        _write_cell_any(ws, 0, c0, val, hdr_fmt)

    for r_idx, row in enumerate(rows, 1):
        for c0, val in enumerate(row):
            if val is not None:
                _write_cell_any(ws, r_idx, c0, val, data_fmt)


def generate_abnormal_followup_fast(
    binding_file,
    ub_file,
    price_file,
    archive_file,
    goods_file,
    city,
    month,
    output_dir,
    log=None,
    cancelled=None,
    stamp=None,
    followup_mode="fulltime",
):
    from abnormal_followup import (
        ABNORMAL_STATUSES,
        ABSENTEE_DAYS,
        ARCHIVE_DATE_FIELD,
        ARCHIVE_FIELDS,
        ARCHIVE_UNJOINED,
        FOLLOWUP_MODE_PARTTIME,
        PARTTIME,
        RENTAL_DAY_FIELDS,
        RENTAL_SHORTAGES,
        UB_KEEP_HEADERS,
        _checkpoint,
        _detail_day,
        _evaluate_parttime_daily_price,
        _numeric_rider_id,
        _order_value,
        _pay_binding_value,
        _rider_key,
        _team_key,
        followup_filename_variant,
        normalize_followup_mode,
    )
    from price_matching import record_daily_name

    mode = normalize_followup_mode(followup_mode)
    parttime_only = mode == FOLLOWUP_MODE_PARTTIME
    variant_label = followup_filename_variant(mode)

    month = str(month)
    mon_int = int(month[5:7])
    month_label = f"{mon_int}月"
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    def progress(msg):
        if log is not None:
            log(msg)

    _checkpoint(cancelled)
    progress(f"[异常骑手跟进] 城市 {city} · {month}：读取核验与公共资料")

    with stage("read_binding"):
        bind_sheet, detail_sheet, info_sheet = _read_binding_fast(Path(binding_file), month_label)

    # 1) Single-pass analysis of 骑手详情表
    with stage("analyze_detail_once"):
        d_hdr, d_rows, _, _ = detail_sheet
        d_pos = {}
        for idx, v in enumerate(d_hdr):
            t = str(v).strip() if v is not None else ""
            if t and t not in d_pos:
                d_pos[t] = idx
        missing_d = [n for n in ("团队名称", "骑手ID", "骑手姓名", "日期", "有效完成单") if n not in d_pos]
        if missing_d:
            raise BillCollectionError("来源表缺少字段：" + "、".join(missing_d))
        c_d_team, c_d_rider, c_d_name, c_d_date, c_d_orders = (
            d_pos["团队名称"], d_pos["骑手ID"], d_pos["骑手姓名"], d_pos["日期"], d_pos["有效完成单"]
        )
        members_dict = {}
        activity = {}
        active_days = {}
        daily_name_riders = {}
        latest_day = None
        invalid_dates = 0
        for r in d_rows:
            if not any(v is not None for v in r):
                continue
            r_len = len(r)
            day = _detail_day(r[c_d_date] if c_d_date < r_len else None)
            if day is not None and (latest_day is None or day > latest_day):
                latest_day = day
            rider = _rider_key(r[c_d_rider] if c_d_rider < r_len else None)
            if not rider:
                continue
            team = r[c_d_team] if c_d_team < r_len else None
            name = r[c_d_name] if c_d_name < r_len else None
            if name is not None and not str(name).strip():
                name = None
            key = (_team_key(team), rider)
            if key not in members_dict:
                members_dict[key] = [team, rider, name]
            elif members_dict[key][2] is None and name is not None:
                members_dict[key][2] = name
            orders = _order_value(r[c_d_orders] if c_d_orders < r_len else None)
            if orders is None or orders <= 0:
                continue
            ent = activity.get(key)
            if ent is None:
                ent = [0, 0, None]
                activity[key] = ent
            ent[0] += 1
            ent[1] += orders
            if day is None:
                invalid_dates += 1
            else:
                active_days.setdefault(key, set()).add(day)
                if name is not None:
                    record_daily_name(daily_name_riders, day.isoformat(), team, name, rider)
                if ent[2] is None or day > ent[2]:
                    ent[2] = day
        members = list(members_dict.values())

    # 2) Identity lookup from 骑手信息表 & binding status from 骑手绑定情况
    i_hdr, i_rows, _, _ = info_sheet
    i_pos = {}
    for idx, v in enumerate(i_hdr):
        t = str(v).strip() if v is not None else ""
        if t and t not in i_pos:
            i_pos[t] = idx
    if "骑手ID" not in i_pos or "身份证" not in i_pos:
        raise BillCollectionError("来源表缺少字段：" + "、".join(n for n in ("骑手ID", "身份证") if n not in i_pos))
    c_i_rider, c_i_card = i_pos["骑手ID"], i_pos["身份证"]
    identity_map = {}
    for r in i_rows:
        if not any(v is not None for v in r):
            continue
        rk = _rider_key(r[c_i_rider] if c_i_rider < len(r) else None)
        if rk and rk not in identity_map:
            identity_map[rk] = r[c_i_card] if c_i_card < len(r) else None

    b_hdr, b_rows, _, _ = bind_sheet
    b_pos = {}
    for idx, v in enumerate(b_hdr):
        t = str(v).strip() if v is not None else ""
        if t and t not in b_pos:
            b_pos[t] = idx
    if "骑手身份证" not in b_pos or "绑定情况" not in b_pos:
        raise BillCollectionError("来源表缺少字段：" + "、".join(n for n in ("骑手身份证", "绑定情况") if n not in b_pos))
    c_b_card, c_b_status = b_pos["骑手身份证"], b_pos["绑定情况"]
    bind_statuses = {}
    for r in b_rows:
        card = r[c_b_card] if c_b_card < len(r) else None
        if card is None:
            continue
        c_str = str(card)
        if c_str not in bind_statuses:
            st_val = r[c_b_status] if c_b_status < len(r) else None
            bind_statuses[c_str] = "" if st_val is None else str(st_val)

    _checkpoint(cancelled)
    # 3) UB 18-col projection + binding pairs (全职模式需要)
    ub_titles, ub_rows, ub_widths, ub_pairs = [], [], [], {}
    if not parttime_only:
        with stage("read_ub"):
            preamble, _, ub_titles, ub_rows, ub_widths, ub_pairs = _read_ub_fast(Path(ub_file), cancelled)

    _checkpoint(cancelled)
    # 4) Price archive (cached across cities in worker process)
    cache = shared_cache()
    with stage("read_price"):
        if cache is not None and cache.reuse_tables:
            price_idx = cache.immutable(price_file, ("followup_price_index_v2",), _load_price_index)
        else:
            price_idx = _load_price_index(str(price_file))
        price_hdr, price_rows, price_disp_widths, price_stats, daily_price_index = _query_price_index(
            price_idx, month, city
        )
        price_widths = [column_width(w) for w in price_disp_widths]

    _checkpoint(cancelled)
    # 5) Rider archive (cached across cities in worker process)
    with stage("read_archive"):
        if cache is not None and cache.reuse_tables:
            archive_idx = cache.immutable(archive_file, ("followup_archive_index_v1",), _load_archive_index)
        else:
            archive_idx = _load_archive_index(str(archive_file))
        norm_city = rider_archive.normalize_city(city)
        archive_rows, archive_disp_widths, archive_lookup = archive_idx.by_city.get(
            norm_city, ([], [display_width(n) for n in rider_archive.COLUMNS], {})
        )
        archive_widths = [column_width(w) for w in archive_disp_widths]

    _checkpoint(cancelled)
    # 6) Goods rental (全职模式需要)
    rental_hdr, rental_rows, rental_widths, rental_totals = [], [], [], {}
    if not parttime_only:
        with stage("read_rental"):
            rental_hdr, rental_rows, rental_widths, rental_totals, r_before, r_revoked, _ = _read_rental_fast(
                Path(goods_file), month
            )

    # 7) Assemble main table columns (33 cols for fulltime, 17 cols for parttime)
    with stage("fill_main"):
        main_rows: list[list] = []
        abn_count = 0
        for team, rider, name in members:
            t_key = _team_key(team)
            act = activity.get((t_key, rider))
            days_cnt, orders_cnt, last_d = act if act is not None else (0, 0, None)
            if not orders_cnt or orders_cnt <= 0:
                continue
            if isinstance(orders_cnt, float) and orders_cnt.is_integer():
                orders_cnt = int(orders_cnt)

            card = identity_map.get(rider)
            pay_binding = _pay_binding_value(bind_statuses, card)
            arch_vals = archive_lookup.get(card)
            if arch_vals is None:
                a_type = a_status = a_source = a_vac = ARCHIVE_UNJOINED
                join_val = ARCHIVE_UNJOINED
            else:
                a_type, a_status, a_source, a_vac = arch_vals[0], arch_vals[1], arch_vals[2], arch_vals[3]
                j_day = _detail_day(arch_vals[4])
                join_val = datetime.combine(j_day, dtime.min) if j_day is not None else arch_vals[4]

            if str(a_type or "").strip() == PARTTIME:
                rider_days = active_days.get((t_key, rider), set())
                p_flag, p_val, p_missing = _evaluate_parttime_daily_price(
                    rider_days, team, rider, name, card, daily_price_index, daily_name_riders
                )
            else:
                p_flag, p_val, p_missing = "否", None, None

            last_dt = datetime.combine(last_d, dtime.min) if last_d is not None else None

            if parttime_only:
                row = [
                    city,
                    team,
                    _numeric_rider_id(rider),
                    name,
                    card,
                    a_type,
                    a_status,
                    a_source,
                    a_vac,
                    p_flag,
                    p_val,
                    p_missing,
                    pay_binding,
                    int(days_cnt),
                    orders_cnt,
                    last_dt,
                    join_val,
                ]
                main_rows.append(row)
                continue

            row = [None] * 33
            row[0] = city
            row[1] = team
            row[2] = _numeric_rider_id(rider)
            row[3] = name
            row[4] = card
            row[5], row[6], row[7], row[8] = a_type, a_status, a_source, a_vac
            row[9], row[10], row[11] = p_flag, p_val, p_missing
            row[12] = pay_binding
            row[13] = int(days_cnt)
            row[14] = orders_cnt
            row[15] = last_dt
            row[32] = join_val

            # Abnormal flags: 是否异常骑手(16), 异常原因(17), 薪资方案(25), 扣款方案(26)
            flags = ub_pairs.get((t_key, rider))
            reasons = []
            st_text = str(row[6] or "").strip()
            if st_text in ABNORMAL_STATUSES:
                reasons.append(f"状态{st_text}")
            if last_d is None:
                reasons.append("当月无有效完单")
            elif latest_day is not None and (latest_day - last_d).days >= ABSENTEE_DAYS:
                reasons.append(f"{ABSENTEE_DAYS}天以上未出勤")
            sal_ok = "是" if flags and flags.get("薪资方案") else "否"
            ded_ok = "是" if flags and flags.get("扣款方案") else "否"
            if sal_ok == "否":
                reasons.append("薪资方案未绑定")
            if ded_ok == "否":
                reasons.append("扣款方案未绑定")
            row[25] = sal_ok
            row[26] = ded_ok
            if reasons:
                abn_count += 1
                row[16] = "是"
                row[17] = "；".join(reasons)
            else:
                row[16] = "否"
                row[17] = ""

            # Rental days: 租车天数(22), 住宿天数(23), 备注(24), 是否需跟进城市维护(27)
            r_ent = rental_totals.get((t_key, rider))
            bike_days = (r_ent or {}).get("电动车", 0)
            dorm_days = (r_ent or {}).get("住宿", 0)
            row[22] = bike_days
            row[23] = dorm_days
            shortages = []
            if row[13] > bike_days:
                shortages.append("租车天数少于出勤天数")
            if row[13] > dorm_days:
                shortages.append("住宿天数少于出勤天数")
            note_txt = "；".join(shortages)
            row[24] = note_txt or None
            row[27] = "是" if note_txt else "否"
            main_rows.append(row)

    # 8) Stream write sheets with XlsxWriter + compression(3)
    year, mon = (int(part) for part in month.split("-"))
    target = output_dir / archive_filename(
        city,
        "abnormal_followup",
        f"{month}-01",
        f"{month}-{monthrange(year, mon)[1]:02d}",
        suffix=".xlsx",
        stamp=stamp,
        variant=variant_label,
    )
    tmp_target = output_dir / (f".{target.stem}.tmp.xlsx")

    with stage("save_workbook"):
        wb = xlsxwriter.Workbook(
            str(tmp_target),
            {"strings_to_formulas": False, "strings_to_urls": False},
        )
        wb.worksheet_class = _ExactWidthWorksheet
        closed = False
        try:
            col_center_fmt = wb.add_format({
                "font_name": "微软雅黑", "font_size": 10, "align": "center", "valign": "vcenter"
            })
            target_sheets = PARTTIME_SHEETS if parttime_only else SHEETS
            ws_map = {}
            for tmpl_title in target_sheets:
                real_title = tmpl_title.replace("10月", month_label)
                ws_map[tmpl_title] = wb.add_worksheet(real_title)

            main_headers = _write_main_xlsx(
                wb, ws_map["10月异常骑手跟进表"], main_rows, month, col_center_fmt, parttime_only=parttime_only
            )
            entries = _extract_analysis_entries(main_rows, main_headers, month)
            station_cnt = _write_analysis_xlsx(
                wb, ws_map["分析表"], entries, month, False, col_center_fmt, parttime_only=parttime_only
            )

            for tmpl_key, src_pack in (
                ("10月骑手绑定情况", bind_sheet),
                ("10月骑手详情表", detail_sheet),
                ("10月骑手信息表", info_sheet),
            ):
                s_hdr, s_rows, s_widths, s_merges = src_pack
                _write_sub_sheet_xlsx(wb, ws_map[tmpl_key], s_hdr, s_rows, s_widths, col_center_fmt, merges=s_merges)

            if not parttime_only:
                _write_sub_sheet_xlsx(
                    wb,
                    ws_map["10月风神薪资方案绑定"],
                    ub_titles,
                    ub_rows,
                    ub_widths,
                    col_center_fmt,
                    wrap_header=True,
                    header_height=30,
                )
            _write_sub_sheet_xlsx(wb, ws_map["10月新蓝橙兼职价格档案"], price_hdr, price_rows, price_widths, col_center_fmt)
            _write_sub_sheet_xlsx(
                wb, ws_map["10月新蓝橙骑手档案"], rider_archive.COLUMNS, archive_rows, archive_widths, col_center_fmt
            )
            if not parttime_only:
                _write_sub_sheet_xlsx(wb, ws_map["10月电动车住宿租用"], rental_hdr, rental_rows, rental_widths, col_center_fmt)

            with compression(3):
                wb.close()
            closed = True
            tmp_target.replace(target)
        finally:
            if not closed:
                try:
                    wb.close()
                except Exception:
                    pass
            tmp_target.unlink(missing_ok=True)

    mode_note = f"（{variant_label}）"
    progress(
        f"[异常骑手跟进{mode_note}] {city} · {month} 已生成：{len(main_rows)} 名骑手"
        + (f"（{station_cnt} 个站点）" if parttime_only else f"（异常 {abn_count} 人，{station_cnt} 个站点）")
        + f"→ {target.name}"
    )
    return target


def build_followup_summaries_fast(root, config, files, items, cancelled):
    from abnormal_followup import (
        ANALYSIS_FIELD,
        FOLLOWUP_MODE_PARTTIME,
        UB_HEADER_ROWS,
        _SUMMARY_HEADER_ROWS,
        _checkpoint,
        _detail_day,
        _numeric_rider_id,
        _sheet_suffix,
        followup_filename_variant,
        normalize_followup_mode,
    )

    if "abnormal_followup" not in config.get("datasets", ()) or len(config.get("cities", ())) < 2:
        return []
    mode = normalize_followup_mode(config.get("followup_mode"))
    parttime_only = mode == FOLLOWUP_MODE_PARTTIME
    variant_label = followup_filename_variant(mode)
    col_count = 17 if parttime_only else 33
    date_cols = (15, 16) if parttime_only else (15, 32)
    target_sheets = PARTTIME_SHEETS if parttime_only else SHEETS
    sub_suffixes = (
        ("骑手绑定情况", "骑手详情表", "骑手信息表", "新蓝橙兼职价格档案", "新蓝橙骑手档案")
        if parttime_only
        else (
            "骑手绑定情况",
            "骑手详情表",
            "骑手信息表",
            "风神薪资方案绑定",
            "新蓝橙兼职价格档案",
            "新蓝橙骑手档案",
            "电动车住宿租用",
        )
    )

    root = Path(root).resolve()
    wanted = [v for v in items if v.get("dataset") == "abnormal_followup"]
    results = []

    for month in sorted({v["start"][:7] for v in wanted}):
        selected = [v for v in wanted if v["start"][:7] == month]
        successful = {v["city"] for v in selected if v["status"] == "success"}
        sources = [
            v
            for v in files
            if v.get("dataset") == "abnormal_followup"
            and v.get("artifact_role") != "summary"
            and v.get("start", "")[:7] == month
            and v.get("city") in successful
        ]
        if len(sources) < 2:
            continue
        sources = sorted(sources, key=lambda v: v["city"])
        source_paths = []
        for info in sources:
            path = (root / info["relative_path"]).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                raise BillCollectionError("异常骑手跟进汇总来源文件无效")
            source_paths.append((info["city"], path))

        month_label = f"{int(month[5:7])}月"
        combined_main: list[list] = []
        sub_headers: dict[str, tuple] = {}
        sub_rows: dict[str, list[tuple]] = {}
        sub_widths: dict[str, dict[int, float]] = {}

        for idx, (_, path) in enumerate(source_paths):
            _checkpoint(cancelled)
            sheets, xml_meta = _read_sheets_fast(path)
            by_suffix = {_sheet_suffix(title): (title, rows) for title, rows in sheets}

            if "异常骑手跟进表" not in by_suffix:
                raise BillCollectionError("汇总来源缺少子表：异常骑手跟进表")
            _, m_rows = by_suffix["异常骑手跟进表"]
            for r in m_rows[3:]:
                if not any(v is not None for v in r):
                    continue
                vals = list(r[:col_count])
                if len(vals) < col_count:
                    vals.extend([None] * (col_count - len(vals)))
                if vals[2] is not None:
                    vals[2] = _numeric_rider_id(vals[2])
                for d_col in date_cols:
                    if vals[d_col] is not None and not isinstance(vals[d_col], datetime):
                        d_parsed = _detail_day(vals[d_col])
                        if d_parsed is not None:
                            vals[d_col] = datetime.combine(d_parsed, dtime.min)
                combined_main.append(vals)

            for sfx in sub_suffixes:
                if sfx not in by_suffix:
                    raise BillCollectionError(f"汇总来源缺少子表：{sfx}")
                real_title, s_rows = by_suffix[sfx]
                hdr_cnt = _SUMMARY_HEADER_ROWS.get(sfx, 1)
                if idx == 0:
                    sub_headers[sfx] = s_rows[hdr_cnt - 1] if len(s_rows) >= hdr_cnt else ()
                    sub_rows[sfx] = []
                    sub_widths[sfx] = dict(xml_meta.get(real_title, {}).get("widths", {}))
                else:
                    for col_i, w_val in xml_meta.get(real_title, {}).get("widths", {}).items():
                        if w_val > sub_widths[sfx].get(col_i, 0):
                            sub_widths[sfx][col_i] = w_val
                for r in s_rows[hdr_cnt:]:
                    if any(v is not None for v in r):
                        sub_rows[sfx].append(r)

        if "新蓝橙骑手档案" in sub_rows:
            sub_rows["新蓝橙骑手档案"].sort(
                key=lambda r: rider_archive.project_sort_key(r[0] if r else None)
            )

        target = root / archive_filename(
            "多城市汇总",
            "abnormal_followup",
            sources[0]["start"],
            sources[0]["end"],
            suffix=".xlsx",
            stamp=config.get("archive_created_at"),
            variant=variant_label,
        )
        tmp_target = root / (f".{target.stem}.tmp.xlsx")

        wb = xlsxwriter.Workbook(
            str(tmp_target),
            {"strings_to_formulas": False, "strings_to_urls": False},
        )
        wb.worksheet_class = _ExactWidthWorksheet
        closed = False
        try:
            col_center_fmt = wb.add_format({
                "font_name": "微软雅黑", "font_size": 10, "align": "center", "valign": "vcenter"
            })
            ws_map = {}
            for tmpl_title in target_sheets:
                real_title = tmpl_title.replace("10月", month_label)
                ws_map[_sheet_suffix(real_title)] = wb.add_worksheet(real_title)

            main_headers = _write_main_xlsx(
                wb, ws_map["异常骑手跟进表"], combined_main, month, col_center_fmt, parttime_only=parttime_only
            )
            entries = _extract_analysis_entries(combined_main, main_headers, month)
            _write_analysis_xlsx(
                wb, ws_map[ANALYSIS_FIELD], entries, month, True, col_center_fmt, parttime_only=parttime_only
            )

            for sfx in sub_suffixes:
                is_ub = sfx == "风神薪资方案绑定"
                _write_sub_sheet_xlsx(
                    wb,
                    ws_map[sfx],
                    sub_headers[sfx],
                    sub_rows[sfx],
                    sub_widths[sfx],
                    col_center_fmt,
                    wrap_header=is_ub,
                    header_height=30 if is_ub else None,
                )

            with compression(3):
                wb.close()
            closed = True
            tmp_target.replace(target)
        finally:
            if not closed:
                try:
                    wb.close()
                except Exception:
                    pass
            tmp_target.unlink(missing_ok=True)

        with target.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        results.append({
            "city": "多城市汇总",
            "dataset": "abnormal_followup",
            "artifact_role": "summary",
            "start": sources[0]["start"],
            "end": sources[0]["end"],
            "name": target.name,
            "relative_path": target.name,
            "bytes": target.stat().st_size,
            "sha256": digest,
        })
    return results
