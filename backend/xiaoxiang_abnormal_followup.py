"""小象超市「异常骑手跟进」多城市生成引擎（纯 XlsxWriter 流式写出，无模板 I/O）。

依赖 5 项跨平台全量源表（不依赖风神登录）：
- 小象灯塔：骑手档案（rider_archive）、日维度骑手分析（rider_daily）
- 新蓝橙：兼职价格档案（lcmdr_part_price）、骑手档案（lcmdr_archive）
- 商翼：白泽员工资料（baize_employees）

工作簿固定 7 张子表（不含说明、风神薪资方案绑定、电动车住宿租用、骑手出勤明细）：
1. 分析表
2. {M}月小象异常骑手跟进表
3. {M}月小象骑手档案
4. {M}月日维度骑手分析
5. {M}月商翼绑定情况
6. {M}月新蓝橙兼职价格档案
7. {M}月新蓝橙骑手档案
"""
from __future__ import annotations

from calendar import monthrange
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dtime
from pathlib import Path
import re

from openpyxl import load_workbook
import xlsxwriter

from abnormal_followup import (
    ABNORMAL_STATUSES,
    ABSENTEE_DAYS,
    ARCHIVE_UNJOINED,
    PARTTIME,
    _detail_day,
    _numeric_rider_id,
    _order_value,
    _rider_key,
    _team_key,
    _zh_sort_key,
)
from download_archive import archive_filename
from fengshen_bill import BillCollectionError
from generation_performance import stage
import rider_archive
from workbook_policy import compression


XIAOXIANG_PROJECT = '小象超市'
UNASSIGNED_CITY = '未归属城市'
BAIZE_SIGNED_STATUS = '已签约'

_STATION_CODE_CITY = {
    'SZ': '深圳',
    'HZ': '惠州',
    'ST': '汕头',
    'CZ': '潮州',
    'GZ': '广州',
    'DG': '东莞',
    'FS': '佛山',
    'ZS': '中山',
    'ZH': '珠海',
    'BJ': '北京',
    'SH': '上海',
    'TJ': '天津',
    'NB': '宁波',
    'QZ': '泉州',
    'SG': '韶关',
    'SY': '三亚',
    'TZ': '台州',
    'CD': '成都',
    'WH': '武汉',
    'NJ': '南京',
    'SU': '苏州',
    'XA': '西安',
    'CQ': '重庆',
    'CS': '长沙',
    'ZZ': '郑州',
}
_STATION_CODE_RE = re.compile(r'-([A-Z]{2})\d{3,5}\b')

MAIN_GROUPS = (
    (0, 15, '骑手信息'),
)

# 分析表配色（复刻风神四色两行表头 + 天蓝汇总行）
_ANALYSIS_HEADER_FILLS = (
    ((0, 1), '#FFFF00'),
    ((2, 6), '#92D050'),
    ((7, 9), '#FFFF00'),
    ((10, 12), '#FFC000'),
)
_ANALYSIS_TOTAL_FILL = '#00B0F0'
_ANALYSIS_SUB_HEADERS = (
    '跑单骑手', '兼职骑手', '全职骑手', '跑单未入职\n骑手', '兼职占比',
    '异常骑手\n人数', '在职状态\n异常', '3天以上\n未出勤',
)


def _norm_name(value) -> str:
    if value is None:
        return ''
    return re.sub(r'\s+', '', str(value)).strip()


def _clean_site(value) -> str:
    if value is None:
        return ''
    return re.sub(r'[\s\u3000\xa0]+', '', str(value)).strip()


def _format_dates_streak(days: list[date]) -> str:
    """对齐兼职核算的无单价日期连续段格式化（如 1日-3日、5日）。"""
    if not days:
        return ''
    ordered = sorted(set(days))
    streaks: list[list[date]] = []
    cur = [ordered[0]]
    for d in ordered[1:]:
        if (d - cur[-1]).days == 1:
            cur.append(d)
        else:
            streaks.append(cur)
            cur = [d]
    streaks.append(cur)
    parts = [
        f'{st[0].day}日' if st[0] == st[-1] else f'{st[0].day}日-{st[-1].day}日'
        for st in streaks
    ]
    return '、'.join(parts)


def _checkpoint(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise BillCollectionError('小象异常骑手跟进任务已取消')


def _norm_city(value) -> str:
    text = str(value or '').strip()
    if text.endswith('市') and len(text) > 1:
        text = text[:-1]
    return text


def _id_card_key(value) -> str:
    if value is None:
        return ''
    return re.sub(r'\s+', '', str(value)).upper()


def _city_from_station_name(station_name: str) -> str:
    m = _STATION_CODE_RE.search(str(station_name or '').upper())
    if m:
        return _STATION_CODE_CITY.get(m.group(1), '')
    return ''


def _read_excel_rows(path: Path, cancelled=None):
    """Read first non-empty sheet as (header_tuple, list_of_row_tuples).

    Prefer Rust-backed python_calamine for 6-10x faster xlsx parsing, falling
    back to openpyxl when unavailable or for unsupported formats.
    """
    _checkpoint(cancelled)
    try:
        from python_calamine import CalamineWorkbook
    except ImportError:
        CalamineWorkbook = None
    if CalamineWorkbook is not None:
        try:
            wb = CalamineWorkbook.from_path(str(path))
            raw_rows = wb.get_sheet_by_index(0).to_python(skip_empty_area=True)
            header = None
            start_idx = 0
            for idx, row in enumerate(raw_rows):
                if row and any(v is not None and str(v).strip() != '' for v in row):
                    header = tuple('' if v is None else str(v).strip() for v in row)
                    start_idx = idx + 1
                    break
            if not header:
                return (), []
            rows = []
            for offset, row in enumerate(raw_rows[start_idx:], 1):
                if offset % 2000 == 0:
                    _checkpoint(cancelled)
                if row and any(v is not None and str(v).strip() != '' for v in row):
                    rows.append(tuple(None if v == '' else v for v in row))
            return header, rows
        except Exception:
            pass
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb.active
        it = ws.iter_rows(values_only=True)
        header = None
        for row in it:
            if row and any(v is not None and str(v).strip() != '' for v in row):
                header = tuple('' if v is None else str(v).strip() for v in row)
                break
        if not header:
            return (), []
        rows = []
        for idx, row in enumerate(it, 1):
            if idx % 2000 == 0:
                _checkpoint(cancelled)
            if row and any(v is not None and str(v).strip() != '' for v in row):
                rows.append(tuple(row))
        return header, rows
    finally:
        wb.close()


def _col_index(header: tuple[str, ...], *candidates: str) -> int | None:
    for cand in candidates:
        for idx, name in enumerate(header):
            if name == cand:
                return idx
    for cand in candidates:
        for idx, name in enumerate(header):
            if name.endswith(cand):
                return idx
    return None


def _read_rider_daily(path: Path, cancelled=None):
    """Parse 日维度骑手分析 -> (header, raw_rows, activity_map, latest_day, site_id_by_name)."""
    header, rows = _read_excel_rows(path, cancelled)
    if not header:
        raise BillCollectionError('日维度骑手分析缺少表头')
    day_col = _col_index(header, '日期', '业务日期')
    rider_col = _col_index(header, '骑手ID', '骑手id')
    name_col = _col_index(header, '骑手名称', '骑手姓名')
    site_id_col = _col_index(header, '配送站点ID', '站点ID', '站点id')
    site_name_col = _col_index(header, '配送站点name', '配送站点名称', '站点名称', '团队名称')
    orders_col = _col_index(header, '配送完成单量', '完成单量', '有效完单量', '完单量')
    if any(c is None for c in (day_col, rider_col, site_name_col, orders_col)):
        raise BillCollectionError('日维度骑手分析缺少必要字段（日期/骑手ID/配送站点name/配送完成单量）')

    # Aggregate per (team_key, rider_key)
    buckets = {}
    latest_day: date | None = None
    site_id_by_name: dict[str, str] = {}
    for row in rows:
        day = _detail_day(row[day_col] if day_col < len(row) else None)
        if day is not None and (latest_day is None or day > latest_day):
            latest_day = day
        rider = _rider_key(row[rider_col] if rider_col < len(row) else None)
        site_name = str(row[site_name_col] if site_name_col < len(row) else '').strip()
        if not rider or not site_name:
            continue
        t_key = _team_key(site_name)
        if site_id_col is not None and site_id_col < len(row) and row[site_id_col] is not None:
            sid = str(row[site_id_col]).strip()
            if sid:
                site_id_by_name.setdefault(t_key, sid)
        orders = _order_value(row[orders_col] if orders_col < len(row) else None) or 0.0
        rider_name = str(row[name_col] if name_col is not None and name_col < len(row) and row[name_col] is not None else '').strip()

        rec = buckets.get((t_key, rider))
        if rec is None:
            rec = {'team': site_name, 'rider': rider, 'name': rider_name, 'days': set(), 'orders': 0.0, 'last': None}
            buckets[(t_key, rider)] = rec
        elif not rec['name'] and rider_name:
            rec['name'] = rider_name

        if orders > 0:
            rec['orders'] += orders
            if day is not None:
                rec['days'].add(day)
                if rec['last'] is None or day > rec['last']:
                    rec['last'] = day

    return header, rows, buckets, latest_day, site_id_by_name


def _read_xiaoxiang_archive(path: Path, cancelled=None):
    """Parse 小象骑手档案 -> (header, rows, by_rider_id)."""
    header, rows = _read_excel_rows(path, cancelled)
    if not header:
        raise BillCollectionError('小象骑手档案缺少表头')
    rider_col = _col_index(header, '骑手ID', '骑手id')
    name_col = _col_index(header, '姓名', '骑手姓名')
    id_col = _col_index(header, '身份证号', '身份证')
    site_col = _col_index(header, '所属站点', '站点名称', '站点')
    join_col = _col_index(header, '入职时间', '开始服务时间', '入职日期')
    if rider_col is None:
        raise BillCollectionError('小象骑手档案缺少「骑手ID」列')

    by_rider = {}
    for row in rows:
        rider = _rider_key(row[rider_col] if rider_col < len(row) else None)
        if not rider:
            continue
        card = _id_card_key(row[id_col] if id_col is not None and id_col < len(row) else None)
        rname = str(row[name_col] if name_col is not None and name_col < len(row) and row[name_col] is not None else '').strip()
        site = str(row[site_col] if site_col is not None and site_col < len(row) and row[site_col] is not None else '').strip()
        jdate = row[join_col] if join_col is not None and join_col < len(row) else None
        prev = by_rider.get(rider)
        if prev is None or (not prev['card'] and card):
            by_rider[rider] = {'card': card, 'name': rname, 'site': site, 'join': jdate}
    return header, rows, by_rider


def _read_baize_employees(path: Path, cancelled=None):
    """Parse 商翼白泽员工资料 -> (header, rows, signed_id_cards)."""
    header, rows = _read_excel_rows(path, cancelled)
    if not header:
        raise BillCollectionError('商翼员工资料缺少表头')
    id_col = _col_index(header, '身份证号', '身份证')
    status_col = _col_index(header, '状态', '签约状态')
    group_col = _col_index(header, '小组名称', '项目', '分组')
    if id_col is None:
        raise BillCollectionError('商翼员工资料缺少「身份证号」列')

    signed_cards: set[str] = set()
    xiaoxiang_rows = []
    for row in rows:
        card = _id_card_key(row[id_col] if id_col < len(row) else None)
        status = str(row[status_col] if status_col is not None and status_col < len(row) and row[status_col] is not None else '').strip()
        if card and (status_col is None or status == BAIZE_SIGNED_STATUS):
            signed_cards.add(card)
        group_name = str(row[group_col] if group_col is not None and group_col < len(row) and row[group_col] is not None else '').strip()
        if XIAOXIANG_PROJECT in group_name or '小象' in group_name:
            xiaoxiang_rows.append(row)
    return header, (xiaoxiang_rows if xiaoxiang_rows else rows), signed_cards


def _read_lanorange_archive(path: Path, cancelled=None):
    """Parse 新蓝橙骑手档案（保留小象超市项目）.

    Returns:
      (columns, rows_by_city, all_rows, lookup_by_card, site_to_city,
       card_by_rider_id, card_by_site_name)
    """
    raw_rows = None
    try:
        from python_calamine import CalamineWorkbook
    except ImportError:
        CalamineWorkbook = None
    if CalamineWorkbook is not None:
        try:
            wb = CalamineWorkbook.from_path(str(path))
            sheet_name = '骑手档案' if '骑手档案' in wb.sheet_names else wb.sheet_names[0]
            raw_rows = wb.get_sheet_by_name(sheet_name).to_python(skip_empty_area=True)
        except Exception:
            raw_rows = None

    if raw_rows is not None:
        if not raw_rows:
            raise BillCollectionError('新蓝橙骑手档案缺少表头')
        raw_header = raw_rows[0]
        data_iter = (
            tuple(None if v == '' else v for v in row)
            for row in raw_rows[1:]
        )
        wb_to_close = None
    else:
        wb_to_close = load_workbook(path, read_only=True, data_only=True)
        ws = wb_to_close['骑手档案'] if '骑手档案' in wb_to_close.sheetnames else wb_to_close.active
        it = ws.iter_rows(values_only=True)
        raw_header = next(it, None)
        if not raw_header:
            wb_to_close.close()
            raise BillCollectionError('新蓝橙骑手档案缺少表头')
        data_iter = it

    try:
        header = tuple('' if v is None else str(v).strip() for v in raw_header)
        idx_map = {name: i for i, name in enumerate(header) if name}
        missing = [c for c in rider_archive.COLUMNS if c not in idx_map]
        if missing:
            raise BillCollectionError('新蓝橙骑手档案缺少字段：' + '、'.join(missing))
        order = [idx_map[c] for c in rider_archive.COLUMNS]
        proj_pos = rider_archive.COLUMNS.index('项目')
        city_pos = rider_archive.COLUMNS.index('城市')
        site_pos = rider_archive.COLUMNS.index('站点')
        rider_pos = rider_archive.COLUMNS.index('骑手ID')
        name_pos = rider_archive.COLUMNS.index('姓名')
        card_pos = rider_archive.COLUMNS.index('身份证号')
        type_pos = rider_archive.COLUMNS.index('骑手类型')
        status_pos = rider_archive.COLUMNS.index('在职状态')
        source_pos = rider_archive.COLUMNS.index('招聘来源')
        vac_pos = rider_archive.COLUMNS.index('是否寒暑假工')
        join_pos = rider_archive.COLUMNS.index('入职日期')

        all_rows = []
        rows_by_city: dict[str, list[tuple]] = defaultdict(list)
        lookup: dict[str, tuple] = {}
        site_to_city: dict[str, str] = {}
        cards_by_rider_id: dict[str, set[str]] = defaultdict(set)
        cards_by_site_name: dict[tuple[str, str], set[str]] = defaultdict(set)
        sites_by_core: dict[str, set[str]] = defaultdict(set)

        from station_names import station_core as _station_core

        for idx, row in enumerate(data_iter, 1):
            if idx % 2000 == 0:
                _checkpoint(cancelled)
            if not row or not any(v is not None for v in row):
                continue
            vals = tuple(row[pos] if pos < len(row) else None for pos in order)
            proj = str(vals[proj_pos] or '').strip()
            if proj and XIAOXIANG_PROJECT not in proj and '小象' not in proj:
                continue
            city = _norm_city(vals[city_pos])
            site = str(vals[site_pos] or '').strip()
            t_key = _team_key(site) if site else ''
            if t_key:
                if city:
                    site_to_city.setdefault(t_key, city)
                core = _station_core(t_key)
                if core:
                    sites_by_core[core].add(t_key)
            all_rows.append(vals)
            if city:
                rows_by_city[city].append(vals)
            card = _id_card_key(vals[card_pos])
            if card:
                if card not in lookup:
                    lookup[card] = (
                        vals[type_pos],
                        vals[status_pos],
                        vals[source_pos],
                        vals[vac_pos],
                        vals[join_pos],
                        city,
                    )
                rider_id = _rider_key(vals[rider_pos])
                if rider_id:
                    cards_by_rider_id[rider_id].add(card)
                r_name = _norm_name(vals[name_pos])
                if t_key and r_name:
                    cards_by_site_name[(t_key, r_name)].add(card)

        # 仅保留唯一匹配到的身份证号，防止重名或异常脏数据误匹配
        card_by_rider_id = {k: next(iter(v)) for k, v in cards_by_rider_id.items() if len(v) == 1}
        return (
            rider_archive.COLUMNS, rows_by_city, all_rows, lookup, site_to_city,
            card_by_rider_id, dict(cards_by_site_name), dict(sites_by_core),
        )
    finally:
        if wb_to_close is not None:
            wb_to_close.close()


def _read_lanorange_price(path: Path, cancelled=None):
    """Parse 新蓝橙兼职价格档案，构建与兼职核算一致的按日取价索引.

    Returns:
      (header, rows_by_city, all_rows, positive_price_cards, daily_index)
    """
    from price_matching import UniqueNamePrices, _price_number, price_rider_column, record_price_station

    header, rows = _read_excel_rows(path, cancelled)
    if not header:
        return (), {}, [], set(), None
    proj_col = _col_index(header, '项目', '项目名称')
    city_col = _col_index(header, '城市', '城市名称')
    date_col = _col_index(header, '日期', '业务日期', '出勤日期')
    site_col = _col_index(header, '站点', '站点名称', '团队名称', '配送站点name')
    card_col = _col_index(header, '身份证号', '身份证', '骑手身份证')
    rider_col = price_rider_column(header)
    name_col = _col_index(header, '姓名', '骑手姓名', '骑手名称')
    price_col = _col_index(header, '单价', '兼职单价', '基础单价', '价格')

    all_rows = []
    rows_by_city: dict[str, list[tuple]] = defaultdict(list)
    positive_cards: set[str] = set()
    has_daily = date_col is not None and site_col is not None
    by_idcard: dict[tuple[str, str, str], object] = {}
    by_rider_id: dict[tuple[str, str, str], object] = {}
    by_name = UniqueNamePrices()
    site_by_date_core: dict[str, dict[str, set[str]]] = {}

    for row in rows:
        if proj_col is not None and proj_col < len(row):
            proj = str(row[proj_col] or '').strip()
            if proj and XIAOXIANG_PROJECT not in proj and '小象' not in proj:
                continue
        all_rows.append(row)
        city = _norm_city(row[city_col] if city_col is not None and city_col < len(row) else '')
        if city:
            rows_by_city[city].append(row)

        raw_price = row[price_col] if (price_col is not None and price_col < len(row)) else 1
        valid_price = (_price_number(raw_price) is not None) if price_col is not None else True
        card = _id_card_key(row[card_col] if (card_col is not None and card_col < len(row)) else None)
        if card and valid_price:
            positive_cards.add(card)

        if has_daily and valid_price:
            day = _detail_day(row[date_col] if date_col < len(row) else None)
            site = _clean_site(row[site_col] if site_col < len(row) else None)
            if day is None or not site:
                continue
            day_iso = day.isoformat()
            record_price_station(site_by_date_core, day_iso, site)
            r_id = _rider_key(row[rider_col] if (rider_col is not None and rider_col < len(row)) else None)
            r_name = _norm_name(row[name_col] if (name_col is not None and name_col < len(row)) else None)
            if card:
                by_idcard[(day_iso, site, card)] = raw_price
            if r_id:
                by_rider_id[(day_iso, site, r_id)] = raw_price
            if r_name:
                identity = ('card', card) if card else (('id', r_id) if r_id else None)
                by_name.add((day_iso, site, r_name), raw_price, identity=identity)

    daily_index = {
        'by_idcard': by_idcard,
        'by_rider_id': by_rider_id,
        'by_name': by_name,
        'site_by_date_core': site_by_date_core,
    } if has_daily else None
    return header, rows_by_city, all_rows, positive_cards, daily_index


def _match_daily_missing_price_days(
    active_days: set[date],
    team_name: str,
    rider_id: str,
    rider_name: str,
    card: str,
    daily_index: dict | None,
    positive_cards: set[str],
    keyword_map: dict,
) -> list[date]:
    """按兼职核算逻辑逐日校验单价（身份证 → 骑手ID → 唯一姓名，支持站点核心名与关键字回退），返回无单价日期列表。"""
    if daily_index is None:
        if card and card in positive_cards:
            return []
        return sorted(active_days)

    from price_matching import resolve_price_station

    site = _clean_site(team_name)
    norm_name = _norm_name(rider_name)
    by_idcard = daily_index['by_idcard']
    by_rider_id = daily_index['by_rider_id']
    by_name = daily_index['by_name']
    site_by_date_core = daily_index['site_by_date_core']

    missing: list[date] = []
    for day in sorted(active_days):
        day_iso = day.isoformat()
        alt_site = resolve_price_station(day_iso, site, site_by_date_core, keyword_map)
        candidates = [site] if alt_site == site else [site, alt_site]
        matched = False
        for cand_site in candidates:
            if card and (day_iso, cand_site, card) in by_idcard:
                matched = True
                break
            if rider_id and (day_iso, cand_site, rider_id) in by_rider_id:
                matched = True
                break
            if norm_name and by_name.get((day_iso, cand_site, norm_name)) is not None:
                matched = True
                break
        if not matched:
            missing.append(day)
    return missing


def _write_cell(ws, r: int, c: int, val, fmt, date_fmt, pct_fmt=None):
    if val is None or val == '':
        ws.write_blank(r, c, None, fmt)
    elif isinstance(val, (datetime, date)):
        dt_val = val if isinstance(val, datetime) else datetime.combine(val, dtime.min)
        ws.write_datetime(r, c, dt_val, date_fmt)
    elif isinstance(val, bool):
        ws.write_string(r, c, '是' if val else '否', fmt)
    elif isinstance(val, (int, float)):
        ws.write_number(r, c, val, pct_fmt if pct_fmt is not None else fmt)
    else:
        ws.write_string(r, c, str(val), fmt)


def _write_sub_sheet(wb, ws, header: tuple[str, ...], rows: list[tuple], header_fmt, data_fmt, date_fmt):
    ws.freeze_panes(1, 0)
    widths = [max(10, min(32, len(str(h)) * 2 + 4)) for h in header]
    for c, title in enumerate(header):
        ws.write_string(0, c, str(title), header_fmt)
    for r_idx, row in enumerate(rows, 1):
        for c_idx in range(len(header)):
            val = row[c_idx] if c_idx < len(row) else None
            _write_cell(ws, r_idx, c_idx, val, data_fmt, date_fmt)
            if val is not None and r_idx <= 50:
                w = min(38, len(str(val)) + 4)
                if w > widths[c_idx]:
                    widths[c_idx] = w
    for c_idx, width in enumerate(widths):
        ws.set_column(c_idx, c_idx, width)


def _write_main_sheet(wb, ws, main_rows: list[list], month: str):
    mon = int(month[5:7])
    month_label = f'{mon}月'
    headers = (
        '城市', '团队名称', '骑手ID', '骑手姓名', '骑手身份证',
        '骑手类型', '在职状态', '招聘来源', '是否寒暑假工', '兼职无单价报备骑手',
        '发薪工具是否绑定', f'{month_label}活跃天', f'{month_label}完单量',
        f'{month_label}最后出勤日', '是否异常骑手', '异常原因',
        '入职日期',
    )

    # 复刻风神主表表头风格（followup_workbook.HEADER_STYLES）
    title_fmt = wb.add_format({
        'font_name': '微软雅黑', 'font_size': 18, 'bold': True,
        'font_color': '#FFFFFF', 'bg_color': '#00B0F0',
        'align': 'center', 'valign': 'vcenter', 'border': 1,
    })
    group_fmt = wb.add_format({
        'font_name': '微软雅黑', 'font_size': 10, 'bold': False,
        'font_color': '#000000', 'bg_color': '#FBE5D6',
        'align': 'center', 'valign': 'vcenter', 'border': 1,
    })
    head_fmt = wb.add_format({
        'font_name': '微软雅黑', 'font_size': 10, 'bold': False,
        'font_color': '#000000', 'bg_color': '#FBE5D6',
        'align': 'center', 'valign': 'vcenter', 'text_wrap': True, 'border': 1,
    })
    join_head_fmt = wb.add_format({
        'font_name': '微软雅黑', 'font_size': 10, 'bold': True,
        'font_color': '#FF0000', 'bg_color': '#FFFF00',
        'align': 'center', 'valign': 'vcenter', 'border': 1,
    })
    blank_hdr_fmt = wb.add_format({
        'font_name': '微软雅黑', 'font_size': 10,
        'align': 'center', 'valign': 'vcenter', 'border': 1,
    })
    data_fmt = wb.add_format({
        'font_name': '微软雅黑', 'font_size': 10,
        'align': 'center', 'valign': 'vcenter', 'border': 1,
    })
    date_fmt = wb.add_format({
        'font_name': '微软雅黑', 'font_size': 10,
        'align': 'center', 'valign': 'vcenter', 'border': 1,
        'num_format': 'yyyy-mm-dd',
    })
    warn_fmt = wb.add_format({
        'font_name': '微软雅黑', 'font_size': 10, 'bold': True,
        'align': 'center', 'valign': 'vcenter', 'border': 1,
        'font_color': '#C00000', 'bg_color': '#FCE4D6',
    })

    ws.freeze_panes(3, 0)
    ws.set_row(0, 28)
    ws.set_row(1, 22)
    ws.set_row(2, 30)
    ws.merge_range(0, 0, 0, len(headers) - 1, f'“小象超市”{month_label}异常骑手跟进表', title_fmt)
    for start_c, end_c, label in MAIN_GROUPS:
        ws.merge_range(1, start_c, 1, end_c, label, group_fmt)
    ws.write_blank(1, len(headers) - 1, None, blank_hdr_fmt)
    for c_idx, title in enumerate(headers):
        ws.write_string(2, c_idx, title, join_head_fmt if c_idx == len(headers) - 1 else head_fmt)

    widths = [
        6.5, 26, 10.5, 9.5, 20.5, 11.5, 12, 11.5, 11.5, 11.5,
        11, 9, 9.5, 12.5, 9.5, 24, 12.5,
    ]
    for r_offset, row in enumerate(main_rows):
        r_idx = r_offset + 3
        is_abn = row[14] == '是'
        for c_idx in range(len(headers)):
            val = row[c_idx]
            fmt = warn_fmt if (c_idx == 14 and is_abn) else data_fmt
            _write_cell(ws, r_idx, c_idx, val, fmt, date_fmt)
            if c_idx == 15 and val:
                widths[c_idx] = max(widths[c_idx], min(44, len(str(val)) * 2 + 2))
    for c_idx, w in enumerate(widths):
        ws.set_column(c_idx, c_idx, w)


def _write_analysis_sheet(wb, ws, main_rows: list[list], month: str, summary: bool):
    """复刻风神两行四色表头与布局：
    - summary=False（单城市）：站点明细（拼音升序）+ 天蓝「合计」行；
    - summary=True（多城市汇总）：城市汇总块（拼音升序）+ 天蓝「汇总」行 + 全部站点明细块。
    """
    year, mon = int(month[:4]), int(month[5:7])
    month_label = f'{mon}月'
    month_start = date(year, mon, 1)

    hdr_fmts = {}
    for (first_c, last_c), color in _ANALYSIS_HEADER_FILLS:
        fmt = wb.add_format({
            'font_name': '微软雅黑', 'font_size': 10, 'bold': True,
            'align': 'center', 'valign': 'vcenter', 'text_wrap': True,
            'bg_color': color, 'border': 1,
        })
        for col in range(first_c, last_c + 1):
            hdr_fmts[col] = fmt
    data_fmt = wb.add_format({
        'font_name': '微软雅黑', 'font_size': 10,
        'align': 'center', 'valign': 'vcenter', 'border': 1,
    })
    pct_fmt = wb.add_format({
        'font_name': '微软雅黑', 'font_size': 10,
        'align': 'center', 'valign': 'vcenter', 'border': 1,
        'num_format': '0.00%',
    })
    total_fmt = wb.add_format({
        'font_name': '微软雅黑', 'font_size': 10, 'bold': True,
        'align': 'center', 'valign': 'vcenter',
        'bg_color': _ANALYSIS_TOTAL_FILL, 'border': 1,
    })
    total_pct_fmt = wb.add_format({
        'font_name': '微软雅黑', 'font_size': 10, 'bold': True,
        'align': 'center', 'valign': 'vcenter',
        'bg_color': _ANALYSIS_TOTAL_FILL, 'border': 1, 'num_format': '0.00%',
    })

    def _agg(items: list[list]):
        running = len(items)
        parttime = sum(1 for r in items if str(r[5] or '').strip() == PARTTIME)
        fulltime = sum(1 for r in items if str(r[5] or '').strip() == '全职')
        unjoined = sum(1 for r in items if str(r[6] or '').strip() == ARCHIVE_UNJOINED)
        pt_ratio = (parttime / running) if running else None
        abnormal = sum(1 for r in items if r[14] == '是')
        bad_status = sum(1 for r in items if str(r[6] or '').strip() in ABNORMAL_STATUSES)
        absentee = sum(1 for r in items if '连续未出勤' in str(r[15] or ''))
        no_price = sum(1 for r in items if r[9] == '是')
        unbound_baize = sum(1 for r in items if r[10] == '否')
        first_run = 0
        for r in items:
            jd = _detail_day(r[16])
            if jd is not None and jd >= month_start:
                first_run += 1
        return [
            running, parttime, fulltime, unjoined, pt_ratio,
            abnormal, bad_status, absentee, no_price, unbound_baize, first_run,
        ]

    by_city: dict[str, list[list]] = defaultdict(list)
    by_station: dict[tuple[str, str], list[list]] = defaultdict(list)
    for row in main_rows:
        by_city[row[0]].append(row)
        by_station[(row[0], row[1])].append(row)

    city_keys = sorted(by_city.keys(), key=_zh_sort_key)
    station_keys = sorted(by_station.keys(), key=lambda k: (_zh_sort_key(k[0]), _zh_sort_key(k[1])))

    ws.freeze_panes(2, 0)
    ws.set_row(0, 22)
    ws.set_row(1, 34)
    ws.merge_range(0, 0, 1, 0, '城市', hdr_fmts[0])
    ws.merge_range(0, 1, 1, 1, '站点', hdr_fmts[1])
    ws.merge_range(0, 2, 0, 6, f'{month_label}跑单骑手类型', hdr_fmts[2])
    ws.merge_range(0, 7, 0, 9, '异常骑手', hdr_fmts[7])
    ws.merge_range(0, 10, 1, 10, '兼职无单价\n报备骑手', hdr_fmts[10])
    ws.merge_range(0, 11, 1, 11, '发薪工具未绑\n骑手数量', hdr_fmts[11])
    ws.merge_range(0, 12, 1, 12, f'{month_label}首跑\n(含兼职转全职)', hdr_fmts[12])
    for offset, text in enumerate(_ANALYSIS_SUB_HEADERS):
        col = 2 + offset
        ws.write_string(1, col, text, hdr_fmts[col])

    def _write_metrics_row(r_idx: int, col0: str, col1: str, counts: list, *, is_total: bool = False):
        cell_fmt = total_fmt if is_total else data_fmt
        ratio_fmt = total_pct_fmt if is_total else pct_fmt
        if col0:
            ws.write_string(r_idx, 0, col0, cell_fmt)
        else:
            ws.write_blank(r_idx, 0, None, cell_fmt)
        if col1:
            ws.write_string(r_idx, 1, col1, cell_fmt)
        else:
            ws.write_blank(r_idx, 1, None, cell_fmt)
        for offset, val in enumerate(counts):
            c_idx = 2 + offset
            if val is None:
                ws.write_blank(r_idx, c_idx, None, cell_fmt)
            elif c_idx == 6:
                ws.write_number(r_idx, c_idx, val, ratio_fmt)
            else:
                ws.write_number(r_idx, c_idx, val, cell_fmt)

    total_counts = _agg(main_rows)
    row_idx = 2
    if summary:
        for city_name in city_keys:
            _write_metrics_row(row_idx, city_name, '/', _agg(by_city[city_name]))
            row_idx += 1
        _write_metrics_row(row_idx, '汇总', '', total_counts, is_total=True)
        row_idx += 1
        for city_name, team_name in station_keys:
            _write_metrics_row(row_idx, city_name, team_name, _agg(by_station[(city_name, team_name)]))
            row_idx += 1
    else:
        for city_name, team_name in station_keys:
            _write_metrics_row(row_idx, city_name, team_name, _agg(by_station[(city_name, team_name)]))
            row_idx += 1
        _write_metrics_row(row_idx, '', '合计', total_counts, is_total=True)
        row_idx += 1

    last_row = row_idx - 1
    if last_row >= 2:
        ws.conditional_format(2, 6, last_row, 6, {
            'type': 'data_bar',
            'bar_color': '#FF7C80',
            'min_type': 'num', 'min_value': 0,
            'max_type': 'num', 'max_value': 1,
        })

    widths = [6.5, 26.0, 9.5, 9.5, 9.5, 11.5, 9.5, 10.0, 10.0, 11.0, 12.5, 13.5, 14.5]
    for c_idx, w in enumerate(widths):
        ws.set_column(c_idx, c_idx, w)
    return (len(city_keys) + len(station_keys)) if summary else len(station_keys)


def _write_workbook(
    target: Path,
    month: str,
    main_rows: list[list],
    summary: bool,
    sub_sheets: list[tuple[str, tuple[str, ...], list[tuple]]],
):
    mon = int(month[5:7])
    month_label = f'{mon}月'
    tmp_target = target.with_name(f'.{target.stem}.tmp.xlsx')
    wb = xlsxwriter.Workbook(str(tmp_target), {'strings_to_formulas': False, 'strings_to_urls': False})
    closed = False
    try:
        sub_head_fmt = wb.add_format({
            'font_name': '微软雅黑', 'font_size': 10, 'bold': True,
            'align': 'center', 'valign': 'vcenter',
            'bg_color': '#FBE5D6', 'border': 1,
        })
        sub_data_fmt = wb.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter',
        })
        sub_date_fmt = wb.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter',
            'num_format': 'yyyy-mm-dd',
        })

        ws_analysis = wb.add_worksheet('分析表')
        ws_main = wb.add_worksheet(f'{month_label}小象异常骑手跟进表')
        _write_analysis_sheet(wb, ws_analysis, main_rows, month, summary=summary)
        _write_main_sheet(wb, ws_main, main_rows, month)

        for title, header, rows in sub_sheets:
            ws = wb.add_worksheet(f'{month_label}{title}')
            _write_sub_sheet(wb, ws, header, rows, sub_head_fmt, sub_data_fmt, sub_date_fmt)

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


def generate_xiaoxiang_abnormal_followup(
    sources: dict[str, Path],
    month: str,
    output_dir: Path,
    *,
    selected_cities: list[str] | None = None,
    log=None,
    cancelled=None,
    stamp=None,
) -> list[dict]:
    """Generate per-city + multi-city summary workbooks for Xiaoxiang abnormal follow-up.

    sources keys:
      rider_archive, rider_daily, lcmdr_part_price, lcmdr_archive, baize_employees
    """
    progress = log or (lambda *_args, **_kwargs: None)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    with stage('xiaoxiang_read_sources'):
        _checkpoint(cancelled)
        daily_hdr, daily_rows, daily_buckets, latest_day, _site_id_by_name = _read_rider_daily(
            Path(sources['rider_daily']), cancelled)
        _checkpoint(cancelled)
        xx_arch_hdr, xx_arch_rows, xx_arch_by_rider = _read_xiaoxiang_archive(
            Path(sources['rider_archive']), cancelled)
        _checkpoint(cancelled)
        baize_hdr, baize_rows, signed_cards = _read_baize_employees(
            Path(sources['baize_employees']), cancelled)
        _checkpoint(cancelled)
        (
            lc_arch_hdr, lc_arch_by_city, lc_arch_all, lc_arch_lookup,
            lc_site_city, lc_card_by_rider_id, lc_cards_by_site_name, lc_sites_by_core,
        ) = _read_lanorange_archive(Path(sources['lcmdr_archive']), cancelled)
        _checkpoint(cancelled)
        lc_price_hdr, lc_price_by_city, lc_price_all, positive_price_cards, lc_price_daily_index = _read_lanorange_price(
            Path(sources['lcmdr_part_price']), cancelled)
        try:
            from fengshen_processor import XIAOXIANG_STATION_KEYWORD_MAP as _xx_station_kw_map
        except Exception:
            _xx_station_kw_map = {}

    def resolve_city(t_key: str, team_name: str, card: str) -> str:
        c = lc_site_city.get(t_key)
        if c:
            return c
        c = _city_from_station_name(team_name)
        if c:
            return c
        if card and card in lc_arch_lookup and lc_arch_lookup[card][5]:
            return lc_arch_lookup[card][5]
        return UNASSIGNED_CITY

    all_main_rows: list[list] = []
    main_by_city: dict[str, list[list]] = defaultdict(list)
    dropped_zero = 0

    for (t_key, rider), rec in sorted(daily_buckets.items(), key=lambda item: (item[1]['team'], item[0][1])):
        orders_cnt = rec['orders']
        if not orders_cnt or orders_cnt <= 0:
            dropped_zero += 1
            continue
        if isinstance(orders_cnt, float) and orders_cnt.is_integer():
            orders_cnt = int(orders_cnt)

        xx_info = xx_arch_by_rider.get(rider) or {}
        rider_name = rec['name'] or xx_info.get('name', '')
        team_name = rec['team']
        # 身份证号三级匹配：1) 灯塔小象骑手档案 → 2) 新蓝橙骑手档案(骑手ID) → 3) 新蓝橙骑手档案(站点+姓名唯一，支持蓝橙单价同款关键字/核心名兼容) → 空
        card = xx_info.get('card', '')
        if not card:
            card = lc_card_by_rider_id.get(rider, '')
        if not card and rider_name:
            from rider_identity import resolve_lanorange_site_name_card
            card = resolve_lanorange_site_name_card(
                team_name,
                rider_name,
                lc_cards_by_site_name,
                sites_by_core=lc_sites_by_core,
                keyword_map=_xx_station_kw_map,
            )
        city = resolve_city(t_key, team_name, card)

        lc_vals = lc_arch_lookup.get(card) if card else None
        if lc_vals is None:
            r_type = r_status = r_source = r_vac = join_val = ARCHIVE_UNJOINED
        else:
            r_type, r_status, r_source, r_vac, raw_join, _ = lc_vals
            j_day = _detail_day(raw_join)
            join_val = datetime.combine(j_day, dtime.min) if j_day is not None else (raw_join or '')

        missing_price_days: list[date] = []
        if str(r_type or '').strip() == PARTTIME:
            missing_price_days = _match_daily_missing_price_days(
                rec['days'], team_name, rider, rider_name, card,
                lc_price_daily_index, positive_price_cards, _xx_station_kw_map,
            )
            price_flag = '是' if missing_price_days else '否'
        else:
            price_flag = '否'

        baize_bound = '是' if (card and card in signed_cards) else '否'
        active_days = len(rec['days'])
        last_d = rec['last']
        last_val = datetime.combine(last_d, dtime.min) if last_d is not None else None

        reasons = []
        st_text = str(r_status or '').strip()
        if st_text in ABNORMAL_STATUSES:
            if st_text == ARCHIVE_UNJOINED:
                reasons.append('新蓝橙未入职（缺身份证号）' if not card else '新蓝橙未入职（档案未匹配）')
            elif st_text == '离职':
                reasons.append('已离职仍在跑单')
            elif st_text == '预离职':
                reasons.append('预离职仍在跑单')
            else:
                reasons.append(f'在职状态异常（{st_text}）')
        if last_d is not None and latest_day is not None:
            gap_days = (latest_day - last_d).days
            if gap_days >= ABSENTEE_DAYS:
                reasons.append(f'连续未出勤{gap_days}天（末次{last_d.strftime("%m-%d")}）')
        if baize_bound == '否':
            reasons.append('商翼未签约（缺身份证号）' if not card else '商翼未签约')
        is_abn = '是' if reasons else '否'

        remark_parts = list(reasons)
        if missing_price_days:
            remark_parts.append(f'{_format_dates_streak(missing_price_days)}无单价')

        row = [
            city, team_name, _numeric_rider_id(rider), rider_name, card or None,
            r_type, r_status, r_source, r_vac, price_flag,
            baize_bound, active_days, orders_cnt, last_val, is_abn, '；'.join(remark_parts),
            join_val,
        ]
        all_main_rows.append(row)
        main_by_city[city].append(row)

    progress(
        f'[小象异常跟进] 有效跑单骑手 {len(all_main_rows)} 行（已剔除完单量为 0 骑手 {dropped_zero} 行），'
        f'覆盖 {len(main_by_city)} 个城市'
    )

    # Index raw sub-sheet rows by city for fast per-city filtering
    def _group_rows_by_city(rows: list[tuple], site_col: int | None, city_col: int | None = None):
        grouped: dict[str, list[tuple]] = defaultdict(list)
        for r in rows:
            c = _norm_city(r[city_col]) if (city_col is not None and city_col < len(r)) else ''
            if not c and site_col is not None and site_col < len(r):
                s = str(r[site_col] or '').strip()
                c = resolve_city(_team_key(s), s, '') if s else ''
            grouped[c or UNASSIGNED_CITY].append(r)
        return grouped

    xx_arch_by_city = _group_rows_by_city(xx_arch_rows, _col_index(xx_arch_hdr, '所属站点', '站点名称'))
    daily_by_city = _group_rows_by_city(daily_rows, _col_index(daily_hdr, '配送站点name', '站点名称'))
    baize_id_col = _col_index(baize_hdr, '身份证号', '身份证')

    year, mon = int(month[:4]), int(month[5:7])
    period_start = f'{month}-01'
    period_end = f'{month}-{monthrange(year, mon)[1]:02d}'

    chosen_cities = {
        _norm_city(c) for c in (selected_cities or [])
        if str(c or '').strip() and str(c or '').strip() not in ('全部城市', '全量')
    }
    if chosen_cities:
        sorted_cities = [c for c in sorted(main_by_city.keys()) if c in chosen_cities]
        all_main_rows = [r for r in all_main_rows if r[0] in chosen_cities]
        if not sorted_cities:
            raise BillCollectionError(
                '所选城市（' + '、'.join(sorted(chosen_cities)) + '）在当前周期内无有效跑单骑手数据'
            )
    else:
        sorted_cities = sorted(main_by_city.keys())

    with stage('xiaoxiang_write_workbooks'):
        write_jobs = []
        for city in sorted_cities:
            _checkpoint(cancelled)
            c_rows = main_by_city[city]
            c_cards = {_id_card_key(r[4]) for r in c_rows if r[4]}
            c_baize = (
                [r for r in baize_rows if baize_id_col is not None and baize_id_col < len(r) and _id_card_key(r[baize_id_col]) in c_cards]
                if c_cards else []
            )
            target = output_dir / archive_filename(
                city, 'xiaoxiang_abnormal_followup', period_start, period_end,
                suffix='.xlsx', stamp=stamp,
            )
            write_jobs.append((
                city, target, None, c_rows, False,
                [
                    ('小象骑手档案', xx_arch_hdr, xx_arch_by_city.get(city, [])),
                    ('日维度骑手分析', daily_hdr, daily_by_city.get(city, [])),
                    ('商翼绑定情况', baize_hdr, c_baize),
                    ('新蓝橙兼职价格档案', lc_price_hdr, lc_price_by_city.get(city, [])),
                    ('新蓝橙骑手档案', lc_arch_hdr, lc_arch_by_city.get(city, [])),
                ],
            ))

        if len(sorted_cities) > 1 or not sorted_cities:
            _checkpoint(cancelled)
            if chosen_cities:
                sum_xx_arch = [r for c in sorted_cities for r in xx_arch_by_city.get(c, [])]
                sum_daily = [r for c in sorted_cities for r in daily_by_city.get(c, [])]
                sum_cards = {_id_card_key(r[4]) for r in all_main_rows if r[4]}
                sum_baize = (
                    [r for r in baize_rows if baize_id_col is not None and baize_id_col < len(r) and _id_card_key(r[baize_id_col]) in sum_cards]
                    if sum_cards else []
                )
                sum_lc_price = [r for c in sorted_cities for r in lc_price_by_city.get(c, [])]
                sum_lc_arch = [r for c in sorted_cities for r in lc_arch_by_city.get(c, [])]
            else:
                sum_xx_arch, sum_daily = xx_arch_rows, daily_rows
                sum_baize, sum_lc_price, sum_lc_arch = baize_rows, lc_price_all, lc_arch_all
            summary_target = output_dir / archive_filename(
                '多城市汇总', 'xiaoxiang_abnormal_followup', period_start, period_end,
                suffix='.xlsx', stamp=stamp,
            )
            write_jobs.append((
                '多城市汇总', summary_target, 'summary', all_main_rows, True,
                [
                    ('小象骑手档案', xx_arch_hdr, sum_xx_arch),
                    ('日维度骑手分析', daily_hdr, sum_daily),
                    ('商翼绑定情况', baize_hdr, sum_baize),
                    ('新蓝橙兼职价格档案', lc_price_hdr, sum_lc_price),
                    ('新蓝橙骑手档案', lc_arch_hdr, sum_lc_arch),
                ],
            ))

        def _run_write(job):
            city_label, target_path, role, rows_data, is_summary, sub_sheets = job
            _checkpoint(cancelled)
            _write_workbook(target_path, month, rows_data, summary=is_summary, sub_sheets=sub_sheets)
            progress(f'[小象异常跟进] {city_label} · {month} 已生成：{len(rows_data)} 名骑手 → {target_path.name}')
            return {'city': city_label, 'path': target_path, 'artifact_role': role}

        if len(write_jobs) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(write_jobs))) as pool:
                outputs = list(pool.map(_run_write, write_jobs))
        else:
            outputs = [_run_write(job) for job in write_jobs]

    return outputs
