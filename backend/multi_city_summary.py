"""全平台按资料类型生成多城市汇总表（流式合并 + 统一排版）。"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.utils import get_column_letter

from excel_formatter import (
    CENTER_ALIGNMENT,
    DEFAULT_FONT,
    HEADER_FILL,
    HEADER_FONT,
    WIDTH_SAMPLE_ROWS,
    clamp_width,
    display_width,
)

MAX_EXCEL_ROWS = 1_048_575
NON_CITY_LABELS = frozenset({'', '全部城市', '多城市', '多城市汇总', '汇总'})
# 这类资料已有独立的多城市专项汇总逻辑，避免通用汇总二次触发冲突
SPECIALIZED_SUMMARY_DATASETS = frozenset({
    'payment_binding', 'abnormal_followup', 'rider_monthly',
    'rider_activity_detail', 'invitation_records', 'offline_referrals',
})


def _safe_sheet_title(base: str, index: int = 1) -> str:
    cleaned = ''.join('_' if ch in '[]:*?/\\' else ch for ch in str(base or '汇总'))
    cleaned = cleaned.strip() or '汇总'
    if index <= 1:
        return cleaned[:31]
    suffix = f'_{index}'
    return cleaned[:31 - len(suffix)] + suffix


def _make_cell(ws, value, *, is_header: bool = False, num_fmt: str | None = None, data_type: str | None = None):
    cell = WriteOnlyCell(ws, value=value)
    cell.font = HEADER_FONT if is_header else DEFAULT_FONT
    cell.alignment = CENTER_ALIGNMENT
    if is_header:
        cell.fill = HEADER_FILL
    if num_fmt and num_fmt != 'General':
        cell.number_format = num_fmt
    if data_type in ('s', 'n', 'b', 'd'):
        cell.data_type = data_type
    return cell


def _normalize_city(value) -> str:
    return str(value or '').strip().removesuffix('市')


def _read_city_sheets_fast(city: str, path: Path) -> list[tuple[str, list[list]]]:
    """Read visible sheets once via python_calamine (10x faster than double openpyxl), fallback to openpyxl."""
    try:
        from python_calamine import CalamineWorkbook
        cwb = CalamineWorkbook.from_path(str(path))
        sheets = []
        for idx, name in enumerate(cwb.sheet_names or ()):
            rows = cwb.get_sheet_by_index(idx).to_python()
            if rows:
                sheets.append((name, rows))
        return sheets
    except Exception:
        src = load_workbook(path, read_only=True, data_only=True)
        try:
            sheets = []
            for sheet in src.worksheets:
                if sheet.sheet_state != 'visible':
                    continue
                rows = [list(r) for r in sheet.iter_rows(values_only=True)]
                if rows:
                    sheets.append((sheet.title, rows))
            return sheets
        finally:
            src.close()


def _write_xlsxwriter_cell(ws, r_idx: int, c_idx: int, val, fmt, dt_fmt, date_fmt):
    import datetime as _dt
    import math as _math
    if val is None:
        ws.write_blank(r_idx, c_idx, None, fmt)
    elif isinstance(val, bool):
        ws.write_boolean(r_idx, c_idx, val, fmt)
    elif isinstance(val, (int, float)):
        if isinstance(val, float) and not _math.isfinite(val):
            ws.write_string(r_idx, c_idx, str(val), fmt)
        else:
            ws.write_number(r_idx, c_idx, val, fmt)
    elif isinstance(val, _dt.datetime):
        ws.write_datetime(r_idx, c_idx, val, dt_fmt)
    elif isinstance(val, _dt.date):
        ws.write_datetime(r_idx, c_idx, _dt.datetime(val.year, val.month, val.day), date_fmt)
    else:
        ws.write_string(r_idx, c_idx, str(val), fmt)


def build_dataset_city_summary(
    output_path: Path,
    dataset_label: str,
    city_files: list[tuple[str, Path]],
    cancelled=None,
) -> tuple[Path, int]:
    """将同一资料类型的多个城市 .xlsx 合并为一份独立汇总表（并发 calamine 单次读 + xlsxwriter 流式写）。

    返回 (output_path, merged_row_count)。
    """
    from concurrent.futures import ThreadPoolExecutor
    import xlsxwriter
    from excel_formatter import FONT_NAME, FONT_SIZE, HEADER_FILL_HEX

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # 并发单次读取所有城市工作簿，彻底消除 openpyxl 双次全表扫描瓶颈
    if len(city_files) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(city_files)), thread_name_prefix='city-sum-read') as pool:
            loaded_cities = list(pool.map(lambda item: (item[0], item[1], _read_city_sheets_fast(item[0], item[1])), city_files))
    else:
        loaded_cities = [(c, p, _read_city_sheets_fast(c, p)) for c, p in city_files]

    sheet_order: list[str] = []
    sheet_headers: dict[str, tuple] = {}
    sheet_rows_map: dict[str, list[list]] = {}
    sheet_widths: dict[str, dict[int, float]] = {}
    per_city_counts: list[tuple[str, str, int]] = []
    total_merged = 0

    for city, path, sheets in loaded_cities:
        if cancelled is not None and cancelled.is_set():
            raise RuntimeError('多城市汇总已取消')
        city_rows = 0
        for sheet_title, rows in sheets:
            header_raw = rows[0] if rows else None
            if not header_raw or not any(v is not None for v in header_raw):
                continue
            has_source_col = bool(header_raw and header_raw[0] == '来源城市')
            header_out = list(header_raw) if has_source_col else ['来源城市', *header_raw]
            key = sheet_title
            if key not in sheet_headers:
                sheet_order.append(key)
                sheet_headers[key] = tuple(header_out)
                sheet_rows_map[key] = []
                wmap = sheet_widths.setdefault(key, {})
                for c_idx, val in enumerate(header_out):
                    if val is not None:
                        wmap[c_idx] = max(wmap.get(c_idx, 0.0), display_width(val))
            elif tuple(header_out) != sheet_headers[key]:
                alt_key = f'{key}_{city}'
                if alt_key not in sheet_headers:
                    sheet_order.append(alt_key)
                    sheet_headers[alt_key] = tuple(header_out)
                    sheet_rows_map[alt_key] = []
                    wmap = sheet_widths.setdefault(alt_key, {})
                    for c_idx, val in enumerate(header_out):
                        if val is not None:
                            wmap[c_idx] = max(wmap.get(c_idx, 0.0), display_width(val))
                key = alt_key

            target_rows = sheet_rows_map[key]
            wmap = sheet_widths[key]
            sample_budget = max(0, WIDTH_SAMPLE_ROWS - len(target_rows))
            for r_offset, row in enumerate(rows[1:]):
                if cancelled is not None and (r_offset & 511 == 0) and cancelled.is_set():
                    raise RuntimeError('多城市汇总已取消')
                if not any(v is not None for v in row):
                    continue
                out_row = list(row) if has_source_col else [city, *row]
                if sample_budget > 0:
                    sample_budget -= 1
                    for c_idx, val in enumerate(out_row):
                        if val is not None:
                            cw = display_width(val)
                            if cw > wmap.get(c_idx, 0.0):
                                wmap[c_idx] = cw
                target_rows.append(out_row)
                city_rows += 1
                total_merged += 1
        per_city_counts.append((city, path.name, city_rows))

    book = xlsxwriter.Workbook(str(output_path), {
        'constant_memory': True,
        'strings_to_formulas': False,
        'strings_to_urls': False,
        'remove_timezone': True,
    })
    closed = False
    try:
        hdr_fmt = book.add_format({
            'font_name': FONT_NAME, 'font_size': FONT_SIZE, 'bold': False,
            'font_color': '#000000', 'align': 'center', 'valign': 'vcenter',
            'bg_color': '#' + HEADER_FILL_HEX,
        })
        data_fmt = book.add_format({
            'font_name': FONT_NAME, 'font_size': FONT_SIZE, 'bold': False,
            'font_color': '#000000', 'align': 'center', 'valign': 'vcenter',
        })
        dt_fmt = book.add_format({
            'font_name': FONT_NAME, 'font_size': FONT_SIZE, 'bold': False,
            'font_color': '#000000', 'align': 'center', 'valign': 'vcenter',
            'num_format': 'yyyy-mm-dd hh:mm:ss',
        })
        date_fmt = book.add_format({
            'font_name': FONT_NAME, 'font_size': FONT_SIZE, 'bold': False,
            'font_color': '#000000', 'align': 'center', 'valign': 'vcenter',
            'num_format': 'yyyy-mm-dd',
        })

        for key in sheet_order:
            header_out = list(sheet_headers[key])
            all_rows = sheet_rows_map[key]
            wmap = sheet_widths.get(key, {})
            chunks = [all_rows[i:i + MAX_EXCEL_ROWS] for i in range(0, len(all_rows), MAX_EXCEL_ROWS)] or [[]]
            for part_idx, chunk in enumerate(chunks, start=1):
                title = _safe_sheet_title(
                    key if len(sheet_order) > 1 or key not in ('Sheet', 'Sheet1') else dataset_label,
                    part_idx,
                )
                ws = book.add_worksheet(title)
                ws.freeze_panes(1, 0)
                for c_idx, raw in wmap.items():
                    ws.set_column(c_idx, c_idx, clamp_width(raw))
                for c_idx, val in enumerate(header_out):
                    _write_xlsxwriter_cell(ws, 0, c_idx, val, hdr_fmt, hdr_fmt, hdr_fmt)
                for r_idx, row in enumerate(chunk, start=1):
                    if cancelled is not None and (r_idx & 511 == 0) and cancelled.is_set():
                        raise RuntimeError('多城市汇总已取消')
                    for c_idx, val in enumerate(row):
                        _write_xlsxwriter_cell(ws, r_idx, c_idx, val, data_fmt, dt_fmt, date_fmt)

        # 附汇总说明页
        note = book.add_worksheet('汇总说明')
        note.freeze_panes(1, 0)
        for c_idx, width in ((0, 16.0), (1, 42.0), (2, 14.0)):
            note.set_column(c_idx, c_idx, width)
        for c_idx, h in enumerate(('来源城市', '原始文件名', '合并行数')):
            note.write_string(0, c_idx, h, hdr_fmt)
        for r_idx, (city, fname, cnt) in enumerate(per_city_counts, start=1):
            note.write_string(r_idx, 0, str(city), data_fmt)
            note.write_string(r_idx, 1, str(fname), data_fmt)
            note.write_number(r_idx, 2, cnt, data_fmt)
        sum_row = len(per_city_counts) + 1
        note.write_string(sum_row, 0, '合计', data_fmt)
        note.write_string(sum_row, 1, f'共 {len(per_city_counts)} 个城市', data_fmt)
        note.write_number(sum_row, 2, total_merged, data_fmt)

        book.close()
        closed = True
        return output_path, total_merged
    finally:
        if not closed:
            try:
                book.close()
            except Exception:
                pass


def collect_summary_groups(root: Path, published_files: list[dict]) -> dict[tuple[str, str], list[tuple[str, Path, dict]]]:
    """按 (dataset, artifact_role) 归组，返回拥有 >=2 个不同城市有效 .xlsx 的分组。"""
    groups: dict[tuple[str, str], list[tuple[str, Path, dict]]] = defaultdict(list)
    seen_city_per_group: dict[tuple[str, str], set[str]] = defaultdict(set)
    for entry in published_files:
        if entry.get('record_hidden'):
            continue
        role = str(entry.get('artifact_role') or '')
        if role == 'summary':
            continue
        dataset = str(entry.get('dataset') or '')
        if not dataset or dataset in SPECIALIZED_SUMMARY_DATASETS:
            continue
        city = _normalize_city(entry.get('city'))
        if city in NON_CITY_LABELS:
            continue
        rel = entry.get('relative_path')
        if not rel:
            continue
        path = (Path(root) / rel).resolve()
        if not path.is_file() or path.suffix.lower() != '.xlsx':
            continue
        key = (dataset, role)
        if city in seen_city_per_group[key]:
            continue
        seen_city_per_group[key].add(city)
        groups[key].append((city, path, entry))
    return {k: v for k, v in groups.items() if len(v) >= 2}
