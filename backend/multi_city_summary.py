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
# 这 3 类已有独立的多城市专项汇总逻辑（在 download_jobs.py 进程池内生成），避免重复生成
SPECIALIZED_SUMMARY_DATASETS = frozenset({'payment_binding', 'abnormal_followup', 'rider_monthly'})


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


def build_dataset_city_summary(
    output_path: Path,
    dataset_label: str,
    city_files: list[tuple[str, Path]],
    cancelled=None,
) -> tuple[Path, int]:
    """将同一资料类型的多个城市 .xlsx 合并为一份独立汇总表。

    返回 (output_path, merged_row_count)。
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    book = Workbook(write_only=True)
    # 按 sheet 名称分组收集，保持第一次出现的顺序
    sheet_order: list[str] = []
    sheet_headers: dict[str, tuple] = {}
    sheet_widths: dict[str, dict[int, float]] = {}
    sheet_sample_counts: dict[str, int] = {}
    sheet_rows_written: dict[str, int] = {}
    sheet_part_index: dict[str, int] = {}
    sheet_active_ws: dict[str, object] = {}
    per_city_counts: list[tuple[str, str, int]] = []
    total_merged = 0

    def _open_sheet(key: str, header_values: list, part_idx: int):
        title = _safe_sheet_title(key if len(sheet_order) > 1 or key not in ('Sheet', 'Sheet1') else dataset_label, part_idx)
        ws = book.create_sheet(title=title)
        ws.freeze_panes = 'A2'
        widths = sheet_widths.setdefault(key, {})
        for col_idx, val in enumerate(header_values, start=1):
            w = display_width(val)
            if w > widths.get(col_idx, 0.0):
                widths[col_idx] = w
        for col_idx, raw in widths.items():
            ws.column_dimensions[get_column_letter(col_idx)].width = clamp_width(raw)
        ws.append([_make_cell(ws, val, is_header=True) for val in header_values])
        sheet_active_ws[key] = ws
        sheet_part_index[key] = part_idx
        sheet_rows_written[key] = 1
        return ws

    try:
        # 预扫第一批宽度以在 write_only 模式下设置列宽（列宽需在 append 前写入）
        pre_widths: dict[str, dict[int, float]] = {}
        for city, path in city_files:
            if cancelled is not None and cancelled.is_set():
                raise RuntimeError('多城市汇总已取消')
            src = load_workbook(path, read_only=True, data_only=False)
            try:
                for sheet in src.worksheets:
                    if sheet.sheet_state != 'visible':
                        continue
                    key = sheet.title
                    wmap = pre_widths.setdefault(key, {1: max(display_width('来源城市'), display_width(city))})
                    w = display_width(city)
                    if w > wmap[1]:
                        wmap[1] = w
                    for r_idx, row in enumerate(sheet.iter_rows(values_only=True)):
                        if r_idx >= 50:
                            break
                        if not any(v is not None for v in row):
                            continue
                        offset = 0 if (r_idx == 0 and row and row[0] == '来源城市') else 1
                        for c_idx, val in enumerate(row, start=1 + offset):
                            if val is not None:
                                cw = display_width(val)
                                if cw > wmap.get(c_idx, 0.0):
                                    wmap[c_idx] = cw
            finally:
                src.close()

        for key, wmap in pre_widths.items():
            sheet_widths[key] = wmap

        for city, path in city_files:
            if cancelled is not None and cancelled.is_set():
                raise RuntimeError('多城市汇总已取消')
            src = load_workbook(path, read_only=True, data_only=False)
            city_rows = 0
            try:
                for sheet in src.worksheets:
                    if sheet.sheet_state != 'visible':
                        continue
                    rows_iter = sheet.iter_rows(values_only=False)
                    header_cells = next(rows_iter, None)
                    if not header_cells:
                        continue
                    raw_header = tuple(c.value for c in header_cells)
                    if not any(v is not None for v in raw_header):
                        continue
                    has_source_col = bool(raw_header and raw_header[0] == '来源城市')
                    header_out = list(raw_header) if has_source_col else ['来源城市', *raw_header]
                    key = sheet.title
                    if key not in sheet_headers:
                        sheet_order.append(key)
                        sheet_headers[key] = tuple(header_out)
                        _open_sheet(key, header_out, 1)
                    elif tuple(header_out) != sheet_headers[key]:
                        # 字段不一致时另开独立 sheet，避免静默错列
                        alt_key = f'{key}_{city}'
                        if alt_key not in sheet_headers:
                            sheet_order.append(alt_key)
                            sheet_headers[alt_key] = tuple(header_out)
                            sheet_widths.setdefault(alt_key, dict(pre_widths.get(key, {})))
                            _open_sheet(alt_key, header_out, 1)
                        key = alt_key

                    for row in rows_iter:
                        if cancelled is not None and cancelled.is_set():
                            raise RuntimeError('多城市汇总已取消')
                        if not any(c.value is not None for c in row):
                            continue
                        if sheet_rows_written[key] >= MAX_EXCEL_ROWS:
                            _open_sheet(key, list(sheet_headers[key]), sheet_part_index[key] + 1)
                        ws = sheet_active_ws[key]
                        out_cells = []
                        if not has_source_col:
                            out_cells.append(_make_cell(ws, city, data_type='s'))
                        for c in row:
                            out_cells.append(_make_cell(ws, c.value, num_fmt=c.number_format, data_type=c.data_type))
                        ws.append(out_cells)
                        sheet_rows_written[key] += 1
                        city_rows += 1
                        total_merged += 1
            finally:
                src.close()
            per_city_counts.append((city, path.name, city_rows))

        # 附汇总说明页
        note = book.create_sheet(title='汇总说明')
        note.freeze_panes = 'A2'
        for col_idx, width in ((1, 16.0), (2, 42.0), (3, 14.0)):
            note.column_dimensions[get_column_letter(col_idx)].width = width
        note.append([_make_cell(note, h, is_header=True) for h in ('来源城市', '原始文件名', '合并行数')])
        for city, fname, cnt in per_city_counts:
            note.append([
                _make_cell(note, city, data_type='s'),
                _make_cell(note, fname, data_type='s'),
                _make_cell(note, cnt, data_type='n'),
            ])
        note.append([
            _make_cell(note, '合计', data_type='s'),
            _make_cell(note, f'共 {len(per_city_counts)} 个城市', data_type='s'),
            _make_cell(note, total_merged, data_type='n'),
        ])

        book.save(output_path)
        return output_path, total_merged
    finally:
        book.close()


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
