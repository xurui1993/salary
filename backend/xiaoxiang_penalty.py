"""小象超市灯塔「扣罚明细」按违规日期区间拉取、分类并生成汇总/明细双工作簿。"""
from __future__ import annotations

from collections import Counter
import datetime as dt
from decimal import Decimal, InvalidOperation
from pathlib import Path

import xlsxwriter

from excel_formatter import clamp_width, display_width
import xiaoxiang_lighthouse as xl

LIST_PATH = '/api/s/peisong/suppliergovernpenalty/list'
PAGE_LIMIT = 200
_API_MAX_ROWS = 10_000
_TZ = dt.timezone(dt.timedelta(hours=8))

_PENALTY_OBJECT_MAP = {10: '配送员', 20: '合作商'}

# 删除 9 列（门店id/站点id/合作商名称/扣罚对象/违规人员类型/风控单号/其他单号/扣罚账期/制单人）后保留的 19 列
COLUMNS = (
    ('id', '扣罚id'),
    ('ctime', '创建时间'),
    ('firstRuleName', '一级类目'),
    ('secondRuleName', '二级类目'),
    ('thirdRuleName', '三级类目'),
    ('fourthRuleName', '四级类目'),
    ('penaltyTimes', '违规次数'),
    ('dataSourceName', '违规来源'),
    ('cityName', '城市'),
    ('siteName', '站点名称'),
    ('violatorId', '违规人id'),
    ('violatorName', '违规人姓名'),
    ('violationDate', '违规日期'),
    ('penaltyAmount', '扣罚金额'),
    ('goodsDamageAmount', '货损金额'),
    ('outOrderId', '订单号'),
    ('judgeOrderType', '判责单类型'),
    ('judgeOrderId', '判责单号'),
    ('remark', '备注'),
)

# 固定 6 个分类子表顺序（无数据时保留表头）
CATEGORY_ORDER = (
    '客诉',
    '督导扣罚',
    '刷单',
    '保温包',
    '违规补时',
    '虚假点送达',
)
OTHER_CATEGORY = '其他'

# 分类扫描的原始文本字段（在删列前执行分类）
_CLASSIFY_SOURCE_KEYS = (
    'firstRuleName',
    'secondRuleName',
    'thirdRuleName',
    'fourthRuleName',
    'dataSourceName',
    'judgeOrderType',
    'remark',
)

# 关键词优先级匹配规则（经 2026 年 10-12 月 15,062 条全量数据校验）
CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('刷单', ('刷单',)),
    ('督导扣罚', ('督导',)),
    ('保温包', ('保温包', '循环物资')),
    ('违规补时', ('违规补时', '违规上报异常', '虚假申诉', '门店提前交接')),
    ('虚假点送达', ('虚假点送达',)),
    ('客诉', ('客诉',)),
)

_AMOUNT_KEYS = frozenset({'penaltyAmount', 'goodsDamageAmount'})
_INT_KEYS = frozenset({'penaltyTimes'})
_NUMERIC_ID_KEYS = frozenset({'id', 'violatorId', 'judgeOrderId'})
_LONG_TEXT_ID_KEYS = frozenset({'outOrderId'})
_DATETIME_KEYS = frozenset({'ctime'})
_DATE_KEYS = frozenset({'violationDate'})


def _xlsx_col_letter(col_idx: int) -> str:
    """0-based column index -> Excel column letter (0->A, 25->Z, 26->AA)."""
    result = []
    n = col_idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result.append(chr(ord('A') + rem))
    return ''.join(reversed(result))


def _ms_to_beijing_datetime(value) -> dt.datetime | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    # xlsxwriter 要求 naive datetime，先转北京时间再去掉 tzinfo
    return dt.datetime.fromtimestamp(value / 1000.0, _TZ).replace(tzinfo=None)


def _ms_to_beijing_date(value) -> dt.date | None:
    moment = _ms_to_beijing_datetime(value)
    return moment.date() if moment is not None else None


def _to_excel_int_or_text(value):
    """<=15 位非前导零纯数字转常规整数，超长（防 Excel 15 位精度截断）或非纯数字保留文本。"""
    if value is None or isinstance(value, bool):
        return ''
    if isinstance(value, int):
        return value if abs(value) < 10**15 else str(value)
    text = str(value).strip()
    if not text:
        return ''
    if text.isdigit() and len(text) <= 15 and (len(text) == 1 or not text.startswith('0')):
        return int(text)
    return text


def _format_amount(row: dict, key: str):
    raw = row.get(key)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        dec = (Decimal(str(int(raw))) / Decimal('10000')).quantize(Decimal('0.01'))
        return float(dec)
    doc_val = row.get(key + 'Doc')
    if doc_val not in (None, ''):
        try:
            return float(Decimal(str(doc_val).strip()).quantize(Decimal('0.01')))
        except InvalidOperation:
            return str(doc_val)
    return 0.0


def is_partner_penalty(row: dict) -> bool:
    """判断是否为「扣罚对象 = 合作商」的记录（此类记录统一剔除，仅保留配送员记录）。"""
    desc = str(row.get('penaltyObjectTypeDesc') or '').strip()
    if desc:
        return desc == '合作商'
    return row.get('penaltyObjectType') == 20


def classify_penalty_row(row: dict) -> str:
    """按优先级从原始全量字段关键词匹配分类，未命中落入「其他」。"""
    haystack = ' '.join(str(row.get(k) or '').strip() for k in _CLASSIFY_SOURCE_KEYS)
    for category, keywords in CATEGORY_RULES:
        if any(kw in haystack for kw in keywords):
            return category
    return OTHER_CATEGORY


def _row_values(row: dict) -> list:
    values = []
    for key, _ in COLUMNS:
        if key in _DATETIME_KEYS:
            values.append(_ms_to_beijing_datetime(row.get(key)))
        elif key in _DATE_KEYS:
            values.append(_ms_to_beijing_date(row.get(key)))
        elif key in _AMOUNT_KEYS:
            values.append(_format_amount(row, key))
        elif key in _INT_KEYS:
            v = row.get(key)
            values.append(int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else '')
        elif key in _NUMERIC_ID_KEYS:
            values.append(_to_excel_int_or_text(row.get(key)))
        elif key in _LONG_TEXT_ID_KEYS:
            v = row.get(key)
            values.append('' if v is None else str(v).strip())
        else:
            v = row.get(key)
            values.append('' if v is None else str(v).strip())
    return values


def _date_range_ms(start_date: str, end_date: str) -> tuple[int, int]:
    first = dt.date.fromisoformat(start_date)
    last = dt.date.fromisoformat(end_date)
    if first > last:
        raise xl.LighthouseError('开始日期不能晚于结束日期')
    start_dt = dt.datetime(first.year, first.month, first.day, 0, 0, 0, tzinfo=_TZ)
    end_dt = dt.datetime(last.year, last.month, last.day, 23, 59, 59, 999000, tzinfo=_TZ)
    return int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000)


def _iter_month_ranges(start_date: str, end_date: str) -> list[tuple[str, str]]:
    """按自然月切分日期区间，避免跨多月查询触发接口单次 10,000 条分页上限。"""
    first = dt.date.fromisoformat(start_date)
    last = dt.date.fromisoformat(end_date)
    if first > last:
        raise xl.LighthouseError('开始日期不能晚于结束日期')
    chunks: list[tuple[str, str]] = []
    cursor = first
    while cursor <= last:
        if cursor.month == 12:
            month_end = dt.date(cursor.year, 12, 31)
        else:
            month_end = dt.date(cursor.year, cursor.month + 1, 1) - dt.timedelta(days=1)
        seg_end = min(month_end, last)
        chunks.append((cursor.isoformat(), seg_end.isoformat()))
        cursor = seg_end + dt.timedelta(days=1)
    return chunks


def _fetch_single_range(session, start_date: str, end_date: str, cancelled) -> tuple[list[dict], int]:
    start_ms, end_ms = _date_range_ms(start_date, end_date)
    rows: list[dict] = []
    total: int | None = None
    offset = 0
    while True:
        if cancelled is not None and cancelled.is_set():
            raise xl.LighthouseError('小象扣罚明细下载已取消')
        payload = {
            'violationDateTimeRange': {'startTime': start_ms, 'endTime': end_ms},
            'supplierId': xl.SUPPLIER_ID,
            'paging': {'needPagination': True, 'offset': offset, 'limit': PAGE_LIMIT},
        }
        response = session.post(xl.BASE + LIST_PATH, json=payload, timeout=30)
        if response.status_code in (401, 403):
            raise xl.SessionExpired('小象灯塔登录态已失效，请重新登录')
        if response.status_code != 200:
            raise xl.LighthouseError(f'小象扣罚明细接口返回异常（HTTP {response.status_code}）')
        try:
            body = response.json()
        except ValueError:
            raise xl.SessionExpired('小象灯塔会话已失效，返回非 JSON 页面') from None
        if not isinstance(body, dict) or body.get('code') != 0:
            msg = body.get('msg') or body.get('message') if isinstance(body, dict) else ''
            raise xl.LighthouseError(f'小象扣罚明细查询失败：{msg or "未知错误"}')
        data = body.get('data') if isinstance(body.get('data'), dict) else {}
        page_rows = data.get('penaltyList') if isinstance(data.get('penaltyList'), list) else []
        if total is None:
            total = int(data.get('total') or 0)
            if total > _API_MAX_ROWS:
                # 触发单段上限时交由上层二分日期区间继续拉取
                return [], total
        rows.extend(item for item in page_rows if isinstance(item, dict))
        if not page_rows or len(rows) >= total:
            break
        offset += len(page_rows)
        if offset > _API_MAX_ROWS:
            raise xl.LighthouseError('小象扣罚明细分页超出安全上限，已停止拉取')
    return rows, total or 0


def _fetch_range_adaptive(session, start_date: str, end_date: str, cancelled) -> tuple[list[dict], int]:
    rows, total = _fetch_single_range(session, start_date, end_date, cancelled)
    if total <= _API_MAX_ROWS:
        return rows, total
    first = dt.date.fromisoformat(start_date)
    last = dt.date.fromisoformat(end_date)
    if first >= last:
        raise xl.LighthouseError(f'小象扣罚明细单日（{start_date}）超过接口 10,000 条上限')
    mid = first + dt.timedelta(days=(last - first).days // 2)
    left_rows, left_total = _fetch_range_adaptive(session, first.isoformat(), mid.isoformat(), cancelled)
    right_rows, right_total = _fetch_range_adaptive(
        session, (mid + dt.timedelta(days=1)).isoformat(), last.isoformat(), cancelled
    )
    return left_rows + right_rows, left_total + right_total


def _fetch_all_rows(session, start_date: str, end_date: str, log, cancelled) -> tuple[list[dict], int]:
    all_rows: list[dict] = []
    seen_ids: set[str] = set()
    total_reported = 0
    for seg_start, seg_end in _iter_month_ranges(start_date, end_date):
        seg_rows, seg_total = _fetch_range_adaptive(session, seg_start, seg_end, cancelled)
        total_reported += seg_total
        for item in seg_rows:
            row_id = item.get('id')
            if row_id is not None:
                key = str(row_id)
                if key in seen_ids:
                    continue
                seen_ids.add(key)
            all_rows.append(item)
    log(f'[下载] 小象灯塔扣罚明细（违规日期 {start_date} 至 {end_date}）：共 {len(all_rows)} / {total_reported} 条')
    return all_rows, total_reported


def prepare_classified_rows(rows: list[dict]) -> tuple[list[tuple[str, dict]], dict]:
    """剔除合作商扣罚并完成分类，返回 ([(category, row), ...], stats)。"""
    classified: list[tuple[str, dict]] = []
    excluded_partner = 0
    counts: Counter[str] = Counter()
    for row in rows:
        if is_partner_penalty(row):
            excluded_partner += 1
            continue
        category = classify_penalty_row(row)
        classified.append((category, row))
        counts[category] += 1
    stats = {
        'total_raw': len(rows),
        'excluded_partner': excluded_partner,
        'valid_rows': len(classified),
        'counts': dict(counts),
    }
    return classified, stats


def build_output_filenames(
    start_date: str,
    end_date: str,
    stamp: str | dt.date | dt.datetime | None = None,
) -> tuple[str, str]:
    """生成汇总与明细文件名：{M}月扣款明细汇总{MMDD}.xlsx / {M}月扣款明细明细{MMDD}.xlsx。"""
    first = dt.date.fromisoformat(start_date)
    last = dt.date.fromisoformat(end_date)
    if (first.year, first.month) == (last.year, last.month):
        month_label = f'{first.month}月'
    else:
        month_label = f'{first.month}-{last.month}月'
    if stamp is None:
        mmdd = dt.datetime.now(_TZ).strftime('%m%d')
    elif isinstance(stamp, str):
        text = stamp.strip()
        if len(text) == 10:
            mmdd = dt.date.fromisoformat(text).strftime('%m%d')
        else:
            parsed = dt.datetime.fromisoformat(text.replace('Z', '+00:00'))
            mmdd = (parsed.astimezone(_TZ) if parsed.tzinfo else parsed).strftime('%m%d')
    elif isinstance(stamp, dt.datetime):
        mmdd = stamp.astimezone(_TZ).strftime('%m%d') if stamp.tzinfo else stamp.strftime('%m%d')
    else:
        mmdd = stamp.strftime('%m%d')
    return (
        f'{month_label}扣款明细汇总{mmdd}.xlsx',
        f'{month_label}扣款明细明细{mmdd}.xlsx',
    )


def _create_data_formats(workbook: xlsxwriter.Workbook) -> dict:
    base = {
        'font_name': '微软雅黑',
        'font_size': 10,
        'align': 'center',
        'valign': 'vcenter',
        'border': 1,
        'border_color': '#D9D9D9',
    }
    return {
        'header': workbook.add_format({**base, 'bold': True, 'bg_color': '#D9E1F2'}),
        'text': workbook.add_format({**base}),
        'text_at': workbook.add_format({**base, 'num_format': '@'}),
        'int': workbook.add_format({**base, 'num_format': '0'}),
        'amount': workbook.add_format({**base, 'num_format': '0.00'}),
        'date': workbook.add_format({**base, 'num_format': 'yyyy-mm-dd'}),
        'datetime': workbook.add_format({**base, 'num_format': 'yyyy-mm-dd hh:mm:ss'}),
    }


def _display_value_for_width(val) -> str:
    if val is None:
        return ''
    if isinstance(val, dt.datetime):
        return val.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(val, dt.date):
        return val.strftime('%Y-%m-%d')
    if isinstance(val, float):
        return f'{val:.2f}'
    return str(val)


def _write_data_sheet(
    workbook: xlsxwriter.Workbook,
    sheet_name: str,
    col_specs: list[tuple[str, str]],
    row_records: list[tuple[str | None, dict]],
    formats: dict,
    *,
    include_category_first: bool = False,
    append_exclusion_cols: bool = False,
) -> None:
    ws = workbook.add_worksheet(sheet_name)
    ws.freeze_panes(1, 0)

    headers: list[str] = []
    keys: list[str] = []
    if include_category_first:
        headers.append('扣罚分类')
        keys.append('__category__')
    for k, label in col_specs:
        headers.append(label)
        keys.append(k)
    if append_exclusion_cols:
        headers.extend(('是否剔除', '剔除原因'))
        keys.extend(('__exclude_flag__', '__exclude_reason__'))

    ws.set_row(0, 22)
    widths: dict[int, float] = {}
    for col_idx, label in enumerate(headers):
        ws.write(0, col_idx, label, formats['header'])
        widths[col_idx] = display_width(label)

    for row_idx, (category, raw_row) in enumerate(row_records, 1):
        base_vals = _row_values(raw_row)
        full_vals: list = []
        if include_category_first:
            full_vals.append(category or '')
        full_vals.extend(base_vals)
        if append_exclusion_cols:
            full_vals.extend(('', ''))

        sample_width = row_idx <= 500
        for col_idx, (key, val) in enumerate(zip(keys, full_vals)):
            if key in _DATETIME_KEYS:
                if isinstance(val, dt.datetime):
                    ws.write_datetime(row_idx, col_idx, val, formats['datetime'])
                else:
                    ws.write(row_idx, col_idx, '', formats['text'])
            elif key in _DATE_KEYS:
                if isinstance(val, dt.date):
                    ws.write_datetime(row_idx, col_idx, dt.datetime(val.year, val.month, val.day), formats['date'])
                else:
                    ws.write(row_idx, col_idx, '', formats['text'])
            elif key in _AMOUNT_KEYS:
                if isinstance(val, (int, float)):
                    ws.write_number(row_idx, col_idx, val, formats['amount'])
                else:
                    ws.write(row_idx, col_idx, val, formats['text'])
            elif key in _INT_KEYS or key in _NUMERIC_ID_KEYS:
                if isinstance(val, int) and not isinstance(val, bool):
                    ws.write_number(row_idx, col_idx, val, formats['int'])
                else:
                    ws.write_string(row_idx, col_idx, str(val or ''), formats['text_at'] if val else formats['text'])
            elif key in _LONG_TEXT_ID_KEYS:
                ws.write_string(row_idx, col_idx, str(val or ''), formats['text_at'])
            else:
                ws.write(row_idx, col_idx, '' if val is None else val, formats['text'])

            if sample_width and val not in (None, ''):
                w = display_width(_display_value_for_width(val))
                if w > widths.get(col_idx, 0.0):
                    widths[col_idx] = w

    if headers:
        ws.autofilter(0, 0, max(len(row_records), 1), len(headers) - 1)
    for col_idx, raw_w in widths.items():
        ws.set_column(col_idx, col_idx, clamp_width(raw_w))


def _write_exclusion_board_sheet(
    workbook: xlsxwriter.Workbook,
    category_sheets: list[tuple[str, list[dict]]],
) -> None:
    """在第 1 个子表写入带实时公式的「剔除看板」（沿用专送配色、边框与公式结构）。"""
    ws = workbook.add_worksheet('剔除看板')
    if not category_sheets:
        return

    site_col_idx = next(i for i, (k, _) in enumerate(COLUMNS) if k == 'siteName')
    flag_col_idx = len(COLUMNS)  # 紧接保留 19 列后的「是否剔除」列
    site_col_letter = _xlsx_col_letter(site_col_idx)
    flag_col_letter = _xlsx_col_letter(flag_col_idx)

    all_sites: set[str] = set()
    sheet_metas = []
    for sheet_name, rows in category_sheets:
        site_counts: Counter[str] = Counter()
        for r in rows:
            site = str(r.get('siteName') or '').strip()
            if site:
                all_sites.add(site)
                site_counts[site] += 1
        sheet_metas.append({
            'sheet_name': sheet_name,
            'label': sheet_name,
            'site_counts': site_counts,
            'total_rows': sum(site_counts.values()),
        })

    sites = sorted(all_sites)
    n = len(sheet_metas)

    base_font = {
        'font_name': '微软雅黑',
        'font_size': 10,
        'font_color': '#000000',
        'border': 1,
        'border_color': '#000000',
        'align': 'center',
        'valign': 'vcenter',
    }

    def _cell_fmt(bg=None, bold=False, num_format=None, left_med=False, right_med=False, top_med=False):
        props = {**base_font}
        if bg:
            props['bg_color'] = bg
        if bold:
            props['bold'] = True
        if num_format:
            props['num_format'] = num_format
        if left_med:
            props['left'] = 2
        if right_med:
            props['right'] = 2
        if top_med:
            props['top'] = 2
        return workbook.add_format(props)

    fmt_site_hdr = _cell_fmt(bg='#FFC000', bold=True, right_med=True)
    fmt_ratio_hdr = _cell_fmt(bg='#FFFF00', bold=True)
    fmt_total_hdr = _cell_fmt(bg='#5B9BD5', bold=True)
    fmt_excl_hdr = _cell_fmt(bg='#9BC2E6', bold=True)

    fmt_site_cell = _cell_fmt(right_med=True)
    fmt_pct = _cell_fmt(num_format='0.00%')
    fmt_pct_l = _cell_fmt(num_format='0.00%', left_med=True)
    fmt_pct_r = _cell_fmt(num_format='0.00%', right_med=True)
    fmt_pct_lr = _cell_fmt(num_format='0.00%', left_med=True, right_med=True)
    fmt_int = _cell_fmt(num_format='0')
    fmt_int_l = _cell_fmt(num_format='0', left_med=True)
    fmt_int_r = _cell_fmt(num_format='0', right_med=True)
    fmt_int_lr = _cell_fmt(num_format='0', left_med=True, right_med=True)

    fmt_sum_label = _cell_fmt(bg='#00B0F0', bold=True, right_med=True, top_med=True)
    fmt_sum_pct = _cell_fmt(bg='#00B0F0', bold=True, num_format='0.00%', top_med=True)
    fmt_sum_pct_l = _cell_fmt(bg='#00B0F0', bold=True, num_format='0.00%', left_med=True, top_med=True)
    fmt_sum_pct_r = _cell_fmt(bg='#00B0F0', bold=True, num_format='0.00%', right_med=True, top_med=True)
    fmt_sum_pct_lr = _cell_fmt(bg='#00B0F0', bold=True, num_format='0.00%', left_med=True, right_med=True, top_med=True)
    fmt_sum_int = _cell_fmt(bg='#00B0F0', bold=True, num_format='0', top_med=True)
    fmt_sum_int_l = _cell_fmt(bg='#00B0F0', bold=True, num_format='0', left_med=True, top_med=True)
    fmt_sum_int_r = _cell_fmt(bg='#00B0F0', bold=True, num_format='0', right_med=True, top_med=True)
    fmt_sum_int_lr = _cell_fmt(bg='#00B0F0', bold=True, num_format='0', left_med=True, right_med=True, top_med=True)

    def _pick_edge(i, normal, left, right, both):
        if n == 1:
            return both
        if i == 0:
            return left
        if i == n - 1:
            return right
        return normal

    ws.set_row(0, 22)
    ws.set_row(1, 20)
    ws.merge_range(0, 0, 1, 0, '站点名称', fmt_site_hdr)
    if n == 1:
        ws.write(0, 1, '剔除比例', _cell_fmt(bg='#FFFF00', bold=True, left_med=True, right_med=True))
        ws.write(0, 1 + n, '扣款总数量', _cell_fmt(bg='#5B9BD5', bold=True, left_med=True, right_med=True))
        ws.write(0, 1 + 2 * n, '剔除数量', _cell_fmt(bg='#9BC2E6', bold=True, left_med=True, right_med=True))
    else:
        ws.merge_range(0, 1, 0, n, '剔除比例', _cell_fmt(bg='#FFFF00', bold=True, left_med=True, right_med=True))
        ws.merge_range(0, 1 + n, 0, 2 * n, '扣款总数量', _cell_fmt(bg='#5B9BD5', bold=True, left_med=True, right_med=True))
        ws.merge_range(0, 1 + 2 * n, 0, 3 * n, '剔除数量', _cell_fmt(bg='#9BC2E6', bold=True, left_med=True, right_med=True))

    for i, meta in enumerate(sheet_metas):
        ws.write(1, 1 + i, meta['label'], _pick_edge(
            i, fmt_ratio_hdr,
            _cell_fmt(bg='#FFFF00', bold=True, left_med=True),
            _cell_fmt(bg='#FFFF00', bold=True, right_med=True),
            _cell_fmt(bg='#FFFF00', bold=True, left_med=True, right_med=True),
        ))
        ws.write(1, 1 + n + i, meta['label'], _pick_edge(
            i, fmt_total_hdr,
            _cell_fmt(bg='#5B9BD5', bold=True, left_med=True),
            _cell_fmt(bg='#5B9BD5', bold=True, right_med=True),
            _cell_fmt(bg='#5B9BD5', bold=True, left_med=True, right_med=True),
        ))
        ws.write(1, 1 + 2 * n + i, meta['label'], _pick_edge(
            i, fmt_excl_hdr,
            _cell_fmt(bg='#9BC2E6', bold=True, left_med=True),
            _cell_fmt(bg='#9BC2E6', bold=True, right_med=True),
            _cell_fmt(bg='#9BC2E6', bold=True, left_med=True, right_med=True),
        ))

    for r_offset, site in enumerate(sites):
        row_idx = 2 + r_offset
        excel_row = row_idx + 1
        ws.set_row(row_idx, 19)
        ws.write(row_idx, 0, site, fmt_site_cell)
        for i, meta in enumerate(sheet_metas):
            quoted_sheet = "'" + meta['sheet_name'].replace("'", "''") + "'"
            tot_col = _xlsx_col_letter(1 + n + i)
            exc_col = _xlsx_col_letter(1 + 2 * n + i)
            cached_tot = meta['site_counts'].get(site, 0)

            ws.write_formula(
                row_idx, 1 + i,
                f'=IFERROR({exc_col}{excel_row}/{tot_col}{excel_row},0)',
                _pick_edge(i, fmt_pct, fmt_pct_l, fmt_pct_r, fmt_pct_lr),
                0.0,
            )
            ws.write_formula(
                row_idx, 1 + n + i,
                f'=COUNTIF({quoted_sheet}!${site_col_letter}:${site_col_letter},$A{excel_row})',
                _pick_edge(i, fmt_int, fmt_int_l, fmt_int_r, fmt_int_lr),
                cached_tot,
            )
            ws.write_formula(
                row_idx, 1 + 2 * n + i,
                f'=COUNTIFS({quoted_sheet}!${site_col_letter}:${site_col_letter},$A{excel_row},'
                f'{quoted_sheet}!${flag_col_letter}:${flag_col_letter},"是")',
                _pick_edge(i, fmt_int, fmt_int_l, fmt_int_r, fmt_int_lr),
                0,
            )

    sum_row_idx = 2 + len(sites)
    sum_excel_row = sum_row_idx + 1
    ws.set_row(sum_row_idx, 21)
    ws.write(sum_row_idx, 0, '合计', fmt_sum_label)
    for i, meta in enumerate(sheet_metas):
        tot_col = _xlsx_col_letter(1 + n + i)
        exc_col = _xlsx_col_letter(1 + 2 * n + i)
        f_sp = _pick_edge(i, fmt_sum_pct, fmt_sum_pct_l, fmt_sum_pct_r, fmt_sum_pct_lr)
        f_si = _pick_edge(i, fmt_sum_int, fmt_sum_int_l, fmt_sum_int_r, fmt_sum_int_lr)
        if sites:
            last_data_excel_row = 2 + len(sites)
            ws.write_formula(sum_row_idx, 1 + i, f'=IFERROR({exc_col}{sum_excel_row}/{tot_col}{sum_excel_row},0)', f_sp, 0.0)
            ws.write_formula(sum_row_idx, 1 + n + i, f'=SUM({tot_col}3:{tot_col}{last_data_excel_row})', f_si, meta['total_rows'])
            ws.write_formula(sum_row_idx, 1 + 2 * n + i, f'=SUM({exc_col}3:{exc_col}{last_data_excel_row})', f_si, 0)
        else:
            ws.write(sum_row_idx, 1 + i, 0.0, f_sp)
            ws.write(sum_row_idx, 1 + n + i, 0, f_si)
            ws.write(sum_row_idx, 1 + 2 * n + i, 0, f_si)

    site_width = max([display_width('站点名称')] + [display_width(s) for s in sites]) + 4
    ws.set_column(0, 0, min(max(site_width, 26), 48))
    for i, meta in enumerate(sheet_metas):
        col_w = max(display_width(meta['label']) + 3, 10.5)
        ws.set_column(1 + i, 1 + i, col_w)
        ws.set_column(1 + n + i, 1 + n + i, col_w)
        ws.set_column(1 + 2 * n + i, 1 + 2 * n + i, col_w)
    ws.freeze_panes(2, 1)


def write_summary_workbook(classified_rows: list[tuple[str, dict]], target: Path) -> Path:
    """写出汇总工作簿（单子表「扣款明细汇总」，第 1 列新增「扣罚分类」+ 保留 19 列）。"""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.' + target.name + '.tmp')
    wb = xlsxwriter.Workbook(str(temporary), {'constant_memory': False})
    try:
        formats = _create_data_formats(wb)
        _write_data_sheet(
            wb,
            '扣款明细汇总',
            list(COLUMNS),
            classified_rows,
            formats,
            include_category_first=True,
            append_exclusion_cols=False,
        )
        wb.close()
        temporary.replace(target)
        return target
    finally:
        temporary.unlink(missing_ok=True)


def write_detail_workbook(classified_rows: list[tuple[str, dict]], target: Path) -> Path:
    """写出明细工作簿（第 1 子表「剔除看板」+ 固定 6 个分类子表 + 如有则追加「其他」子表）。"""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.' + target.name + '.tmp')

    grouped: dict[str, list[dict]] = {cat: [] for cat in CATEGORY_ORDER}
    other_rows: list[dict] = []
    for cat, raw_row in classified_rows:
        if cat in grouped:
            grouped[cat].append(raw_row)
        else:
            other_rows.append(raw_row)

    category_sheets: list[tuple[str, list[dict]]] = [(cat, grouped[cat]) for cat in CATEGORY_ORDER]
    if other_rows:
        category_sheets.append((OTHER_CATEGORY, other_rows))

    wb = xlsxwriter.Workbook(str(temporary), {'constant_memory': False})
    try:
        formats = _create_data_formats(wb)
        _write_exclusion_board_sheet(wb, category_sheets)
        for sheet_name, rows in category_sheets:
            _write_data_sheet(
                wb,
                sheet_name,
                list(COLUMNS),
                [(None, r) for r in rows],
                formats,
                include_category_first=False,
                append_exclusion_cols=True,
            )
        wb.close()
        temporary.replace(target)
        return target
    finally:
        temporary.unlink(missing_ok=True)


def write_penalty_workbooks(
    rows: list[dict],
    start_date: str,
    end_date: str,
    directory: str | Path,
    stamp: dt.date | dt.datetime | None = None,
) -> tuple[Path, Path, dict]:
    """基于已拉取的原始记录生成汇总与明细双工作簿，返回 (summary_path, detail_path, stats)。"""
    classified, stats = prepare_classified_rows(rows)
    summary_name, detail_name = build_output_filenames(start_date, end_date, stamp=stamp)
    out_dir = Path(directory)
    summary_path = write_summary_workbook(classified, out_dir / summary_name)
    detail_path = write_detail_workbook(classified, out_dir / detail_name)
    return summary_path, detail_path, stats


def generate_penalty_workbooks(
    start_date: str,
    end_date: str,
    directory: str | Path,
    log=lambda *_: None,
    cancelled=None,
    stamp: dt.date | dt.datetime | None = None,
) -> tuple[Path, Path]:
    """下载、分类并生成小象超市灯塔扣款明细汇总与明细双工作簿。"""
    session = xl._authenticated_session('扣罚明细', False, True)
    try:
        rows, _ = _fetch_all_rows(session, start_date, end_date, log, cancelled)
    finally:
        session.close()
    summary_path, detail_path, stats = write_penalty_workbooks(
        rows, start_date, end_date, directory, stamp=stamp
    )
    ordered_parts = [f"{cat} {stats['counts'].get(cat, 0)}" for cat in CATEGORY_ORDER]
    if stats['counts'].get(OTHER_CATEGORY, 0):
        ordered_parts.append(f"{OTHER_CATEGORY} {stats['counts'][OTHER_CATEGORY]}")
    log(
        f"[完成] 小象扣款明细（{start_date} 至 {end_date}）：原始 {stats['total_raw']} 条，"
        f"剔除合作商 {stats['excluded_partner']} 条，有效 {stats['valid_rows']} 条"
        f"（{'、'.join(ordered_parts)}），已生成 {summary_path.name} 与 {detail_path.name}"
    )
    return summary_path, detail_path


def generate_penalty_detail(
    start_date: str,
    end_date: str,
    directory: str | Path,
    log=lambda *_: None,
    cancelled=None,
) -> Path:
    """兼容旧单文件签名：返回明细工作簿路径（同时生成汇总工作簿）。"""
    _, detail_path = generate_penalty_workbooks(
        start_date, end_date, directory, log=log, cancelled=cancelled
    )
    return detail_path
