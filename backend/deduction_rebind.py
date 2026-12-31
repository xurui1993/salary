"""风神账单扣款方案换绑情况：按骑手数据明细（有效完成单 > 0）左关联风神月度 UB 账单，
判定扣款方案是否已换绑至 202612 及以后版本，输出单城工作簿与多城市汇总工作簿。
"""
import csv
import hashlib
import json
import os
import re
import uuid
from pathlib import Path

import pandas as pd
import xlsxwriter
from openpyxl import load_workbook

from download_archive import archive_filename
from fengshen_bill import BillCollectionError, atomic_json, column_width, display_width
from order_dates import natural_dates
from parttime_source import _locate_ub_sheet

REBIND_THRESHOLD_YM = 202612
SUMMARY_CITY = '多城市汇总'
SUMMARY_SHEET_TITLE = '城市汇总分析'
DETAIL_SHEET_TITLE = '扣款方案换绑明细'
RAW_UB_SHEET_TITLE = '风神UB账单'
RAW_DETAIL_SHEET_TITLE = '骑手数据明细'
STATS_FILENAME = 'rebind_stats.json'

STATUS_REBOUND = '已换绑'
STATUS_UNREBOUND = '未换绑'

CITY_SUMMARY_HEADERS = [
    '城市', '总人数', '总单量',
    '已换绑人数', '已换绑占比', '已换绑单量',
    '未换绑人数', '未换绑占比', '未换绑单量',
]
STATION_SUMMARY_HEADERS = [
    '城市', '团队/站点名称', '总人数', '总单量',
    '已换绑人数', '已换绑占比', '已换绑单量',
    '未换绑人数', '未换绑占比', '未换绑单量',
]
DETAIL_HEADERS = [
    '城市', '团队/站点名称', '骑手ID', '骑手姓名', '总单量',
    '账单周期', '扣款方案名称ID', '方案年月', '换绑状态', '账单状态',
]

# 沿用项目统一报表版式（微软雅黑 10 号、淡橙表头、居中）
HEADER_FORMAT = {
    'bg_color': '#F8CBAD', 'font_name': '微软雅黑', 'font_size': 10,
    'bold': True, 'align': 'center', 'valign': 'vcenter', 'border': 1,
}
SUBTITLE_FORMAT = {
    'bg_color': '#D9E1F2', 'font_name': '微软雅黑', 'font_size': 10,
    'bold': True, 'align': 'left', 'valign': 'vcenter', 'border': 1,
}
DATA_FORMAT = {
    'font_name': '微软雅黑', 'font_size': 10,
    'align': 'center', 'valign': 'vcenter', 'border': 1,
}
DATA_LEFT_FORMAT = {
    'font_name': '微软雅黑', 'font_size': 10,
    'align': 'left', 'valign': 'vcenter', 'border': 1,
}
INT_FORMAT = {
    'font_name': '微软雅黑', 'font_size': 10,
    'align': 'center', 'valign': 'vcenter', 'border': 1, 'num_format': '#,##0',
}
ID_FORMAT = {
    'font_name': '微软雅黑', 'font_size': 10,
    'align': 'center', 'valign': 'vcenter', 'border': 1, 'num_format': '@',
}
PCT_FORMAT = {
    'font_name': '微软雅黑', 'font_size': 10,
    'align': 'center', 'valign': 'vcenter', 'border': 1, 'num_format': '0.00%',
}
TOTAL_FORMAT = {
    'bg_color': '#F2F2F2', 'font_name': '微软雅黑', 'font_size': 10,
    'bold': True, 'align': 'center', 'valign': 'vcenter', 'border': 1,
}
TOTAL_INT_FORMAT = {
    'bg_color': '#F2F2F2', 'font_name': '微软雅黑', 'font_size': 10,
    'bold': True, 'align': 'center', 'valign': 'vcenter', 'border': 1, 'num_format': '#,##0',
}
TOTAL_PCT_FORMAT = {
    'bg_color': '#F2F2F2', 'font_name': '微软雅黑', 'font_size': 10,
    'bold': True, 'align': 'center', 'valign': 'vcenter', 'border': 1, 'num_format': '0.00%',
}
REBOUND_FORMAT = {
    'bg_color': '#E2EFDA', 'font_color': '#375623', 'font_name': '微软雅黑', 'font_size': 10,
    'align': 'center', 'valign': 'vcenter', 'border': 1,
}
UNREBOUND_FORMAT = {
    'bg_color': '#FCE4D6', 'font_color': '#C00000', 'font_name': '微软雅黑', 'font_size': 10,
    'align': 'center', 'valign': 'vcenter', 'border': 1,
}
RAW_HEADER_FORMAT = {
    'bg_color': '#F8CBAD', 'font_name': '微软雅黑', 'font_size': 10,
    'align': 'center', 'valign': 'vcenter', 'border': 1,
}
RAW_DATA_FORMAT = {
    'font_name': '微软雅黑', 'font_size': 10,
    'align': 'center', 'valign': 'vcenter',
}

_TRAILING_PLAN_ID_RE = re.compile(r'[（(]\s*\d+\s*[）)]\s*$')
_PLAN_YM_RE = re.compile(r'(?<!\d)(20\d{2}(?:0[1-9]|1[0-2]))(?!\d)')
_SPACE_RE = re.compile(r'[\s\u200b\u200c\u200d\u2060\ufeff]+')


def _normalize_rider_id(value):
    if value is None:
        return ''
    text = str(value).strip()
    if not text or text.lower() in ('nan', 'none'):
        return ''
    if text.endswith('.0') and text[:-2].isdigit():
        return text[:-2]
    return text


def _normalize_team_key(value):
    if value is None:
        return ''
    text = _SPACE_RE.sub('', str(value).strip())
    return text.replace('（', '(').replace('）', ')')


def _clean_text(value):
    if value is None:
        return ''
    text = str(value).strip()
    return '' if text.lower() in ('nan', 'none') else text


def extract_plan_year_month(raw_value):
    """从「扣款方案名称ID」中提取合法 6 位年月 YYYYMM（排除末尾括号内的方案 ID）。

    存在多个 6 位年月时取最大值；不含合法 6 位年月或为空时返回空字符串。
    """
    text = _clean_text(raw_value)
    if not text:
        return ''
    name_part = _TRAILING_PLAN_ID_RE.sub('', text).strip()
    matches = _PLAN_YM_RE.findall(name_part)
    if not matches:
        return ''
    return max(matches)


def classify_rebind_status(raw_value, threshold_ym=REBIND_THRESHOLD_YM):
    """返回 (方案年月, 换绑状态)。固定口径：YYYYMM >= 202612 为「已换绑」，其余一律「未换绑」。"""
    plan_ym = extract_plan_year_month(raw_value)
    if plan_ym and int(plan_ym) >= threshold_ym:
        return plan_ym, STATUS_REBOUND
    return plan_ym, STATUS_UNREBOUND


def _checkpoint(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise BillCollectionError('扣款方案换绑情况生成已取消')


def _read_detail_frame(detail_path):
    path = Path(detail_path)
    if not path.is_file():
        raise BillCollectionError(f'缺少骑手数据明细文件：{path.name}')
    suffix = path.suffix.lower()
    if suffix == '.csv':
        for encoding in ('utf-8-sig', 'utf-8', 'gb18030'):
            try:
                return pd.read_csv(path, dtype=str, encoding=encoding)
            except UnicodeDecodeError:
                continue
        raise BillCollectionError(f'无法解码骑手数据明细文件：{path.name}')
    return pd.read_excel(path, dtype=str)


def _prepare_rider_station_orders(detail_frame, start, end):
    """按骑手支付绑定口径筛选周期内有效完成单 > 0 的骑手，按 (骑手ID, 团队名称) 汇总总单量。"""
    frame = detail_frame.fillna('').copy()
    frame.columns = [str(col).strip() for col in frame.columns]
    required = {'骑手ID', '日期', '团队名称', '有效完成单'}
    missing = required - set(frame.columns)
    if missing:
        raise BillCollectionError('骑手数据明细缺少必要列：' + '、'.join(sorted(missing)))

    dates = natural_dates(frame['日期'])
    frame['日期'] = dates
    frame = frame.loc[frame['日期'].between(start, end)].copy()
    if frame.empty:
        return []

    frame['骑手ID'] = frame['骑手ID'].map(_normalize_rider_id)
    if not frame['骑手ID'].str.fullmatch(r'\d{1,20}').all():
        raise BillCollectionError('骑手数据明细存在缺失或异常骑手ID')
    values = pd.to_numeric(frame['有效完成单'], errors='coerce')
    if values.isna().any() or values.lt(0).any() or values.mod(1).ne(0).any():
        raise BillCollectionError('骑手数据明细中「有效完成单」存在缺失或异常数值')
    frame['有效完成单'] = values.astype('int64')
    frame['团队名称'] = frame['团队名称'].map(_clean_text)
    if '骑手姓名' in frame.columns:
        frame['骑手姓名'] = frame['骑手姓名'].map(_clean_text)
    else:
        frame['骑手姓名'] = ''

    dedup_keys = ['日期', '骑手ID'] + (['团队ID'] if '团队ID' in frame.columns else ['团队名称'])
    frame = frame.drop_duplicates(subset=dedup_keys)

    # 先按骑手总单量过滤 > 0，再按 (骑手ID, 团队名称) 聚合且仅保留有单站点行
    rider_totals = frame.groupby('骑手ID')['有效完成单'].sum()
    positive_riders = rider_totals.loc[rider_totals > 0].index
    frame = frame.loc[frame['骑手ID'].isin(positive_riders)].copy()
    if frame.empty:
        return []
    if frame['团队名称'].eq('').any():
        raise BillCollectionError('有单骑手缺少团队名称，无法按站点关联风神账单')

    frame['_team_key'] = frame['团队名称'].map(_normalize_team_key)
    grouped = []
    for (rider_id, team_key), group in frame.groupby(['骑手ID', '_team_key'], sort=False):
        orders = int(group['有效完成单'].sum())
        if orders <= 0:
            continue
        team_name = next((val for val in group['团队名称'] if val), '')
        rider_name = next((val for val in group['骑手姓名'] if val), '')
        grouped.append({
            'rider_id': rider_id,
            'rider_name': rider_name,
            'team_name': team_name,
            'team_key': team_key,
            'total_orders': orders,
        })
    grouped.sort(key=lambda r: (r['team_name'], r['rider_id']))
    return grouped


def _read_ub_records(ub_path):
    """读取风神骑手月度 UB 账单，返回 (headers, raw_rows, by_rider_station)。"""
    path = Path(ub_path)
    if not path.is_file():
        raise BillCollectionError(f'缺少风神骑手月度UB账单文件：{path.name}')
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet, header_row = _locate_ub_sheet(wb)
        row_iter = sheet.iter_rows(min_row=header_row, values_only=True)
        raw_header = next(row_iter, None)
        if not raw_header:
            raise BillCollectionError('风神骑手月度UB账单表头为空')
        headers = [str(cell).strip() if cell is not None else '' for cell in raw_header]
        while headers and not headers[-1]:
            headers.pop()
        col_count = len(headers)
        header_idx = {}
        for idx, name in enumerate(headers):
            if name and name not in header_idx:
                header_idx[name] = idx

        rider_col = header_idx.get('骑手ID')
        site_col = header_idx.get('骑手所属站点名称')
        plan_col = header_idx.get('扣款方案名称ID')
        if plan_col is None:
            plan_col = next((idx for name, idx in header_idx.items() if name.startswith('扣款方案')), None)
        missing = []
        if rider_col is None:
            missing.append('骑手ID')
        if site_col is None:
            missing.append('骑手所属站点名称')
        if plan_col is None:
            missing.append('扣款方案名称ID')
        if missing:
            raise BillCollectionError('风神骑手月度UB账单缺少必要列：' + '、'.join(missing))

        name_col = header_idx.get('骑手姓名')
        period_col = header_idx.get('账单周期')
        status_col = header_idx.get('账单状态')

        raw_rows = []
        by_key = {}
        for row in row_iter:
            trimmed = list(row[:col_count])
            if not any(cell is not None and str(cell).strip() != '' for cell in trimmed):
                continue
            raw_rows.append(trimmed)
            rider_id = _normalize_rider_id(trimmed[rider_col] if rider_col < len(trimmed) else None)
            if not rider_id:
                continue
            site_name = _clean_text(trimmed[site_col] if site_col < len(trimmed) else None)
            team_key = _normalize_team_key(site_name)
            record = {
                'rider_name': _clean_text(trimmed[name_col] if name_col is not None and name_col < len(trimmed) else None),
                'site_name': site_name,
                'bill_period': _clean_text(trimmed[period_col] if period_col is not None and period_col < len(trimmed) else None),
                'deduction_plan': _clean_text(trimmed[plan_col] if plan_col < len(trimmed) else None),
                'bill_status': _clean_text(trimmed[status_col] if status_col is not None and status_col < len(trimmed) else None),
            }
            by_key.setdefault((rider_id, team_key), []).append(record)
        return headers, raw_rows, by_key
    finally:
        wb.close()


def _build_detail_rows(city, rider_stations, ub_by_key):
    """按 (骑手ID, 团队/站点名称) 左关联 UB 账单，不去重展开明细行。"""
    detail_rows = []
    for item in rider_stations:
        key = (item['rider_id'], item['team_key'])
        matched = ub_by_key.get(key) or []
        if not matched:
            plan_ym, rebind_status = classify_rebind_status('')
            detail_rows.append({
                'city': city,
                'team_name': item['team_name'],
                'rider_id': item['rider_id'],
                'rider_name': item['rider_name'],
                'total_orders': item['total_orders'],
                'bill_period': '',
                'deduction_plan': '',
                'plan_ym': plan_ym,
                'rebind_status': rebind_status,
                'bill_status': '未匹配UB账单',
            })
            continue

        # 同一 (骑手ID, 站点) 若存在完全重复的方案与状态则合并账单周期；不同方案则全部展开
        # 仅首行计入该 (骑手ID, 站点) 的有效完成单，确保明细单量求和严格等于骑手数据明细总单量
        deduped = []
        seen_sig = {}
        for rec in matched:
            sig = (rec['deduction_plan'], rec['bill_status'])
            if sig in seen_sig:
                existing = deduped[seen_sig[sig]]
                if rec['bill_period'] and rec['bill_period'] not in existing['bill_periods']:
                    existing['bill_periods'].append(rec['bill_period'])
            else:
                seen_sig[sig] = len(deduped)
                deduped.append({
                    'rider_name': rec['rider_name'],
                    'deduction_plan': rec['deduction_plan'],
                    'bill_status': rec['bill_status'],
                    'bill_periods': [rec['bill_period']] if rec['bill_period'] else [],
                })

        for idx, rec in enumerate(deduped):
            plan_ym, rebind_status = classify_rebind_status(rec['deduction_plan'])
            detail_rows.append({
                'city': city,
                'team_name': item['team_name'],
                'rider_id': item['rider_id'],
                'rider_name': item['rider_name'] or rec['rider_name'],
                'total_orders': item['total_orders'] if idx == 0 else 0,
                'bill_period': ' / '.join(rec['bill_periods']),
                'deduction_plan': rec['deduction_plan'],
                'plan_ym': plan_ym,
                'rebind_status': rebind_status,
                'bill_status': rec['bill_status'],
            })
    return detail_rows


def _aggregate_stats(detail_rows, city):
    """汇总城市级统计与团队/站点级统计。"""
    def _empty_bucket():
        return {
            'total_riders': 0,
            'total_orders': 0,
            'rebound_riders': 0,
            'rebound_orders': 0,
            'unrebound_riders': 0,
            'unrebound_orders': 0,
        }

    city_bucket = _empty_bucket()
    station_buckets = {}
    for row in detail_rows:
        orders = int(row['total_orders'])
        is_ok = row['rebind_status'] == STATUS_REBOUND
        for bucket in (city_bucket, station_buckets.setdefault(row['team_name'], _empty_bucket())):
            bucket['total_riders'] += 1
            bucket['total_orders'] += orders
            if is_ok:
                bucket['rebound_riders'] += 1
                bucket['rebound_orders'] += orders
            else:
                bucket['unrebound_riders'] += 1
                bucket['unrebound_orders'] += orders

    city_summary = {'city': city, **city_bucket}
    station_rows = [
        {'city': city, 'team_name': team_name, **bucket}
        for team_name, bucket in station_buckets.items()
    ]
    station_rows.sort(key=lambda r: (-r['unrebound_riders'], -r['total_riders'], r['team_name']))
    return city_summary, station_rows


def _ratio(part, total):
    return (part / total) if total > 0 else 0.0


def _write_summary_sheet(book, formats, city_summaries, station_rows):
    ws = book.add_worksheet(SUMMARY_SHEET_TITLE)
    ws.set_default_row(18)

    # 统一按 10 列计算自适应列宽（城市汇总 9 列，站点汇总 10 列）
    col_widths = [max(12.0, column_width(display_width(h))) for h in STATION_SUMMARY_HEADERS]
    for row in city_summaries:
        col_widths[0] = max(col_widths[0], column_width(display_width(row['city'])))
    for row in station_rows:
        col_widths[0] = max(col_widths[0], column_width(display_width(row['city'])))
        col_widths[1] = max(col_widths[1], column_width(display_width(row['team_name'])))
    for idx, width in enumerate(col_widths):
        ws.set_column(idx, idx, min(width, 46.0))

    cur_row = 0
    # 上半部分：城市级汇总分析
    ws.merge_range(cur_row, 0, cur_row, len(CITY_SUMMARY_HEADERS) - 1,
                   '一、城市汇总分析（扣款方案 >= 202612 为已换绑，其余均为未换绑）',
                   formats['subtitle'])
    ws.set_row(cur_row, 22)
    cur_row += 1

    ws.write_row(cur_row, 0, CITY_SUMMARY_HEADERS, formats['header'])
    ws.set_row(cur_row, 22)
    cur_row += 1

    tot_riders = tot_orders = tot_rebound = tot_rebound_orders = tot_unrebound = tot_unrebound_orders = 0
    for row in city_summaries:
        r_total = row['total_riders']
        r_ok = row['rebound_riders']
        r_no = row['unrebound_riders']
        tot_riders += r_total
        tot_orders += row['total_orders']
        tot_rebound += r_ok
        tot_rebound_orders += row['rebound_orders']
        tot_unrebound += r_no
        tot_unrebound_orders += row['unrebound_orders']

        ws.write_string(cur_row, 0, row['city'], formats['data'])
        ws.write_number(cur_row, 1, r_total, formats['int'])
        ws.write_number(cur_row, 2, row['total_orders'], formats['int'])
        ws.write_number(cur_row, 3, r_ok, formats['int'])
        ws.write_number(cur_row, 4, _ratio(r_ok, r_total), formats['pct'])
        ws.write_number(cur_row, 5, row['rebound_orders'], formats['int'])
        ws.write_number(cur_row, 6, r_no, formats['int'])
        ws.write_number(cur_row, 7, _ratio(r_no, r_total), formats['pct'])
        ws.write_number(cur_row, 8, row['unrebound_orders'], formats['int'])
        cur_row += 1

    ws.write_string(cur_row, 0, '合计', formats['total'])
    ws.write_number(cur_row, 1, tot_riders, formats['total_int'])
    ws.write_number(cur_row, 2, tot_orders, formats['total_int'])
    ws.write_number(cur_row, 3, tot_rebound, formats['total_int'])
    ws.write_number(cur_row, 4, _ratio(tot_rebound, tot_riders), formats['total_pct'])
    ws.write_number(cur_row, 5, tot_rebound_orders, formats['total_int'])
    ws.write_number(cur_row, 6, tot_unrebound, formats['total_int'])
    ws.write_number(cur_row, 7, _ratio(tot_unrebound, tot_riders), formats['total_pct'])
    ws.write_number(cur_row, 8, tot_unrebound_orders, formats['total_int'])
    ws.set_row(cur_row, 20)
    cur_row += 3

    # 下半部分：按团队/站点维度汇总
    ws.merge_range(cur_row, 0, cur_row, len(STATION_SUMMARY_HEADERS) - 1,
                   '二、团队/站点维度换绑汇总（按未换绑人数降序）',
                   formats['subtitle'])
    ws.set_row(cur_row, 22)
    cur_row += 1

    ws.write_row(cur_row, 0, STATION_SUMMARY_HEADERS, formats['header'])
    ws.set_row(cur_row, 22)
    cur_row += 1

    st_riders = st_orders = st_rebound = st_rebound_orders = st_unrebound = st_unrebound_orders = 0
    for row in station_rows:
        r_total = row['total_riders']
        r_ok = row['rebound_riders']
        r_no = row['unrebound_riders']
        st_riders += r_total
        st_orders += row['total_orders']
        st_rebound += r_ok
        st_rebound_orders += row['rebound_orders']
        st_unrebound += r_no
        st_unrebound_orders += row['unrebound_orders']

        ws.write_string(cur_row, 0, row['city'], formats['data'])
        ws.write_string(cur_row, 1, row['team_name'], formats['data_left'])
        ws.write_number(cur_row, 2, r_total, formats['int'])
        ws.write_number(cur_row, 3, row['total_orders'], formats['int'])
        ws.write_number(cur_row, 4, r_ok, formats['int'])
        ws.write_number(cur_row, 5, _ratio(r_ok, r_total), formats['pct'])
        ws.write_number(cur_row, 6, row['rebound_orders'], formats['int'])
        ws.write_number(cur_row, 7, r_no, formats['int'])
        ws.write_number(cur_row, 8, _ratio(r_no, r_total), formats['pct'])
        ws.write_number(cur_row, 9, row['unrebound_orders'], formats['int'])
        cur_row += 1

    ws.write_string(cur_row, 0, '合计', formats['total'])
    ws.write_string(cur_row, 1, f'{len(station_rows)} 个站点', formats['total'])
    ws.write_number(cur_row, 2, st_riders, formats['total_int'])
    ws.write_number(cur_row, 3, st_orders, formats['total_int'])
    ws.write_number(cur_row, 4, st_rebound, formats['total_int'])
    ws.write_number(cur_row, 5, _ratio(st_rebound, st_riders), formats['total_pct'])
    ws.write_number(cur_row, 6, st_rebound_orders, formats['total_int'])
    ws.write_number(cur_row, 7, st_unrebound, formats['total_int'])
    ws.write_number(cur_row, 8, _ratio(st_unrebound, st_riders), formats['total_pct'])
    ws.write_number(cur_row, 9, st_unrebound_orders, formats['total_int'])
    ws.set_row(cur_row, 20)


def _write_detail_sheet(book, formats, detail_rows):
    ws = book.add_worksheet(DETAIL_SHEET_TITLE)
    ws.set_default_row(18)
    widths = [max(10.0, column_width(display_width(h))) for h in DETAIL_HEADERS]
    keys = ('city', 'team_name', 'rider_id', 'rider_name', 'total_orders',
            'bill_period', 'deduction_plan', 'plan_ym', 'rebind_status', 'bill_status')
    for row in detail_rows:
        for idx, key in enumerate(keys):
            w = column_width(display_width(row[key]))
            if w > widths[idx]:
                widths[idx] = w
    for idx, width in enumerate(widths):
        ws.set_column(idx, idx, min(width, 48.0))

    ws.freeze_panes(1, 0)
    ws.write_row(0, 0, DETAIL_HEADERS, formats['header'])
    ws.set_row(0, 22)

    for r_idx, row in enumerate(detail_rows, start=1):
        ws.write_string(r_idx, 0, row['city'], formats['data'])
        ws.write_string(r_idx, 1, row['team_name'], formats['data_left'])
        ws.write_string(r_idx, 2, row['rider_id'], formats['id'])
        ws.write_string(r_idx, 3, row['rider_name'], formats['data'])
        ws.write_number(r_idx, 4, int(row['total_orders']), formats['int'])
        ws.write_string(r_idx, 5, row['bill_period'], formats['data'])
        ws.write_string(r_idx, 6, row['deduction_plan'], formats['data_left'])
        ws.write_string(r_idx, 7, row['plan_ym'], formats['data'])
        status_fmt = formats['rebound'] if row['rebind_status'] == STATUS_REBOUND else formats['unrebound']
        ws.write_string(r_idx, 8, row['rebind_status'], status_fmt)
        ws.write_string(r_idx, 9, row['bill_status'], formats['data'])

    if detail_rows:
        ws.autofilter(0, 0, len(detail_rows), len(DETAIL_HEADERS) - 1)


def _write_raw_sheet(book, formats, sheet_title, headers, rows):
    ws = book.add_worksheet(sheet_title)
    ws.set_default_row(17)
    widths = [max(10.0, column_width(display_width(h))) for h in headers]
    for row in rows[:2000]:
        for idx, val in enumerate(row[:len(headers)]):
            w = column_width(display_width(val))
            if w > widths[idx]:
                widths[idx] = w
    for idx, width in enumerate(widths):
        ws.set_column(idx, idx, min(width, 40.0))
    ws.freeze_panes(1, 0)
    ws.write_row(0, 0, headers, formats['raw_header'])
    for r_idx, row in enumerate(rows, start=1):
        for c_idx, val in enumerate(row[:len(headers)]):
            if val is None:
                continue
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                ws.write_number(r_idx, c_idx, val, formats['raw_data'])
            else:
                ws.write_string(r_idx, c_idx, str(val), formats['raw_data'])


def _make_formats(book):
    return {
        'header': book.add_format(HEADER_FORMAT),
        'subtitle': book.add_format(SUBTITLE_FORMAT),
        'data': book.add_format(DATA_FORMAT),
        'data_left': book.add_format(DATA_LEFT_FORMAT),
        'int': book.add_format(INT_FORMAT),
        'id': book.add_format(ID_FORMAT),
        'pct': book.add_format(PCT_FORMAT),
        'total': book.add_format(TOTAL_FORMAT),
        'total_int': book.add_format(TOTAL_INT_FORMAT),
        'total_pct': book.add_format(TOTAL_PCT_FORMAT),
        'rebound': book.add_format(REBOUND_FORMAT),
        'unrebound': book.add_format(UNREBOUND_FORMAT),
        'raw_header': book.add_format(RAW_HEADER_FORMAT),
        'raw_data': book.add_format(RAW_DATA_FORMAT),
    }


def generate_deduction_rebind(detail_file, ub_file, city, month, start, end, output_dir,
                              *, stamp=None, cancelled=None, log=None):
    """生成单城市「扣款方案换绑情况」工作簿及统计 sidecar。"""
    _checkpoint(cancelled)
    report = log or (lambda _msg: None)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    detail_frame = _read_detail_frame(detail_file)
    _checkpoint(cancelled)
    rider_stations = _prepare_rider_station_orders(detail_frame, start, end)
    _checkpoint(cancelled)
    ub_headers, ub_raw_rows, ub_by_key = _read_ub_records(ub_file)
    _checkpoint(cancelled)

    detail_rows = _build_detail_rows(city, rider_stations, ub_by_key)
    city_summary, station_rows = _aggregate_stats(detail_rows, city)

    filename = archive_filename(city, 'deduction_rebind', start, end, suffix='.xlsx', stamp=stamp)
    target = output_dir / filename
    temporary = output_dir / ('.换绑临时_' + uuid.uuid4().hex + '.xlsx')

    book = xlsxwriter.Workbook(str(temporary), {
        'constant_memory': True,
        'strings_to_formulas': False,
        'strings_to_urls': False,
    })
    closed = False
    try:
        formats = _make_formats(book)
        _write_summary_sheet(book, formats, [city_summary], station_rows)
        _checkpoint(cancelled)
        _write_detail_sheet(book, formats, detail_rows)
        _checkpoint(cancelled)
        _write_raw_sheet(book, formats, RAW_UB_SHEET_TITLE, ub_headers, ub_raw_rows)
        _checkpoint(cancelled)
        raw_detail_headers = [str(col).strip() for col in detail_frame.columns]
        filtered_raw_detail = detail_frame.copy()
        filtered_raw_detail.columns = raw_detail_headers
        if '日期' in filtered_raw_detail.columns:
            raw_dates = natural_dates(filtered_raw_detail['日期'])
            filtered_raw_detail = filtered_raw_detail.loc[raw_dates.between(start, end)]
        raw_detail_rows = filtered_raw_detail.fillna('').values.tolist()
        _write_raw_sheet(book, formats, RAW_DETAIL_SHEET_TITLE, raw_detail_headers, raw_detail_rows)
        book.close()
        closed = True
        os.replace(temporary, target)
    finally:
        if not closed:
            try:
                book.close()
            except Exception:
                pass
        if temporary.exists():
            temporary.unlink(missing_ok=True)

    stats = {
        'city': city,
        'month': month,
        'source_range': {'start': start, 'end': end},
        'threshold_ym': REBIND_THRESHOLD_YM,
        'city_summary': city_summary,
        'station_rows': station_rows,
    }
    atomic_json(output_dir / STATS_FILENAME, stats)
    report(
        f"[扣款方案换绑] {city} · {month}：总人数 {city_summary['total_riders']}、"
        f"总单量 {city_summary['total_orders']}、已换绑 {city_summary['rebound_riders']}、"
        f"未换绑 {city_summary['unrebound_riders']}"
    )
    return target, stats


def _verify_source_file(root, info):
    source = (root / info['relative_path']).resolve()
    if not source.is_relative_to(root) or not source.is_file():
        raise BillCollectionError('扣款方案换绑汇总来源文件归属无效')
    if info.get('sha256') is not None:
        with source.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if digest != info['sha256'] or (info.get('bytes') is not None and source.stat().st_size != info['bytes']):
            raise BillCollectionError('扣款方案换绑汇总来源文件完整性校验失败')
    return source


def _read_detail_rows_from_workbook(source_path):
    wb = load_workbook(source_path, read_only=True, data_only=True)
    try:
        if DETAIL_SHEET_TITLE not in wb.sheetnames:
            raise BillCollectionError(f'城市成品缺少子表：{DETAIL_SHEET_TITLE}')
        ws = wb[DETAIL_SHEET_TITLE]
        row_iter = ws.iter_rows(values_only=True)
        header = next(row_iter, None)
        if not header or [str(v).strip() if v is not None else '' for v in header[:len(DETAIL_HEADERS)]] != DETAIL_HEADERS:
            raise BillCollectionError('城市成品明细表表头不一致，未生成汇总')
        rows = []
        for raw in row_iter:
            if not raw or all(v is None or str(v).strip() == '' for v in raw[:len(DETAIL_HEADERS)]):
                continue
            rows.append({
                'city': _clean_text(raw[0]),
                'team_name': _clean_text(raw[1]),
                'rider_id': _normalize_rider_id(raw[2]),
                'rider_name': _clean_text(raw[3]),
                'total_orders': int(raw[4]) if raw[4] is not None and str(raw[4]).strip() != '' else 0,
                'bill_period': _clean_text(raw[5]),
                'deduction_plan': _clean_text(raw[6]),
                'plan_ym': _clean_text(raw[7]),
                'rebind_status': _clean_text(raw[8]),
                'bill_status': _clean_text(raw[9]),
            })
        return rows
    finally:
        wb.close()


def build_deduction_rebind_summaries(root, config, files, items, cancelled, report=None):
    """按月合并多城市「扣款方案换绑情况」成品，生成多城市汇总工作簿。"""
    if ('deduction_rebind' not in config.get('datasets', ())
            or len(config.get('cities', ())) < 2
            or (cancelled is not None and cancelled.is_set())):
        return []
    report = report or (lambda _msg: None)
    root = Path(root).resolve()
    wanted = [item for item in items if item.get('dataset') == 'deduction_rebind']
    city_order = {city: idx for idx, city in enumerate(config['cities'])}
    results = []

    for month in sorted({item['start'][:7] for item in wanted}):
        _checkpoint(cancelled)
        selected = [item for item in wanted if item['start'][:7] == month]
        successful = {item['city'] for item in selected if item.get('status') == 'success'}
        by_city = {}
        for info in files:
            if (info.get('dataset') == 'deduction_rebind'
                    and info.get('artifact_role') != 'summary'
                    and info.get('start', '')[:7] == month
                    and info.get('city') in successful):
                by_city.setdefault(info['city'], info)
        if not by_city:
            continue
        sources = sorted(by_city.values(), key=lambda v: (city_order.get(v['city'], len(city_order)), v['city']))
        first, last = selected[0]['start'], selected[0]['end']
        if any(item['start'] != first or item['end'] != last for item in selected):
            raise BillCollectionError('同月各城市统计周期不一致，未生成扣款方案换绑汇总')

        all_city_summaries = []
        all_station_rows = []
        all_detail_rows = []
        for info in sources:
            _checkpoint(cancelled)
            city = info['city']
            source_path = _verify_source_file(root, info)
            detail_rows = _read_detail_rows_from_workbook(source_path)
            city_summary, station_rows = _aggregate_stats(detail_rows, city)
            all_city_summaries.append(city_summary)
            all_station_rows.extend(station_rows)
            all_detail_rows.extend(detail_rows)

        all_station_rows.sort(key=lambda r: (-r['unrebound_riders'], -r['total_riders'], r['city'], r['team_name']))
        name = archive_filename(SUMMARY_CITY, 'deduction_rebind', first, last,
                                suffix='.xlsx', stamp=config.get('archive_created_at'))
        target = root / name
        if target.exists():
            raise BillCollectionError('多城市扣款方案换绑汇总文件已存在，未覆盖')
        temporary = root / ('.换绑汇总临时_' + uuid.uuid4().hex + '.xlsx')

        book = xlsxwriter.Workbook(str(temporary), {
            'constant_memory': True,
            'strings_to_formulas': False,
            'strings_to_urls': False,
        })
        closed = False
        try:
            formats = _make_formats(book)
            _write_summary_sheet(book, formats, all_city_summaries, all_station_rows)
            _checkpoint(cancelled)
            _write_detail_sheet(book, formats, all_detail_rows)
            book.close()
            closed = True
            os.replace(temporary, target)
        finally:
            if not closed:
                try:
                    book.close()
                except Exception:
                    pass
            if temporary.exists():
                temporary.unlink(missing_ok=True)

        with target.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        results.append({
            'city': SUMMARY_CITY,
            'dataset': 'deduction_rebind',
            'start': first,
            'end': last,
            'name': target.name,
            'relative_path': str(target.relative_to(root)),
            'bytes': target.stat().st_size,
            'sha256': digest,
            'artifact_role': 'summary',
            'included_cities': [info['city'] for info in sources],
        })
        report(f'[汇总] {month} 多城市扣款方案换绑汇总完成（纳入 {len(sources)} 个城市，共 {len(all_detail_rows)} 条明细）')
    return results
