"""多城市风神骑手月度UB账单汇总：统一合并到单个子表（第一列为城市），附汇总说明页。"""

import datetime as dt
import hashlib
import math
import os
import uuid
from pathlib import Path

import xlsxwriter
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from download_archive import archive_filename
from fengshen_activity_board import _display_width, _is_bonus_header, _safe_cell
from fengshen_activity_trace import (
    BILL_AMOUNT_COL_INDICES,
    BILL_AMOUNT_HEADER_FILL,
    MONTHLY_ACTIVITY_SHEETS,
)
from fengshen_bill import BillCollectionError
from fengshen_merchant_exports import INVITATION_NEW_HEADER_START_COL
from parttime_source import label, _locate_ub_sheet

SUMMARY_CITY = '多城市汇总'
SUMMARY_SHEET_TITLE = '骑手月度账单汇总'
SUMMARY_NOTE_SHEET_TITLE = '汇总说明'
CITY_HEADER = '城市'
MAX_EXCEL_ROWS = 1_048_575
UB_HEADER_STYLE = {'font_name': '微软雅黑', 'font_size': 10, 'font_color': '#000000',
                   'bg_color': '#FCE4D3', 'align': 'center', 'valign': 'vcenter'}
UB_DATA_STYLE = {'font_name': '微软雅黑', 'font_size': 10, 'font_color': '#000000',
                 'align': 'center', 'valign': 'vcenter'}
UB_ROW_HEIGHT = 16.5


def _source_path(root, info):
    path = (root / info['relative_path']).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise BillCollectionError('汇总来源文件归属无效')
    if info.get('sha256') is not None:
        with path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if (digest != info['sha256']
                or (info.get('bytes') is not None and path.stat().st_size != info['bytes'])):
            raise BillCollectionError('汇总来源文件完整性校验失败')
    return path


def _city_col_width(cities):
    max_w = 0.0
    for text in (CITY_HEADER, *cities):
        w = sum(2.1 if ord(ch) > 127 else 1.1 for ch in str(text or ''))
        if w > max_w:
            max_w = w
    return max(12.0, min(28.0, max_w + 4.0))


def _summary_sheet_title(part_index):
    if part_index <= 1:
        return SUMMARY_SHEET_TITLE
    return f'{SUMMARY_SHEET_TITLE}_{part_index}'


def _source_layout(path):
    workbook = load_workbook(path, data_only=False)
    try:
        sheet, header_row = _locate_ub_sheet(workbook)
        headers = [cell.value.strip() if isinstance(cell.value, str) else cell.value
                   for cell in sheet[header_row]]
        while headers and headers[-1] is None:
            headers.pop()
        widths = {}
        for index in range(1, len(headers) + 1):
            dimension = sheet.column_dimensions.get(get_column_letter(index))
            if dimension is not None and dimension.width is not None:
                widths[index] = dimension.width
        height = sheet.sheet_format.defaultRowHeight or UB_ROW_HEIGHT
        return headers, [label(value) for value in headers], widths, height, header_row
    finally:
        workbook.close()


def _source_rows(path, header_row, columns, expected_labels):
    workbook = load_workbook(path, read_only=True, data_only=False)
    try:
        sheet, located = _locate_ub_sheet(workbook)
        if located != header_row:
            raise BillCollectionError('汇总来源表头位置不一致')
        header = next(sheet.iter_rows(min_row=header_row, max_row=header_row, max_col=columns), ())
        if [label(cell.value) for cell in header] != expected_labels:
            raise BillCollectionError('多城市骑手月度账单表头不一致，未生成汇总')
        if sheet.max_column is not None and sheet.max_column > columns:
            raise BillCollectionError('汇总来源存在无表头的数据列')
        for row in sheet.iter_rows(min_row=header_row + 1, max_col=columns):
            yield row
    finally:
        workbook.close()


def _date_number_format(number_format, value):
    if number_format and number_format != 'General':
        return number_format
    return 'yyyy-mm-dd hh:mm:ss' if hasattr(value, 'hour') else 'yyyy-mm-dd'


def build_rider_monthly_summaries(root, config, files, items, cancelled, report=None):
    if 'rider_monthly' not in config.get('datasets', ()) or len(config.get('cities', ())) < 2:
        return []
    report = report or (lambda _message: None)
    root = Path(root).resolve()
    wanted = [value for value in items if value.get('dataset') == 'rider_monthly']
    city_order = {city: index for index, city in enumerate(config['cities'])}
    results = []
    for month in sorted({value['start'][:7] for value in wanted}):
        if cancelled.is_set():
            return results
        selected = [value for value in wanted if value['start'][:7] == month]
        successful = {value['city'] for value in selected if value.get('status') == 'success'}
        by_city = {}
        for info in files:
            if (info.get('dataset') == 'rider_monthly' and info.get('artifact_role') != 'summary'
                    and info.get('start', '')[:7] == month and info.get('city') in successful):
                by_city.setdefault(info['city'], info)
        sources = sorted(by_city.values(),
                         key=lambda value: (city_order.get(value['city'], len(city_order)), value['city']))
        if not sources:
            continue
        if len(sources) != len(successful) or {value['city'] for value in sources} != successful:
            raise BillCollectionError('多城市骑手月度账单的成功城市成品不完整')
        if len(sources) < 2:
            continue
        first, last = selected[0]['start'], selected[0]['end']
        if any(value['start'] != first or value['end'] != last for value in selected):
            raise BillCollectionError('同月各城市骑手月度账单周期不一致，未生成汇总')
        source_paths = [(value['city'], _source_path(root, value)) for value in sources]
        headers, header_labels, widths, row_height, header_row = _source_layout(source_paths[0][1])
        if not headers:
            raise BillCollectionError('汇总来源缺少表头')
        name = archive_filename(SUMMARY_CITY, 'rider_monthly', first, last, suffix='.xlsx',
                                stamp=config.get('archive_created_at'))
        target = root / name
        if target.exists():
            raise BillCollectionError('汇总文件已存在，未覆盖')
        temporary = root / ('.汇总临时_' + uuid.uuid4().hex + '.xlsx')
        book = xlsxwriter.Workbook(str(temporary), {'constant_memory': True,
                                                    'strings_to_formulas': False,
                                                    'strings_to_urls': False})
        closed = False
        try:
            header_format = book.add_format(UB_HEADER_STYLE)
            base_format = book.add_format(UB_DATA_STYLE)
            number_formats = {}

            def number_format(value):
                key = '' if value in (None, '', 'General') else value
                if key not in number_formats:
                    style = dict(UB_DATA_STYLE)
                    if key:
                        style['num_format'] = key
                    number_formats[key] = book.add_format(style)
                return number_formats[key]

            city_width = _city_col_width([city for city, _ in source_paths])
            part_index = 1
            row_number = 0
            sheet = None

            def open_summary_sheet(part):
                ws = book.add_worksheet(_summary_sheet_title(part))
                ws.set_column(0, 0, city_width)
                for index, width in widths.items():
                    # 第一列为新增的「城市」列，原列整体右移 1 列；xlsxwriter 按字体度量额外加约 5/7 字符内边距。
                    ws.set_column(index, index, max(1.0, width - 5 / 7))
                ws.set_default_row(row_height)
                ws.freeze_panes(1, 0)
                ws.write_string(0, 0, CITY_HEADER, header_format)
                for column, value in enumerate(headers, start=1):
                    if value is not None:
                        ws.write_string(0, column, str(value), header_format)
                return ws

            sheet = open_summary_sheet(part_index)
            per_city_counts = []
            total_rows = 0

            for position, (city, path) in enumerate(source_paths, 1):
                if cancelled.is_set():
                    raise BillCollectionError('下载任务已取消，未生成汇总')
                report(f'[汇总] 正在合并 {city}（{position}/{len(source_paths)}）')
                used_header_row = header_row
                city_rows = 0
                for row in _source_rows(path, used_header_row, len(headers), header_labels):
                    if not any(cell.value is not None for cell in row):
                        continue
                    if row_number >= MAX_EXCEL_ROWS:
                        part_index += 1
                        sheet = open_summary_sheet(part_index)
                        row_number = 0
                    row_number += 1
                    sheet.write_string(row_number, 0, str(city), base_format)
                    for column, cell in enumerate(row, start=1):
                        value = cell.value
                        if value is None:
                            continue
                        style = base_format
                        if isinstance(value, (dt.datetime, dt.date, dt.time, dt.timedelta)):
                            sheet.write_datetime(row_number, column, value,
                                                 number_format(_date_number_format(cell.number_format, value)))
                            continue
                        if isinstance(value, bool):
                            sheet.write_boolean(row_number, column, value, style)
                        elif isinstance(value, (int, float)):
                            if not math.isfinite(value):
                                sheet.write_string(row_number, column, str(value), style)
                            else:
                                sheet.write_number(row_number, column, value,
                                                   number_format(cell.number_format))
                        elif cell.data_type == 'f' and str(value).startswith('='):
                            sheet.write_formula(row_number, column, value, style)
                        else:
                            sheet.write_string(row_number, column, str(value), style)
                    city_rows += 1
                    total_rows += 1
                per_city_counts.append((city, path.name, city_rows))

            # Merge any present native activity sheets (`邀请记录`, `短线活动明细`, `长线活动明细`) across cities
            act_hdr_base = book.add_format({
                'font_name': '微软雅黑', 'font_size': 10, 'font_color': '#000000',
                'bg_color': '#FCE6D5', 'align': 'center', 'valign': 'vcenter',
                'text_wrap': True, 'border': 1, 'border_color': '#D9D9D9',
            })
            act_hdr_hi = book.add_format({
                'font_name': '微软雅黑', 'font_size': 10, 'font_color': '#000000',
                'bg_color': '#FFFF00', 'align': 'center', 'valign': 'vcenter',
                'text_wrap': True, 'border': 1, 'border_color': '#D9D9D9',
            })
            act_hdr_bill = book.add_format({
                'font_name': '微软雅黑', 'font_size': 10, 'font_color': '#000000',
                'bg_color': '#' + BILL_AMOUNT_HEADER_FILL, 'align': 'center', 'valign': 'vcenter',
                'text_wrap': True, 'border': 1, 'border_color': '#D9D9D9',
            })
            act_data_fmt = book.add_format({
                'font_name': '微软雅黑', 'font_size': 10, 'font_color': '#000000',
                'align': 'center', 'valign': 'vcenter',
                'text_wrap': True, 'border': 1, 'border_color': '#D9D9D9',
            })
            for sheet_name in MONTHLY_ACTIVITY_SHEETS:
                merged_hdr = None
                merged_rows = []
                for _city, path in source_paths:
                    wb_a = load_workbook(path, read_only=True, data_only=True)
                    try:
                        if sheet_name in wb_a.sheetnames:
                            ws_a = wb_a[sheet_name]
                            it_a = ws_a.iter_rows(values_only=True)
                            hdr_a = next(it_a, None)
                            if not hdr_a:
                                continue
                            hdr_list = [str(v or '').strip() for v in hdr_a]
                            if merged_hdr is None:
                                merged_hdr = hdr_list
                            elif merged_hdr != hdr_list:
                                continue
                            for r_a in it_a:
                                vals_a = list(r_a)
                                if any(v not in (None, '') for v in vals_a):
                                    merged_rows.append(vals_a)
                    finally:
                        wb_a.close()
                if merged_hdr and merged_rows:
                    ws_out = book.add_worksheet(sheet_name)
                    ws_out.set_default_row(20)
                    ws_out.set_row(0, 30)
                    ws_out.freeze_panes(1, 0)
                    bill_cols = set()
                    if sheet_name == '邀请记录':
                        bill_cols = set(BILL_AMOUNT_COL_INDICES) if len(merged_hdr) >= max(BILL_AMOUNT_COL_INDICES) else set()
                        hi_cols = set()
                    elif sheet_name == '未匹配活动收入':
                        hi_cols = {6, 7}
                    else:
                        hi_cols = {idx for idx, h in enumerate(merged_hdr, start=1) if _is_bonus_header(h) or h == '备注'}
                    widths = [_display_width(h) for h in merged_hdr]
                    for r_vals in merged_rows[:500]:
                        for col_idx in range(len(merged_hdr)):
                            raw_val = r_vals[col_idx] if col_idx < len(r_vals) else ''
                            w = _display_width(_safe_cell(raw_val))
                            if w > widths[col_idx]:
                                widths[col_idx] = w
                    for col_idx, title in enumerate(merged_hdr):
                        c1 = col_idx + 1
                        is_compact = (c1 in bill_cols or c1 in hi_cols) and title not in ('达标备注', '备注', '说明')
                        cap = 20 if is_compact else 54
                        col_w = min(cap, max(10, int(widths[col_idx] * 1.1) + 3))
                        ws_out.set_column(col_idx, col_idx, col_w)
                        fmt = act_hdr_bill if c1 in bill_cols else (act_hdr_hi if c1 in hi_cols else act_hdr_base)
                        ws_out.write_string(0, col_idx, title, fmt)
                    for r_idx, r_vals in enumerate(merged_rows, start=1):
                        for col_idx in range(len(merged_hdr)):
                            raw_val = r_vals[col_idx] if col_idx < len(r_vals) else ''
                            val = _safe_cell(raw_val)
                            if isinstance(val, (int, float)) and not isinstance(val, bool):
                                ws_out.write_number(r_idx, col_idx, val, act_data_fmt)
                            else:
                                ws_out.write_string(r_idx, col_idx, str(val), act_data_fmt)
                    ws_out.autofilter(0, 0, len(merged_rows), len(merged_hdr) - 1)

            note = book.add_worksheet(SUMMARY_NOTE_SHEET_TITLE)
            note.set_column(0, 0, 16)
            note.set_column(1, 1, 42)
            note.set_column(2, 2, 14)
            note.set_default_row(UB_ROW_HEIGHT)
            note.freeze_panes(1, 0)
            for col_idx, title in enumerate((CITY_HEADER, '原始文件名', '合并行数')):
                note.write_string(0, col_idx, title, header_format)
            int_format = number_format('0')
            for idx, (city, fname, cnt) in enumerate(per_city_counts, start=1):
                note.write_string(idx, 0, str(city), base_format)
                note.write_string(idx, 1, str(fname), base_format)
                note.write_number(idx, 2, cnt, int_format)
            total_row_idx = len(per_city_counts) + 1
            note.write_string(total_row_idx, 0, '合计', base_format)
            note.write_string(total_row_idx, 1, f'共 {len(per_city_counts)} 个城市', base_format)
            note.write_number(total_row_idx, 2, total_rows, int_format)

            book.close()
            closed = True
            os.replace(temporary, target)
        except Exception:
            if not closed:
                book.close()
            temporary.unlink(missing_ok=True)
            raise
        results.append({'city': SUMMARY_CITY, 'dataset': 'rider_monthly', 'artifact_role': 'summary',
                        'start': first, 'end': last, 'name': target.name, 'relative_path': target.name,
                        'bytes': target.stat().st_size,
                        'sha256': hashlib.sha256(target.read_bytes()).hexdigest()})
        report(f'[汇总] 多城市骑手月度账单已生成：{target.name}')
    return results
