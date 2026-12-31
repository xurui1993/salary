"""风神扣款方案换绑情况（三源对照版）：
以「骑手数据明细（有效完成单 > 0）」为全量骑手名单，精确左关联
「UB 薪资配置台 -> 薪资方案绑定（生效中/待生效/待确认）」与「风神骑手月度 UB 账单」，
以薪资方案绑定「生效中（EFFECTIVE）」且扣款方案含 YYYYMM >= 202612 为换绑成功主口径，
输出对齐异常跟进表排版的「城市汇总分析」、三源对照「扣款方案换绑明细」及全部原始底表。
"""
import datetime as dt
import hashlib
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
RAW_BINDING_SHEET_TITLE = '薪资方案绑定'
RAW_UB_SHEET_TITLE = '风神UB账单'
RAW_DETAIL_SHEET_TITLE = '骑手数据明细'
STATS_FILENAME = 'rebind_stats.json'

STATUS_REBOUND = '已换绑'
STATUS_UNREBOUND = '未换绑'

BIND_EFFECTIVE = '生效中'
BIND_WAIT_EFFECTIVE = '待生效'
BIND_WAIT_CONFIRM = '待确认'
BIND_UNBOUND = '未绑定'

DETAIL_HEADERS = [
    '城市', '团队/站点名称', '骑手ID', '骑手姓名', '总单量',
    '绑定状态', '生效中扣款方案名称ID', '生效时间', '方案年月', '换绑状态',
    '待生效/待确认扣款方案', 'UB账单周期', 'UB账单扣款方案名称ID', 'UB账单状态', '两表扣款方案一致',
]

# 异常跟进表风格：两行分组合并表头（14 列：A-N）
# A1:A2 城市, B1:B2 站点 (黄)
# C1:D1 {M}月基础统计 (绿): 总人数, 总单量
# E1:J1 扣款方案换绑情况 (黄): 已换绑人数, 已换绑占比, 已换绑单量, 未换绑人数, 未换绑占比, 未换绑单量
# K1:N1 绑定状态分布 (橙): 生效中人数, 待生效人数, 待确认人数, 未绑定人数
ANALYSIS_DATA_COLUMNS = 14
ANALYSIS_SUB_HEADERS = (
    '总人数', '总单量',
    '已换绑人数', '已换绑占比', '已换绑单量',
    '未换绑人数', '未换绑占比', '未换绑单量',
    '生效中人数', '待生效人数', '待确认人数', '未绑定人数',
)
ANALYSIS_HEADER_FILLS = (
    ((0, 1), '#FFFF00'),
    ((2, 3), '#92D050'),
    ((4, 9), '#FFFF00'),
    ((10, 13), '#FFC000'),
)
ANALYSIS_TOTAL_FILL = '#00B0F0'
ANALYSIS_REBOUND_RATIO_COL = 5    # F 列（0-indexed）
ANALYSIS_UNREBOUND_RATIO_COL = 8  # I 列（0-indexed，加红色数据条）

_TRAILING_PLAN_ID_RE = re.compile(r'[（(]\s*\d+\s*[）)]\s*$')
_PLAN_YM_RE = re.compile(r'(?<!\d)(20\d{2}(?:0[1-9]|1[0-2]))(?!\d)')
_SPACE_RE = re.compile(r'[\s\u200b\u200c\u200d\u2060\ufeff]+')
_INT_RE = re.compile(r'^-?\d+$')
_FLOAT_RE = re.compile(r'^-?\d+\.\d+$')
_DATE_RE = re.compile(r'^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$')
_DATETIME_RE = re.compile(r'^(\d{4})[-/](\d{1,2})[-/](\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?$')
_COMPACT_DATE_RE = re.compile(r'^(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])$')

# 超过 15 位容易在 Excel 丢精度的长 ID 列名关键字；短于等于 15 位整数 ID 转真实数值配 '0' 格式
_FORCE_TEXT_COLUMNS = frozenset({'绑定ID', '账单ID', '方案年月', '账单周期', 'UB账单周期'})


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
    if isinstance(value, dt.datetime):
        return value.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(value, dt.date):
        return value.strftime('%Y-%m-%d')
    text = str(value).strip()
    return '' if text.lower() in ('nan', 'none') else text


def _parse_datetime_or_date(value):
    """将日期/日期时间文本转换为真实 datetime.datetime / datetime.date；无法解析则返回 None。"""
    if isinstance(value, dt.datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, dt.date):
        return value
    text = _clean_text(value)
    if not text:
        return None
    m_dt = _DATETIME_RE.match(text)
    if m_dt:
        try:
            y, mo, d, hh, mm, ss = (int(m_dt.group(i) or 0) for i in range(1, 7))
            return dt.datetime(y, mo, d, hh, mm, ss)
        except ValueError:
            return None
    m_d = _DATE_RE.match(text)
    if m_d:
        try:
            return dt.date(int(m_d.group(1)), int(m_d.group(2)), int(m_d.group(3)))
        except ValueError:
            return None
    m_c = _COMPACT_DATE_RE.match(text)
    if m_c:
        try:
            return dt.date(int(m_c.group(1)), int(m_c.group(2)), int(m_c.group(3)))
        except ValueError:
            return None
    return None


def _convert_cell_value(value, col_name=''):
    """将单元格中的数值文本与日期文本统一转换为真实的 Python 数值/日期类型。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (dt.datetime, dt.date)):
        return value.replace(tzinfo=None) if isinstance(value, dt.datetime) else value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and value.is_integer() and abs(value) < 10**15:
            return int(value)
        return value

    text = _clean_text(value)
    if not text:
        return None

    # 强制保留文本的列（如 17 位长绑定ID、账单周期区间、6位方案年月等）
    if col_name in _FORCE_TEXT_COLUMNS:
        return text

    # 1. 尝试解析日期时间 / 日期（避免把 8 位日期误当整数，仅对含分隔符的日期或在日期列中解析 8 位紧凑日期）
    if _DATETIME_RE.match(text) or _DATE_RE.match(text):
        parsed = _parse_datetime_or_date(text)
        if parsed is not None:
            return parsed
    if ('日期' in col_name or '时间' in col_name) and _COMPACT_DATE_RE.match(text):
        parsed = _parse_datetime_or_date(text)
        if parsed is not None:
            return parsed

    # 2. 尝试解析百分比文本（如 "12.50%"）
    if text.endswith('%') and len(text) > 1:
        num_part = text[:-1].strip().replace(',', '')
        if _INT_RE.match(num_part) or _FLOAT_RE.match(num_part):
            return ('__pct__', float(num_part) / 100.0)

    # 3. 尝试解析整数 / 浮点数值文本（排除前导 0 编码和超过 15 位防 Excel 精度丢失的长串）
    raw_num = text.replace(',', '') if (',' in text and re.fullmatch(r'-?\d{1,3}(?:,\d{3})+(?:\.\d+)?', text)) else text
    if _INT_RE.match(raw_num):
        digits = raw_num.lstrip('-')
        if len(digits) <= 15 and not (len(digits) > 1 and digits.startswith('0')):
            return int(raw_num)
        return text
    if _FLOAT_RE.match(raw_num):
        digits = raw_num.split('.')[0].lstrip('-')
        if len(digits) <= 15:
            val = float(raw_num)
            return int(val) if val.is_integer() else val
    return text


def _write_typed_cell(ws, row_idx, col_idx, value, formats, *, col_name='', align_left=False):
    converted = _convert_cell_value(value, col_name=col_name)
    txt_fmt = formats['data_left'] if align_left else formats['data']
    if converted is None or converted == '':
        ws.write_blank(row_idx, col_idx, None, txt_fmt)
        return
    if isinstance(converted, tuple) and len(converted) == 2 and converted[0] == '__pct__':
        ws.write_number(row_idx, col_idx, converted[1], formats['pct'])
        return
    if isinstance(converted, dt.datetime):
        ws.write_datetime(row_idx, col_idx, converted, formats['datetime'])
        return
    if isinstance(converted, dt.date):
        ws.write_datetime(row_idx, col_idx, dt.datetime(converted.year, converted.month, converted.day), formats['date'])
        return
    if isinstance(converted, int):
        ws.write_number(row_idx, col_idx, converted, formats['int'])
        return
    if isinstance(converted, float):
        ws.write_number(row_idx, col_idx, converted, formats['float'])
        return
    ws.write_string(row_idx, col_idx, str(converted), txt_fmt)


def extract_plan_year_month(raw_value):
    """从「扣款方案名称ID」中提取合法 6 位年月 YYYYMM（排除末尾括号内的方案 ID）。"""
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


def _normalize_bind_status(raw_status):
    text = _clean_text(raw_status)
    mapping = {
        'EFFECTIVE': BIND_EFFECTIVE,
        '生效中': BIND_EFFECTIVE,
        'WAIT_EFFECTIVE': BIND_WAIT_EFFECTIVE,
        '待生效': BIND_WAIT_EFFECTIVE,
        'WAIT_CONFIRM': BIND_WAIT_CONFIRM,
        'INIT': BIND_WAIT_CONFIRM,
        '待确认': BIND_WAIT_CONFIRM,
    }
    return mapping.get(text, text)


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
    frame['骑手姓名'] = frame['骑手姓名'].map(_clean_text) if '骑手姓名' in frame.columns else ''

    dedup_keys = ['日期', '骑手ID'] + (['团队ID'] if '团队ID' in frame.columns else ['团队名称'])
    frame = frame.drop_duplicates(subset=dedup_keys)

    rider_totals = frame.groupby('骑手ID')['有效完成单'].sum()
    positive_riders = rider_totals.loc[rider_totals > 0].index
    frame = frame.loc[frame['骑手ID'].isin(positive_riders)].copy()
    if frame.empty:
        return []
    if frame['团队名称'].eq('').any():
        raise BillCollectionError('有单骑手缺少团队名称，无法按站点关联薪资方案绑定与风神账单')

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


def _read_binding_records(binding_path):
    """读取「薪资方案绑定」原始 XLSX，返回 (headers, raw_rows, by_rider_station)。"""
    path = Path(binding_path)
    if not path.is_file():
        raise BillCollectionError(f'缺少薪资方案绑定文件：{path.name}')
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = wb[RAW_BINDING_SHEET_TITLE] if RAW_BINDING_SHEET_TITLE in wb.sheetnames else wb.active
        row_iter = sheet.iter_rows(values_only=True)
        raw_header = next(row_iter, None)
        if not raw_header:
            raise BillCollectionError('薪资方案绑定文件表头为空')
        headers = [str(cell).strip() if cell is not None else '' for cell in raw_header]
        while headers and not headers[-1]:
            headers.pop()
        col_count = len(headers)
        header_idx = {name: idx for idx, name in enumerate(headers) if name}

        rider_col = header_idx.get('骑手ID')
        site_col = header_idx.get('站点名称')
        plan_col = header_idx.get('扣款方案名称ID')
        status_col = header_idx.get('生效状态')
        start_col = header_idx.get('生效时间')
        name_col = header_idx.get('骑手姓名')
        missing = [k for k, col in (('骑手ID', rider_col), ('站点名称', site_col),
                                    ('扣款方案名称ID', plan_col), ('生效状态', status_col))
                   if col is None]
        if missing:
            raise BillCollectionError('薪资方案绑定缺少必要列：' + '、'.join(missing))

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
            start_val = trimmed[start_col] if (start_col is not None and start_col < len(trimmed)) else None
            record = {
                'rider_name': _clean_text(trimmed[name_col] if (name_col is not None and name_col < len(trimmed)) else None),
                'site_name': site_name,
                'deduction_plan': _clean_text(trimmed[plan_col] if plan_col < len(trimmed) else None),
                'bind_status': _normalize_bind_status(trimmed[status_col] if status_col < len(trimmed) else None),
                'effective_time': _parse_datetime_or_date(start_val) or _clean_text(start_val),
                'effective_time_text': _clean_text(start_val),
            }
            by_key.setdefault((rider_id, team_key), []).append(record)
        return headers, raw_rows, by_key
    finally:
        wb.close()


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
        missing = [k for k, col in (('骑手ID', rider_col), ('骑手所属站点名称', site_col),
                                    ('扣款方案名称ID', plan_col)) if col is None]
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


def _compare_plans(eff_plan, ub_plans):
    """对照薪资配置台生效中扣款方案与 UB 账单扣款方案。"""
    if not ub_plans:
        return 'UB无记录'
    if not eff_plan:
        return '配置台无生效方案'
    norm_eff = _SPACE_RE.sub('', eff_plan).replace('（', '(').replace('）', ')')
    norm_ub = {_SPACE_RE.sub('', p).replace('（', '(').replace('）', ')') for p in ub_plans if p}
    if not norm_ub:
        return 'UB无扣款方案'
    return '一致' if norm_ub == {norm_eff} else '不一致'


def _build_detail_rows(city, rider_stations, binding_by_key, ub_by_key):
    """三源对照：每个 (骑手ID, 团队/站点名称) 保留 1 行，以薪资方案绑定「生效中」为换绑判定主口径。"""
    detail_rows = []
    for item in rider_stations:
        key = (item['rider_id'], item['team_key'])
        bind_recs = binding_by_key.get(key) or []
        ub_recs = ub_by_key.get(key) or []

        eff_recs = [r for r in bind_recs if r['bind_status'] == BIND_EFFECTIVE]
        wait_eff_recs = [r for r in bind_recs if r['bind_status'] == BIND_WAIT_EFFECTIVE]
        wait_cfm_recs = [r for r in bind_recs if r['bind_status'] == BIND_WAIT_CONFIRM]

        # 互斥主绑定状态：生效中 > 待生效 > 待确认 > 未绑定
        if eff_recs:
            main_bind_status = BIND_EFFECTIVE
            # 若存在多条生效中记录，优先选已换绑 (>= 202612) 且生效时间最新的
            eff_recs.sort(
                key=lambda r: (
                    1 if classify_rebind_status(r['deduction_plan'])[1] == STATUS_REBOUND else 0,
                    r['effective_time_text'],
                ),
                reverse=True,
            )
            chosen_eff = eff_recs[0]
            eff_plan = chosen_eff['deduction_plan']
            eff_time = chosen_eff['effective_time']
            plan_ym, rebind_status = classify_rebind_status(eff_plan)
            bind_rider_name = chosen_eff['rider_name']
        elif wait_eff_recs:
            main_bind_status = BIND_WAIT_EFFECTIVE
            eff_plan = ''
            eff_time = wait_eff_recs[0]['effective_time']
            plan_ym, rebind_status = '', STATUS_UNREBOUND
            bind_rider_name = wait_eff_recs[0]['rider_name']
        elif wait_cfm_recs:
            main_bind_status = BIND_WAIT_CONFIRM
            eff_plan = ''
            eff_time = wait_cfm_recs[0]['effective_time']
            plan_ym, rebind_status = '', STATUS_UNREBOUND
            bind_rider_name = wait_cfm_recs[0]['rider_name']
        else:
            main_bind_status = BIND_UNBOUND
            eff_plan = ''
            eff_time = None
            plan_ym, rebind_status = '', STATUS_UNREBOUND
            bind_rider_name = ''

        # 整理待生效/待确认提示
        pending_notes = []
        for rec in (*wait_eff_recs, *wait_cfm_recs):
            t_str = rec['effective_time_text'][:10] if rec['effective_time_text'] else ''
            tag = f"{rec['bind_status']}({t_str})" if t_str else rec['bind_status']
            note = f"{tag}: {rec['deduction_plan']}" if rec['deduction_plan'] else tag
            if note not in pending_notes:
                pending_notes.append(note)

        # 整理 UB 账单对照列
        ub_periods = list(dict.fromkeys(r['bill_period'] for r in ub_recs if r['bill_period']))
        ub_plans = list(dict.fromkeys(r['deduction_plan'] for r in ub_recs if r['deduction_plan']))
        ub_statuses = list(dict.fromkeys(r['bill_status'] for r in ub_recs if r['bill_status']))
        ub_rider_name = next((r['rider_name'] for r in ub_recs if r['rider_name']), '')

        detail_rows.append({
            'city': city,
            'team_name': item['team_name'],
            'rider_id': item['rider_id'],
            'rider_name': item['rider_name'] or bind_rider_name or ub_rider_name,
            'total_orders': int(item['total_orders']),
            'bind_status': main_bind_status,
            'eff_plan': eff_plan,
            'eff_time': eff_time,
            'plan_ym': plan_ym,
            'rebind_status': rebind_status,
            'pending_plan': '；'.join(pending_notes),
            'ub_period': ' / '.join(ub_periods),
            'ub_plan': ' / '.join(ub_plans),
            'ub_status': ' / '.join(ub_statuses) if ub_recs else '未匹配UB账单',
            'plan_match': _compare_plans(eff_plan, ub_plans),
        })
    return detail_rows


def _empty_bucket():
    return {
        'total_riders': 0,
        'total_orders': 0,
        'rebound_riders': 0,
        'rebound_orders': 0,
        'unrebound_riders': 0,
        'unrebound_orders': 0,
        'bind_effective': 0,
        'bind_wait_effective': 0,
        'bind_wait_confirm': 0,
        'bind_unbound': 0,
    }


def _aggregate_stats(detail_rows, city):
    """汇总城市级统计与团队/站点级统计（严格满足互斥总人数守恒）。"""
    city_bucket = _empty_bucket()
    station_buckets = {}
    for row in detail_rows:
        orders = int(row['total_orders'])
        is_ok = row['rebind_status'] == STATUS_REBOUND
        b_status = row['bind_status']
        for bucket in (city_bucket, station_buckets.setdefault(row['team_name'], _empty_bucket())):
            bucket['total_riders'] += 1
            bucket['total_orders'] += orders
            if is_ok:
                bucket['rebound_riders'] += 1
                bucket['rebound_orders'] += orders
            else:
                bucket['unrebound_riders'] += 1
                bucket['unrebound_orders'] += orders
            if b_status == BIND_EFFECTIVE:
                bucket['bind_effective'] += 1
            elif b_status == BIND_WAIT_EFFECTIVE:
                bucket['bind_wait_effective'] += 1
            elif b_status == BIND_WAIT_CONFIRM:
                bucket['bind_wait_confirm'] += 1
            else:
                bucket['bind_unbound'] += 1

    city_summary = {'city': city, **city_bucket}
    station_rows = [
        {'city': city, 'team_name': team_name, **bucket}
        for team_name, bucket in station_buckets.items()
    ]
    station_rows.sort(key=lambda r: (-r['unrebound_riders'], -r['total_riders'], r['team_name']))
    return city_summary, station_rows


def _ratio(part, total):
    return (part / total) if total > 0 else 0.0


def _make_formats(book):
    """统一工作簿样式：微软雅黑 10 号居中、无千位符整数格式 '0'、标准日期/时间格式。"""
    hdr_group_fmts = {}
    for (start_c, end_c), color in ANALYSIS_HEADER_FILLS:
        fmt = book.add_format({
            'font_name': '微软雅黑', 'font_size': 10, 'bold': True,
            'bg_color': color, 'align': 'center', 'valign': 'vcenter',
            'text_wrap': True, 'border': 1,
        })
        for col in range(start_c, end_c + 1):
            hdr_group_fmts[col] = fmt

    return {
        'analysis_hdr': hdr_group_fmts,
        'analysis_total': book.add_format({
            'font_name': '微软雅黑', 'font_size': 10, 'bold': True,
            'bg_color': ANALYSIS_TOTAL_FILL, 'align': 'center', 'valign': 'vcenter', 'border': 1,
        }),
        'analysis_total_int': book.add_format({
            'font_name': '微软雅黑', 'font_size': 10, 'bold': True,
            'bg_color': ANALYSIS_TOTAL_FILL, 'align': 'center', 'valign': 'vcenter',
            'border': 1, 'num_format': '0',
        }),
        'analysis_total_pct': book.add_format({
            'font_name': '微软雅黑', 'font_size': 10, 'bold': True,
            'bg_color': ANALYSIS_TOTAL_FILL, 'align': 'center', 'valign': 'vcenter',
            'border': 1, 'num_format': '0.00%',
        }),
        'header': book.add_format({
            'bg_color': '#F8CBAD', 'font_name': '微软雅黑', 'font_size': 10,
            'bold': True, 'align': 'center', 'valign': 'vcenter', 'border': 1,
        }),
        'data': book.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter', 'border': 1,
        }),
        'data_left': book.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'left', 'valign': 'vcenter', 'border': 1,
        }),
        'int': book.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter', 'border': 1, 'num_format': '0',
        }),
        'float': book.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter', 'border': 1, 'num_format': '0.##',
        }),
        'pct': book.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter', 'border': 1, 'num_format': '0.00%',
        }),
        'date': book.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter', 'border': 1, 'num_format': 'yyyy-mm-dd',
        }),
        'datetime': book.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter', 'border': 1, 'num_format': 'yyyy-mm-dd hh:mm:ss',
        }),
        'rebound': book.add_format({
            'bg_color': '#E2EFDA', 'font_color': '#375623', 'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter', 'border': 1,
        }),
        'unrebound': book.add_format({
            'bg_color': '#FCE4D6', 'font_color': '#C00000', 'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter', 'border': 1,
        }),
        'mismatch': book.add_format({
            'bg_color': '#FFF2CC', 'font_color': '#7F6000', 'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter', 'border': 1,
        }),
    }


def _write_summary_sheet(book, formats, city_summaries, station_rows, month):
    """参考异常跟进表排版：两行分组合并表头 + 上方城市汇总 + 天蓝色汇总行 + 下方站点未换绑降序汇总 + 红色数据条。"""
    ws = book.add_worksheet(SUMMARY_SHEET_TITLE)
    ws.set_default_row(18)
    ws.freeze_panes(2, 0)
    ws.set_row(0, 20)
    ws.set_row(1, 32)

    month_label = f"{int(month[5:7])}月" if len(month) >= 7 else month
    col_widths = [10.0, 34.0] + [13.0] * (ANALYSIS_DATA_COLUMNS - 2)
    for row in city_summaries:
        col_widths[0] = max(col_widths[0], column_width(display_width(row['city'])))
    for row in station_rows:
        col_widths[0] = max(col_widths[0], column_width(display_width(row['city'])))
        col_widths[1] = max(col_widths[1], column_width(display_width(row['team_name'])))
    for idx, width in enumerate(col_widths):
        ws.set_column(idx, idx, min(width, 46.0))

    hdr = formats['analysis_hdr']
    ws.merge_range(0, 0, 1, 0, '城市', hdr[0])
    ws.merge_range(0, 1, 1, 1, '站点', hdr[1])
    ws.merge_range(0, 2, 0, 3, f'{month_label}基础统计', hdr[2])
    ws.merge_range(0, 4, 0, 9, '扣款方案换绑情况（生效中>=202612）', hdr[4])
    ws.merge_range(0, 10, 0, 13, '绑定状态分布', hdr[10])

    for offset, title in enumerate(ANALYSIS_SUB_HEADERS):
        col = 2 + offset
        ws.write_string(1, col, title, hdr[col])

    def _emit_row(r_idx, city_val, site_val, bucket, *, is_total=False):
        txt_f = formats['analysis_total'] if is_total else formats['data']
        site_f = formats['analysis_total'] if is_total else (formats['data'] if site_val == city_val else formats['data_left'])
        int_f = formats['analysis_total_int'] if is_total else formats['int']
        pct_f = formats['analysis_total_pct'] if is_total else formats['pct']

        if city_val:
            ws.write_string(r_idx, 0, city_val, txt_f)
        else:
            ws.write_blank(r_idx, 0, None, txt_f)
        if site_val:
            ws.write_string(r_idx, 1, site_val, site_f)
        else:
            ws.write_blank(r_idx, 1, None, txt_f)

        total_r = int(bucket['total_riders'])
        rebound_r = int(bucket['rebound_riders'])
        unrebound_r = int(bucket['unrebound_riders'])

        ws.write_number(r_idx, 2, total_r, int_f)
        ws.write_number(r_idx, 3, int(bucket['total_orders']), int_f)
        ws.write_number(r_idx, 4, rebound_r, int_f)
        ws.write_number(r_idx, 5, _ratio(rebound_r, total_r), pct_f)
        ws.write_number(r_idx, 6, int(bucket['rebound_orders']), int_f)
        ws.write_number(r_idx, 7, unrebound_r, int_f)
        ws.write_number(r_idx, 8, _ratio(unrebound_r, total_r), pct_f)
        ws.write_number(r_idx, 9, int(bucket['unrebound_orders']), int_f)
        ws.write_number(r_idx, 10, int(bucket['bind_effective']), int_f)
        ws.write_number(r_idx, 11, int(bucket['bind_wait_effective']), int_f)
        ws.write_number(r_idx, 12, int(bucket['bind_wait_confirm']), int_f)
        ws.write_number(r_idx, 13, int(bucket['bind_unbound']), int_f)

    totals = _empty_bucket()
    cur_row = 2
    for row in city_summaries:
        _emit_row(cur_row, row['city'], row['city'], row, is_total=False)
        for key in totals:
            totals[key] += int(row[key])
        cur_row += 1

    _emit_row(cur_row, '汇总', f'{len(city_summaries)}城/{len(station_rows)}站', totals, is_total=True)
    ws.set_row(cur_row, 20)
    cur_row += 1

    for row in station_rows:
        _emit_row(cur_row, row['city'], row['team_name'], row, is_total=False)
        cur_row += 1

    if cur_row > 2:
        ws.conditional_format(
            2, ANALYSIS_UNREBOUND_RATIO_COL, cur_row - 1, ANALYSIS_UNREBOUND_RATIO_COL,
            {
                'type': 'data_bar',
                'min_type': 'num', 'min_value': 0,
                'max_type': 'num', 'max_value': 1,
                'bar_color': '#FF7C80',
            },
        )


def _write_detail_sheet(book, formats, detail_rows):
    ws = book.add_worksheet(DETAIL_SHEET_TITLE)
    ws.set_default_row(18)
    keys = (
        'city', 'team_name', 'rider_id', 'rider_name', 'total_orders',
        'bind_status', 'eff_plan', 'eff_time', 'plan_ym', 'rebind_status',
        'pending_plan', 'ub_period', 'ub_plan', 'ub_status', 'plan_match',
    )
    left_cols = {1, 6, 10, 12}
    widths = [max(10.0, column_width(display_width(h))) for h in DETAIL_HEADERS]
    for row in detail_rows[:3000]:
        for idx, key in enumerate(keys):
            val = row[key]
            w = 21.0 if isinstance(val, dt.datetime) else column_width(display_width(val))
            if w > widths[idx]:
                widths[idx] = w
    for idx, width in enumerate(widths):
        ws.set_column(idx, idx, min(width, 48.0))

    ws.freeze_panes(1, 0)
    ws.write_row(0, 0, DETAIL_HEADERS, formats['header'])
    ws.set_row(0, 22)

    for r_idx, row in enumerate(detail_rows, start=1):
        for c_idx, key in enumerate(keys):
            col_name = DETAIL_HEADERS[c_idx]
            val = row[key]
            if key == 'rebind_status':
                fmt = formats['rebound'] if val == STATUS_REBOUND else formats['unrebound']
                ws.write_string(r_idx, c_idx, str(val), fmt)
            elif key == 'plan_match' and val == '不一致':
                ws.write_string(r_idx, c_idx, str(val), formats['mismatch'])
            else:
                _write_typed_cell(ws, r_idx, c_idx, val, formats, col_name=col_name, align_left=(c_idx in left_cols))

    if detail_rows:
        ws.autofilter(0, 0, len(detail_rows), len(DETAIL_HEADERS) - 1)


def _write_raw_sheet(book, formats, sheet_title, headers, rows):
    """写入原始底表并全量转换数值文本与日期文本。"""
    ws = book.add_worksheet(sheet_title)
    ws.set_default_row(17)
    widths = [max(10.0, column_width(display_width(h))) for h in headers]
    for row in rows[:2000]:
        for idx, val in enumerate(row[:len(headers)]):
            w = 21.0 if isinstance(val, dt.datetime) else column_width(display_width(val))
            if w > widths[idx]:
                widths[idx] = w
    for idx, width in enumerate(widths):
        ws.set_column(idx, idx, min(width, 40.0))

    ws.freeze_panes(1, 0)
    ws.write_row(0, 0, headers, formats['header'])
    ws.set_row(0, 20)
    for r_idx, row in enumerate(rows, start=1):
        for c_idx in range(len(headers)):
            val = row[c_idx] if c_idx < len(row) else None
            _write_typed_cell(ws, r_idx, c_idx, val, formats, col_name=headers[c_idx])


def generate_deduction_rebind(detail_file, ub_file, city, month, start, end, output_dir,
                              *, binding_file=None, stamp=None, cancelled=None, log=None):
    """生成单城市「扣款方案换绑情况」工作簿（含 5 个子表）及统计 sidecar。"""
    _checkpoint(cancelled)
    report = log or (lambda _msg: None)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    if binding_file is None:
        raise BillCollectionError('扣款方案换绑情况缺少来源资料：薪资方案绑定')

    detail_frame = _read_detail_frame(detail_file)
    _checkpoint(cancelled)
    rider_stations = _prepare_rider_station_orders(detail_frame, start, end)
    _checkpoint(cancelled)
    bind_headers, bind_raw_rows, binding_by_key = _read_binding_records(binding_file)
    _checkpoint(cancelled)
    ub_headers, ub_raw_rows, ub_by_key = _read_ub_records(ub_file)
    _checkpoint(cancelled)

    detail_rows = _build_detail_rows(city, rider_stations, binding_by_key, ub_by_key)
    city_summary, station_rows = _aggregate_stats(detail_rows, city)

    filename = archive_filename(city, 'deduction_rebind', start, end, suffix='.xlsx', stamp=stamp)
    target = output_dir / filename
    temporary = output_dir / ('.换绑临时_' + uuid.uuid4().hex + '.xlsx')

    book = xlsxwriter.Workbook(str(temporary), {
        'constant_memory': True,
        'strings_to_formulas': False,
        'strings_to_urls': False,
        'remove_timezone': True,
    })
    closed = False
    try:
        formats = _make_formats(book)
        _write_summary_sheet(book, formats, [city_summary], station_rows, month)
        _checkpoint(cancelled)
        _write_detail_sheet(book, formats, detail_rows)
        _checkpoint(cancelled)
        _write_raw_sheet(book, formats, RAW_BINDING_SHEET_TITLE, bind_headers, bind_raw_rows)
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
        f"未换绑 {city_summary['unrebound_riders']}（生效中 {city_summary['bind_effective']} / "
        f"待生效 {city_summary['bind_wait_effective']} / 待确认 {city_summary['bind_wait_confirm']} / "
        f"未绑定 {city_summary['bind_unbound']}）"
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


def _read_city_workbook_tables(source_path, city):
    """读取单城成品中的明细表及 3 份原始底表（供多城市汇总合并）。"""
    wb = load_workbook(source_path, read_only=True, data_only=True)
    try:
        if DETAIL_SHEET_TITLE not in wb.sheetnames:
            raise BillCollectionError(f'城市成品缺少子表：{DETAIL_SHEET_TITLE}')
        ws = wb[DETAIL_SHEET_TITLE]
        row_iter = ws.iter_rows(values_only=True)
        header = next(row_iter, None)
        if not header or [str(v).strip() if v is not None else '' for v in header[:len(DETAIL_HEADERS)]] != DETAIL_HEADERS:
            raise BillCollectionError('城市成品明细表表头不一致，未生成汇总')
        detail_rows = []
        for raw in row_iter:
            if not raw or all(v is None or str(v).strip() == '' for v in raw[:len(DETAIL_HEADERS)]):
                continue
            detail_rows.append({
                'city': _clean_text(raw[0]),
                'team_name': _clean_text(raw[1]),
                'rider_id': _normalize_rider_id(raw[2]),
                'rider_name': _clean_text(raw[3]),
                'total_orders': int(float(raw[4])) if raw[4] is not None and str(raw[4]).strip() != '' else 0,
                'bind_status': _clean_text(raw[5]),
                'eff_plan': _clean_text(raw[6]),
                'eff_time': _parse_datetime_or_date(raw[7]) or _clean_text(raw[7]),
                'plan_ym': _clean_text(raw[8]),
                'rebind_status': _clean_text(raw[9]),
                'pending_plan': _clean_text(raw[10]),
                'ub_period': _clean_text(raw[11]),
                'ub_plan': _clean_text(raw[12]),
                'ub_status': _clean_text(raw[13]),
                'plan_match': _clean_text(raw[14]),
            })

        def _extract_raw(sheet_name):
            if sheet_name not in wb.sheetnames:
                return None, []
            rws = wb[sheet_name]
            it = rws.iter_rows(values_only=True)
            hdr = next(it, None)
            if not hdr:
                return None, []
            cols = [str(v).strip() if v is not None else '' for v in hdr]
            while cols and not cols[-1]:
                cols.pop()
            has_city = bool(cols and cols[0] == '城市')
            out_cols = cols if has_city else ['城市', *cols]
            out_rows = []
            for r in it:
                vals = list(r[:len(cols)])
                if not any(v is not None and str(v).strip() != '' for v in vals):
                    continue
                out_rows.append(vals if has_city else [city, *vals])
            return out_cols, out_rows

        raw_tables = {
            RAW_BINDING_SHEET_TITLE: _extract_raw(RAW_BINDING_SHEET_TITLE),
            RAW_UB_SHEET_TITLE: _extract_raw(RAW_UB_SHEET_TITLE),
            RAW_DETAIL_SHEET_TITLE: _extract_raw(RAW_DETAIL_SHEET_TITLE),
        }
        return detail_rows, raw_tables
    finally:
        wb.close()


def build_deduction_rebind_summaries(root, config, files, items, cancelled, report=None):
    """按月合并多城市「扣款方案换绑情况」成品，保留全部 5 个子表（分析表+明细+三份原始底表）。"""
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
        merged_raw_headers = {RAW_BINDING_SHEET_TITLE: None, RAW_UB_SHEET_TITLE: None, RAW_DETAIL_SHEET_TITLE: None}
        merged_raw_rows = {RAW_BINDING_SHEET_TITLE: [], RAW_UB_SHEET_TITLE: [], RAW_DETAIL_SHEET_TITLE: []}

        for info in sources:
            _checkpoint(cancelled)
            city = info['city']
            source_path = _verify_source_file(root, info)
            detail_rows, raw_tables = _read_city_workbook_tables(source_path, city)
            city_summary, station_rows = _aggregate_stats(detail_rows, city)
            all_city_summaries.append(city_summary)
            all_station_rows.extend(station_rows)
            all_detail_rows.extend(detail_rows)
            for sheet_name, (cols, rows) in raw_tables.items():
                if cols is not None:
                    if merged_raw_headers[sheet_name] is None:
                        merged_raw_headers[sheet_name] = cols
                    merged_raw_rows[sheet_name].extend(rows)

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
            'remove_timezone': True,
        })
        closed = False
        try:
            formats = _make_formats(book)
            _write_summary_sheet(book, formats, all_city_summaries, all_station_rows, month)
            _checkpoint(cancelled)
            _write_detail_sheet(book, formats, all_detail_rows)
            for sheet_name in (RAW_BINDING_SHEET_TITLE, RAW_UB_SHEET_TITLE, RAW_DETAIL_SHEET_TITLE):
                _checkpoint(cancelled)
                cols = merged_raw_headers[sheet_name]
                if cols:
                    _write_raw_sheet(book, formats, sheet_name, cols, merged_raw_rows[sheet_name])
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
