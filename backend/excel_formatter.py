"""全平台统一 Excel 排版：微软雅黑 10 号、居中对齐、自适应列宽、冻结首行、表头底色 RGB(248,203,173)。"""
from __future__ import annotations

import csv
import os
from pathlib import Path
import tempfile
import unicodedata

from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
import zipfile

from excel_styles import prepared_write_only_rows, style_applier

FONT_NAME = '微软雅黑'
FONT_SIZE = 10
HEADER_FILL_HEX = 'F8CBAD'  # RGB(248, 203, 173)
HEADER_FILL_ARGB = 'FFF8CBAD'
MIN_COL_WIDTH = 10.0
MAX_COL_WIDTH = 48.0
WIDTH_SAMPLE_ROWS = 500
STREAM_THRESHOLD_BYTES = 256 * 1024  # 256 KB 以上优先走 calamine + write_only 流式写盘

DEFAULT_FONT = Font(name=FONT_NAME, size=FONT_SIZE, bold=False, color='FF000000')
HEADER_FONT = Font(name=FONT_NAME, size=FONT_SIZE, bold=False, color='FF000000')
CENTER_ALIGNMENT = Alignment(horizontal='center', vertical='center')
HEADER_FILL = PatternFill(fill_type='solid', start_color=HEADER_FILL_ARGB, end_color=HEADER_FILL_ARGB)


def display_width(value) -> float:
    """估算单元格显示宽度（中文/全角按 2 格，ASCII 按 1 格）。"""
    if value is None:
        return 0.0
    text = str(value)
    if not text:
        return 0.0
    best = 0.0
    for line in text.splitlines():
        width = 0.0
        for ch in line:
            width += 2.0 if unicodedata.east_asian_width(ch) in ('F', 'W') else 1.0
        if width > best:
            best = width
    return best


def clamp_width(raw: float) -> float:
    return round(max(MIN_COL_WIDTH, min(MAX_COL_WIDTH, raw + 4.0)), 1)


def _apply_column_widths(ws, widths: dict[int, float]) -> None:
    for col_idx, raw in widths.items():
        ws.column_dimensions[get_column_letter(col_idx)].width = clamp_width(raw)


def _format_standard_xlsx(path: Path) -> None:
    wb = load_workbook(path)
    tmp_path = None
    try:
        for ws in wb.worksheets:
            if ws.sheet_state != 'visible':
                continue
            max_row = ws.max_row or 0
            max_col = ws.max_column or 0
            if max_row < 1 or max_col < 1:
                continue
            widths: dict[int, float] = {}
            for row_idx, row in enumerate(ws.iter_rows(min_row=1, max_row=max_row, min_col=1, max_col=max_col), start=1):
                is_header = row_idx == 1
                sample_width = row_idx <= WIDTH_SAMPLE_ROWS
                for col_idx, cell in enumerate(row, start=1):
                    cell.font = HEADER_FONT if is_header else DEFAULT_FONT
                    cell.alignment = CENTER_ALIGNMENT
                    if is_header:
                        cell.fill = HEADER_FILL
                    if sample_width and cell.value is not None:
                        w = display_width(cell.value)
                        if w > widths.get(col_idx, 0.0):
                            widths[col_idx] = w
            _apply_column_widths(ws, widths)
            ws.freeze_panes = 'A2'
        handle, tmp_name = tempfile.mkstemp(prefix='.fmt_', suffix='.xlsx', dir=path.parent)
        os.close(handle)
        tmp_path = Path(tmp_name)
        wb.save(tmp_path)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    finally:
        wb.close()
    # Windows 上必须先关闭源工作簿句柄，再原子替换目标文件，避免 WinError 5
    try:
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _xlsx_has_formula_or_merge(path: Path) -> bool:
    """快速扫描 xlsx 内的 worksheet XML 是否含公式或合并单元格，含则回退标准 openpyxl 路径。"""
    try:
        with zipfile.ZipFile(path, 'r') as zf:
            for name in zf.namelist():
                if name.startswith('xl/worksheets/sheet') and name.endswith('.xml'):
                    data = zf.read(name)
                    if b'<f' in data or b'<mergeCells' in data:
                        return True
        return False
    except Exception:
        return True


def _format_calamine_streaming_xlsx(path: Path, cancelled=None) -> bool:
    """使用 python-calamine 读取 + xlsxwriter constant_memory 极速流式排版；不适用时返回 False 回退。"""
    import datetime as _dt
    import math as _math
    try:
        from python_calamine import CalamineWorkbook
        import xlsxwriter
    except Exception:
        return False
    if _xlsx_has_formula_or_merge(path):
        return False

    cwb = CalamineWorkbook.from_path(str(path))
    try:
        sheet_names = list(cwb.sheet_names or [])
        if not sheet_names:
            return False

        handle, tmp_name = tempfile.mkstemp(prefix='.fmt_', suffix='.xlsx', dir=path.parent)
        os.close(handle)
        tmp_path = Path(tmp_name)
        dst = xlsxwriter.Workbook(str(tmp_path), {
            'constant_memory': True,
            'strings_to_formulas': False,
            'strings_to_urls': False,
            'remove_timezone': True,
        })
        closed = False
        try:
            hdr_fmt = dst.add_format({
                'font_name': FONT_NAME, 'font_size': FONT_SIZE, 'bold': False,
                'font_color': '#000000', 'align': 'center', 'valign': 'vcenter',
                'bg_color': '#' + HEADER_FILL_HEX,
            })
            data_fmt = dst.add_format({
                'font_name': FONT_NAME, 'font_size': FONT_SIZE, 'bold': False,
                'font_color': '#000000', 'align': 'center', 'valign': 'vcenter',
            })
            dt_fmt = dst.add_format({
                'font_name': FONT_NAME, 'font_size': FONT_SIZE, 'bold': False,
                'font_color': '#000000', 'align': 'center', 'valign': 'vcenter',
                'num_format': 'yyyy-mm-dd hh:mm:ss',
            })
            date_fmt = dst.add_format({
                'font_name': FONT_NAME, 'font_size': FONT_SIZE, 'bold': False,
                'font_color': '#000000', 'align': 'center', 'valign': 'vcenter',
                'num_format': 'yyyy-mm-dd',
            })
            for s_idx, s_name in enumerate(sheet_names):
                if cancelled is not None:
                    cancelled()
                raw_rows = cwb.get_sheet_by_index(s_idx).to_python()
                ws = dst.add_worksheet(s_name)
                ws.freeze_panes(1, 0)
                widths: dict[int, float] = {}
                for row in raw_rows[:WIDTH_SAMPLE_ROWS]:
                    for col_idx, val in enumerate(row):
                        if val is not None and val != '':
                            w = display_width(val)
                            if w > widths.get(col_idx, 0.0):
                                widths[col_idx] = w
                for col_idx, raw in widths.items():
                    ws.set_column(col_idx, col_idx, clamp_width(raw))
                for r_idx, row in enumerate(raw_rows):
                    if cancelled is not None and r_idx % 512 == 0:
                        cancelled()
                    is_hdr = r_idx == 0
                    fmt = hdr_fmt if is_hdr else data_fmt
                    for c_idx, val in enumerate(row):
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
                            ws.write_datetime(r_idx, c_idx, val, hdr_fmt if is_hdr else dt_fmt)
                        elif isinstance(val, _dt.date):
                            ws.write_datetime(r_idx, c_idx, _dt.datetime(val.year, val.month, val.day),
                                              hdr_fmt if is_hdr else date_fmt)
                        else:
                            ws.write_string(r_idx, c_idx, str(val), fmt)
            if cancelled is not None:
                cancelled()
            dst.close()
            closed = True
        except BaseException:
            if not closed:
                try:
                    dst.close()
                except Exception:
                    pass
            tmp_path.unlink(missing_ok=True)
            raise
    finally:
        # Windows requires closing Calamine's file handle BEFORE os.replace(tmp_path, path).
        close_fn = getattr(cwb, 'close', None)
        if callable(close_fn):
            close_fn()
        del cwb
    try:
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return True


def _format_streaming_xlsx(path: Path, cancelled=None) -> None:
    if _format_calamine_streaming_xlsx(path, cancelled=cancelled):
        return
    src = load_workbook(path, read_only=True, data_only=False)
    dst = Workbook(write_only=True)
    tmp_path = None
    has_sheets = False
    try:
        for sheet in src.worksheets:
            if cancelled is not None:
                cancelled()
            if sheet.sheet_state != 'visible':
                continue
            rows_iter = sheet.iter_rows(values_only=False)
            first_batch = []
            widths: dict[int, float] = {}
            for row in rows_iter:
                if cancelled is not None and len(first_batch) % 256 == 0:
                    cancelled()
                vals = [(c.value, c.number_format, c.data_type) for c in row]
                for col_idx, (val, _, _) in enumerate(vals, start=1):
                    if val is not None:
                        w = display_width(val)
                        if w > widths.get(col_idx, 0.0):
                            widths[col_idx] = w
                first_batch.append(vals)
                if len(first_batch) >= WIDTH_SAMPLE_ROWS:
                    break
            ws = dst.create_sheet(title=sheet.title)
            ws.freeze_panes = 'A2'
            _apply_column_widths(ws, widths)

            def _emit(row_items, is_header: bool) -> None:
                out = []
                for val, num_fmt, dtype in row_items:
                    cell = WriteOnlyCell(ws, value=val)
                    cell.font = HEADER_FONT if is_header else DEFAULT_FONT
                    cell.alignment = CENTER_ALIGNMENT
                    if is_header:
                        cell.fill = HEADER_FILL
                    if num_fmt and num_fmt != 'General':
                        cell.number_format = num_fmt
                    if dtype in ('s', 'n', 'b', 'd'):
                        cell.data_type = dtype
                    out.append(cell)
                ws.append(out)

            for idx, vals in enumerate(first_batch):
                if cancelled is not None and idx % 256 == 0:
                    cancelled()
                _emit(vals, is_header=(idx == 0))
            for idx, row in enumerate(rows_iter):
                if cancelled is not None and idx % 256 == 0:
                    cancelled()
                _emit([(c.value, c.number_format, c.data_type) for c in row], is_header=False)
        has_sheets = bool(dst.worksheets)
        if has_sheets:
            if cancelled is not None:
                cancelled()
            handle, tmp_name = tempfile.mkstemp(prefix='.fmt_', suffix='.xlsx', dir=path.parent)
            os.close(handle)
            tmp_path = Path(tmp_name)
            dst.save(tmp_path)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    finally:
        src.close()
        dst.close()
    if has_sheets and tmp_path is not None:
        # Windows 上必须等 src.close() 释放只读 zip 句柄后再原子替换目标文件
        try:
            os.replace(tmp_path, path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise


def _convert_csv_to_xlsx(src_path: Path, dst_path: Path) -> Path:
    dst = Workbook(write_only=True)
    try:
        ws = dst.create_sheet(title='数据')
        ws.freeze_panes = 'A2'
        text_encoding = 'utf-8-sig'
        raw = src_path.read_bytes()
        for enc in ('utf-8-sig', 'utf-8', 'gb18030'):
            try:
                raw.decode(enc)
                text_encoding = enc
                break
            except UnicodeDecodeError:
                continue
        with src_path.open('r', encoding=text_encoding, newline='', errors='replace') as stream:
            reader = csv.reader(stream)
            sample_rows = []
            widths: dict[int, float] = {}
            for row in reader:
                if len(sample_rows) < WIDTH_SAMPLE_ROWS:
                    for col_idx, val in enumerate(row, start=1):
                        w = display_width(val)
                        if w > widths.get(col_idx, 0.0):
                            widths[col_idx] = w
                    sample_rows.append(row)
                else:
                    break
            _apply_column_widths(ws, widths)
            for idx, row in enumerate(sample_rows):
                cells = []
                for val in row:
                    cell = WriteOnlyCell(ws, value=val)
                    cell.font = HEADER_FONT if idx == 0 else DEFAULT_FONT
                    cell.alignment = CENTER_ALIGNMENT
                    if idx == 0:
                        cell.fill = HEADER_FILL
                    cells.append(cell)
                ws.append(cells)
            for row in reader:
                cells = []
                for val in row:
                    cell = WriteOnlyCell(ws, value=val)
                    cell.font = DEFAULT_FONT
                    cell.alignment = CENTER_ALIGNMENT
                    cells.append(cell)
                ws.append(cells)
        dst.save(dst_path)
        return dst_path
    finally:
        dst.close()


def format_workbook(path: Path | str, *, log=None, cancelled=None) -> Path:
    """对 .xlsx 文件套用全平台统一排版。失败时静默保留原文件不阻断发布；取消异常原样上抛。"""
    target = Path(path)
    if not target.is_file():
        return target
    suffix = target.suffix.lower()
    if suffix != '.xlsx':
        return target
    try:
        if cancelled is not None:
            cancelled()
        size = target.stat().st_size
        if size == 0:
            return target
        if size >= STREAM_THRESHOLD_BYTES:
            _format_streaming_xlsx(target, cancelled=cancelled)
        else:
            _format_standard_xlsx(target)
    except Exception as exc:
        if exc.__class__.__name__ == 'DownloadCancelled':
            raise
        if log:
            log(f'[排版] {target.name} 统一排版跳过（保留原文件）：{exc}')
    return target
