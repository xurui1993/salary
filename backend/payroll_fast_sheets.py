"""Fast streaming OOXML worksheet writer and calamine sheet reader for payroll."""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
import datetime as dt
import html
import math
import multiprocessing
import os
import re
import shutil
import struct
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path

import pandas as pd
from openpyxl.utils import get_column_letter
from openpyxl.utils.datetime import to_excel

from payroll_performance import current_session, timed
from workbook_policy import compression

_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_DIMENSION_RE = re.compile(rb'<dimension\s+ref="[^"]*"\s*/>')
_SHEET_DATA_RE = re.compile(rb"<sheetData\s*/>|<sheetData>(.*?)</sheetData>", re.DOTALL)
_ROW1_RE = re.compile(rb"(<row\b[^>]*\br=\"1\"[^>]*>.*?</row>)", re.DOTALL)
_CELL_STYLE_RE_CACHE: dict[bytes, re.Pattern[bytes]] = {}
PARALLEL_STAGE_MIN_ROWS = 80000


def process_pool_allowed() -> bool:
    """核算引擎运行在守护子进程内，守护进程禁止再创建子进程。"""
    try:
        return not multiprocessing.current_process().daemon
    except Exception:
        return False


def boost_worker_process_performance() -> None:
    """在 Windows 下关闭后台计算/解析子进程的 EcoQoS 效率核降频并设为 ABOVE_NORMAL 优先级。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.SetProcessInformation.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ]
        kernel32.SetProcessInformation.restype = wintypes.BOOL
        kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.SetPriorityClass.restype = wintypes.BOOL

        handle = kernel32.GetCurrentProcess()

        class _ProcessPowerThrottlingState(ctypes.Structure):
            _fields_ = [
                ("Version", ctypes.c_uint32),
                ("ControlMask", ctypes.c_uint32),
                ("StateMask", ctypes.c_uint32),
            ]

        state = _ProcessPowerThrottlingState(Version=1, ControlMask=0x1, StateMask=0)
        kernel32.SetProcessInformation(handle, 4, ctypes.byref(state), ctypes.sizeof(state))
        kernel32.SetPriorityClass(handle, 0x00008000)  # ABOVE_NORMAL_PRIORITY_CLASS
    except Exception:
        pass


class FastSheetFallback(Exception):
    """Raised when a workbook contains cells requiring the openpyxl reader."""


def _clean_cell_to_str(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return ""
        if not math.isfinite(value) or abs(value) >= 1e15:
            raise FastSheetFallback("large float requires openpyxl reader")
        return format(value, ".0f") if value == int(value) else str(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return str(value).strip(' ="\t\r\n')
    text = str(value)
    if text.startswith("="):
        # Formula cells in non-CSV Excel files fall back if actual formula evaluation/text matters
        cleaned = text.strip(' ="\t\r\n')
        return cleaned
    return text.strip(' ="\t\r\n')


def fast_read_excel_str_df(
    file_path: str | Path,
    *,
    sheet_name: str | int | None = None,
    prefer_sheet_keywords: tuple[str, ...] = (),
    header_probe_keyword: str = "",
) -> tuple[pd.DataFrame, str]:
    """Read an .xlsx sheet via python_calamine directly into string DataFrame.

    Matches `read_excel(..., dtype=object)` followed by `_safe_str_apply` per column,
    avoiding openpyxl DOM construction on 50k-200k row binding/price/problem workbooks.
    """
    from python_calamine import CalamineWorkbook

    path = Path(file_path)
    session = current_session()
    checksum = session.fingerprint(path) if session is not None else ""

    with timed("read_excel_seconds", "读取核算资料：" + path.name):
        wb = CalamineWorkbook.from_path(str(path))
        try:
            names = list(wb.sheet_names)
            if not names:
                return pd.DataFrame(), ""

            chosen = ""
            if isinstance(sheet_name, str):
                chosen = sheet_name if sheet_name in names else names[0]
            elif isinstance(sheet_name, int):
                chosen = names[sheet_name] if 0 <= sheet_name < len(names) else names[0]
            else:
                for name in names:
                    if any(kw in name for kw in prefer_sheet_keywords):
                        chosen = name
                        break
                if not chosen and header_probe_keyword:
                    for name in names:
                        preview = wb.get_sheet_by_name(name).to_python(skip_empty_area=False)[:5]
                        if preview and any(header_probe_keyword in str(c or "") for c in preview[0]):
                            chosen = name
                            break
                if not chosen:
                    chosen = names[0]

            raw_rows = wb.get_sheet_by_name(chosen).to_python(skip_empty_area=False)
        finally:
            close_fn = getattr(wb, "close", None)
            if callable(close_fn):
                close_fn()

        if session is not None and session.fingerprint(path) != checksum:
            raise ValueError("核算资料在读取期间发生变化，已停止")
        if session is not None:
            session.misses += 1

        if not raw_rows:
            return pd.DataFrame(), chosen

        raw_headers = raw_rows[0]
        ncols = len(raw_headers)
        headers = [f"Unnamed: {idx}" if h is None or str(h) == "" else str(h) for idx, h in enumerate(raw_headers)]
        seen_cols: dict[str, int] = {}
        dedup_headers: list[str] = []
        for h in headers:
            if h in seen_cols:
                seen_cols[h] += 1
                dedup_headers.append(f"{h}.{seen_cols[h]}")
            else:
                seen_cols[h] = 0
                dedup_headers.append(h)

        # Drop trailing completely empty rows that Excel sometimes leaves in used range
        end_idx = len(raw_rows)
        while end_idx > 1:
            tail = raw_rows[end_idx - 1]
            if any(v is not None and v != "" for v in tail):
                break
            end_idx -= 1

        cleaned_rows: list[tuple[str, ...]] = []
        str_cache: dict[object, str] = {}
        for row in raw_rows[1:end_idx]:
            if not row:
                cleaned_rows.append(("",) * ncols)
                continue
            out = []
            for idx in range(ncols):
                val = row[idx] if idx < len(row) else None
                if val is None or val == "":
                    out.append("")
                elif type(val) is str:
                    cached = str_cache.get(val)
                    if cached is None:
                        cached = val.strip(' ="\t\r\n')
                        if len(str_cache) < 16384:
                            str_cache[val] = cached
                    out.append(cached)
                else:
                    out.append(_clean_cell_to_str(val))
            cleaned_rows.append(tuple(out))

        return pd.DataFrame.from_records(cleaned_rows, columns=dedup_headers), chosen


def _escape_xml_text(text: str) -> str:
    if _ILLEGAL_XML_RE.search(text):
        text = _ILLEGAL_XML_RE.sub("", text)
    return html.escape(text, quote=False)


def _inline_str_fragment(text: str) -> str:
    escaped = _escape_xml_text(text)
    if text and (text[0].isspace() or text[-1].isspace() or "\n" in text or "\r" in text or "\t" in text):
        return f' t="inlineStr"><is><t xml:space="preserve">{escaped}</t></is></c>'
    return f' t="inlineStr"><is><t>{escaped}</t></is></c>'


def _extract_cell_style_attr(xml_bytes: bytes, coord: bytes) -> bytes:
    pattern = _CELL_STYLE_RE_CACHE.get(coord)
    if pattern is None:
        pattern = re.compile(rb'<c\b[^>]*\br="' + re.escape(coord) + rb'"[^>]*>')
        _CELL_STYLE_RE_CACHE[coord] = pattern
    match = pattern.search(xml_bytes)
    if not match:
        return b""
    style_match = re.search(rb'\bs="(\d+)"', match.group(0))
    return (b' s="' + style_match.group(1) + b'"') if style_match else b""


def _resolve_sheet_zip_paths(zf: zipfile.ZipFile) -> dict[str, str]:
    """Return {sheet_title: zip_member_path} for an .xlsx archive."""
    wb_xml = ET.fromstring(zf.read("xl/workbook.xml"))
    rels_xml = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    rid_to_target: dict[str, str] = {}
    for rel in rels_xml:
        rid = rel.attrib.get("Id", "")
        target = rel.attrib.get("Target", "")
        if rid and target:
            normalized = target.lstrip("/")
            if not normalized.startswith("xl/"):
                normalized = "xl/" + normalized
            rid_to_target[rid] = normalized

    mapping: dict[str, str] = {}
    for elem in wb_xml.iter():
        if elem.tag.endswith("}sheet") or elem.tag == "sheet":
            name = elem.attrib.get("name", "")
            rid = ""
            for attr_k, attr_v in elem.attrib.items():
                if attr_k.endswith("}id") or attr_k == "r:id":
                    rid = attr_v
                    break
            if name and rid in rid_to_target:
                mapping[name] = rid_to_target[rid]
    return mapping


def _gf2_matrix_times(mat: list[int], vec: int) -> int:
    s = 0
    idx = 0
    while vec:
        if vec & 1:
            s ^= mat[idx]
        vec >>= 1
        idx += 1
    return s


def _gf2_matrix_square(sq: list[int], mat: list[int]) -> None:
    for n in range(32):
        sq[n] = _gf2_matrix_times(mat, mat[n])


def _crc32_combine(crc1: int, crc2: int, len2: int) -> int:
    if len2 <= 0:
        return crc1 & 0xFFFFFFFF
    odd = [0xEDB88320] + [1 << i for i in range(31)]
    even = [0] * 32
    _gf2_matrix_square(even, odd)
    _gf2_matrix_square(odd, even)
    while True:
        _gf2_matrix_square(even, odd)
        if len2 & 1:
            crc1 = _gf2_matrix_times(even, crc1)
        len2 >>= 1
        if len2 == 0:
            break
        _gf2_matrix_square(odd, even)
        if len2 & 1:
            crc1 = _gf2_matrix_times(odd, crc1)
        len2 >>= 1
        if len2 == 0:
            break
    return (crc1 ^ crc2) & 0xFFFFFFFF


def copy_raw_zip_member(src_zf: zipfile.ZipFile, dst_zf: zipfile.ZipFile, src_info: zipfile.ZipInfo) -> None:
    """Copy a ZIP member's compressed payload directly without inflate/deflate."""
    src_fp = src_zf.fp
    dst_fp = dst_zf.fp
    if src_fp is None or dst_fp is None:
        raise RuntimeError("ZipFile underlying stream is closed")
    src_fp.seek(src_info.header_offset)
    fheader = src_fp.read(30)
    if len(fheader) != 30 or fheader[:4] != zipfile.stringFileHeader:
        raise zipfile.BadZipFile(f"Invalid local file header for {src_info.filename}")
    fname_len, extra_len = struct.unpack("<HH", fheader[26:30])
    src_fp.seek(src_info.header_offset + 30 + fname_len + extra_len)

    zinfo = zipfile.ZipInfo(filename=src_info.filename, date_time=src_info.date_time)
    zinfo.compress_type = src_info.compress_type
    zinfo.comment = src_info.comment
    zinfo.internal_attr = src_info.internal_attr
    zinfo.external_attr = src_info.external_attr
    zinfo.create_system = src_info.create_system
    zinfo.flag_bits = src_info.flag_bits & ~0x08
    zinfo.CRC = src_info.CRC
    zinfo.compress_size = src_info.compress_size
    zinfo.file_size = src_info.file_size

    zip64 = zinfo.file_size > zipfile.ZIP64_LIMIT or zinfo.compress_size > zipfile.ZIP64_LIMIT
    if zip64:
        zinfo.create_version = max(zinfo.create_version, 45)
        zinfo.extract_version = max(zinfo.extract_version, 45)
    else:
        zinfo.create_version = max(zinfo.create_version, 20)
        zinfo.extract_version = max(zinfo.extract_version, 20)

    zinfo.header_offset = dst_fp.tell()
    dst_fp.write(zinfo.FileHeader(zip64))

    remaining = src_info.compress_size
    chunk_len = 4 * 1024 * 1024
    while remaining > 0:
        data = src_fp.read(min(chunk_len, remaining))
        if not data:
            raise zipfile.BadZipFile(f"Truncated compressed stream for {src_info.filename}")
        dst_fp.write(data)
        remaining -= len(data)

    dst_zf.start_dir = dst_fp.tell()
    dst_zf.filelist.append(zinfo)
    dst_zf.NameToInfo[zinfo.filename] = zinfo


def _render_xml_deflate_chunk(
    columns_data: list[list],
    col_letters: list[str],
    start_row_num: int,
    s_big_str: str,
    s_date_str: str,
    out_bin_path: str,
    s_default_str: str = "",
) -> tuple[str, int, int, int]:
    """Render rows to OOXML and raw-deflate (Z_SYNC_FLUSH) into `out_bin_path`."""
    inline_cache: dict[str, str] = {}
    compressor = zlib.compressobj(1, zlib.DEFLATED, -15)
    raw_len = 0
    comp_len = 0
    crc = 0
    row_num = start_row_num
    lines_buf: list[str] = []
    c_open = [f'<c r="{letter}' for letter in col_letters]
    big_suffix = f'"{s_big_str}><v>'
    date_suffix = f'"{s_date_str}><v>'
    default_suffix = f'"{s_default_str}><v>'
    default_attr = f'"{s_default_str}'

    with open(out_bin_path, "wb", buffering=2 * 1024 * 1024) as out_fp:
        for row in zip(*columns_data):
            cells_xml: list[str] = [f'<row r="{row_num}">']
            r_str = str(row_num)
            for col_zero, val in enumerate(row):
                if val is None:
                    continue
                prefix_c = c_open[col_zero] + r_str
                t_val = type(val)
                if t_val is str:
                    if val.startswith("="):
                        cells_xml.append(f'{prefix_c}{default_attr}><f>{_escape_xml_text(val[1:])}</f></c>')
                    else:
                        frag = inline_cache.get(val)
                        if frag is None:
                            frag = _inline_str_fragment(val)
                            if len(inline_cache) < 32768:
                                inline_cache[val] = frag
                        cells_xml.append(f'{prefix_c}{default_attr}{frag}')
                elif t_val is int:
                    if val >= 10_000_000_000:
                        cells_xml.append(f"{prefix_c}{big_suffix}{val}</v></c>")
                    else:
                        cells_xml.append(f"{prefix_c}{default_suffix}{val}</v></c>")
                elif t_val is float:
                    if not math.isfinite(val):
                        continue
                    if val >= 1e10:
                        v_txt = format(val, ".0f") if abs(val) < 1e15 and val == int(val) else repr(val)
                        cells_xml.append(f"{prefix_c}{big_suffix}{v_txt}</v></c>")
                    else:
                        cells_xml.append(f"{prefix_c}{default_suffix}{val}</v></c>")
                elif t_val is bool:
                    cells_xml.append(f'{prefix_c}{default_attr} t="b"><v>{1 if val else 0}</v></c>')
                elif isinstance(val, (dt.datetime, dt.date)):
                    serial = to_excel(val)
                    if serial is not None:
                        cells_xml.append(f"{prefix_c}{date_suffix}{serial}</v></c>")
                else:
                    text_val = str(val)
                    cells_xml.append(f'{prefix_c}{default_attr}{_inline_str_fragment(text_val)}')
            cells_xml.append("</row>")
            lines_buf.append("".join(cells_xml))
            row_num += 1
            if len(lines_buf) >= 8192:
                raw_bytes = "".join(lines_buf).encode("utf-8")
                lines_buf.clear()
                raw_len += len(raw_bytes)
                crc = zlib.crc32(raw_bytes, crc)
                comp = compressor.compress(raw_bytes)
                if comp:
                    out_fp.write(comp)
                    comp_len += len(comp)

        if lines_buf:
            raw_bytes = "".join(lines_buf).encode("utf-8")
            lines_buf.clear()
            raw_len += len(raw_bytes)
            crc = zlib.crc32(raw_bytes, crc)
            comp = compressor.compress(raw_bytes)
            if comp:
                out_fp.write(comp)
                comp_len += len(comp)

        flushed = compressor.flush(zlib.Z_SYNC_FLUSH)
        if flushed:
            out_fp.write(flushed)
            comp_len += len(flushed)

    return out_bin_path, raw_len, comp_len, crc & 0xFFFFFFFF


class DeferredDeliveryWriter:
    """Streams multi-hundred-thousand-row pure-data sheets outside openpyxl's DOM."""

    def __init__(self, scratch_root: str | Path | None = None):
        base = Path(scratch_root) if scratch_root else None
        if base is not None:
            base.mkdir(parents=True, exist_ok=True)
        self._temp_dir = Path(tempfile.mkdtemp(prefix="payroll_fast_ws_", dir=str(base) if base else None))
        self._staged: dict[str, dict] = {}

    @property
    def has_staged_sheets(self) -> bool:
        return bool(self._staged)

    def cleanup(self) -> None:
        shutil.rmtree(self._temp_dir, ignore_errors=True)

    def stage_dataframe(
        self,
        ws,
        sheet_name: str,
        frame: pd.DataFrame,
        *,
        chunk_rows: int = 120000,
        progress_cb=None,
    ) -> None:
        """Measure exact column widths via unique column values and stage frame for parallel deflate."""
        ncols = len(frame.columns)
        total_rows = len(frame)
        col_letters = [get_column_letter(c) for c in range(1, max(ncols, 2) + 1)]

        # Probe row 2 on placeholder sheet so openpyxl registers centered number_format='0', datetime, and default styles
        from openpyxl.styles import Alignment as _Alignment
        _center_align = _Alignment(horizontal="center", vertical="center")
        for h_cell in ws[1]:
            if h_cell.value is not None:
                h_cell.alignment = _center_align
        c_big = ws.cell(row=2, column=1, value=10_000_000_000)
        c_big.alignment = _center_align
        c_date = ws.cell(row=2, column=2, value=dt.datetime(2026, 1, 1, 0, 0))
        c_date.alignment = _center_align
        c_def = ws.cell(row=2, column=3, value="")
        c_def.alignment = _center_align

        widths: dict[int, int] = {}

        def _text_width(text: str) -> int:
            if text.isascii():
                return min(60, len(text) + 2)
            return min(60, sum(2 if ord(ch) > 127 else 1 for ch in text) + 2)

        with timed("write_details_seconds", "生成配送明细工作表"):
            header_cells = list(ws[1])
            for col_idx, cell in enumerate(header_cells, 1):
                if cell.value is not None:
                    widths[col_idx] = max(8, _text_width(str(cell.value)))

            for col_zero in range(ncols):
                col_idx = col_zero + 1
                if widths.get(col_idx, 0) >= 60:
                    continue
                series = frame.iloc[:, col_zero].dropna()
                if series.empty:
                    continue
                best = widths.get(col_idx, 8)
                if pd.api.types.is_integer_dtype(series.dtype):
                    s_min, s_max = series.min(), series.max()
                    best = max(best, min(60, max(len(str(int(s_min))), len(str(int(s_max)))) + 2))
                else:
                    uniques = series.unique()
                    if len(uniques) > 8192 and pd.api.types.is_object_dtype(series.dtype):
                        str_s = pd.Series(uniques, dtype="object").astype(str)
                        if str_s.str.fullmatch(r"[\x00-\x7f]*").all():
                            max_l = int(str_s.str.len().max())
                            best = max(best, min(60, max_l + 2))
                            widths[col_idx] = best
                            continue
                    for raw_val in uniques:
                        py_val = raw_val.item() if hasattr(raw_val, "item") else raw_val
                        if py_val is None or (isinstance(py_val, float) and math.isnan(py_val)):
                            continue
                        w = _text_width(str(py_val))
                        if w > best:
                            best = w
                            if best >= 60:
                                break
                widths[col_idx] = best

            for col_idx, width in widths.items():
                ws.column_dimensions[get_column_letter(col_idx)].width = width

        self._staged[sheet_name] = {
            "frame": frame.copy(deep=False),
            "col_letters": col_letters[:ncols],
            "chunk_rows": max(1, int(chunk_rows) if total_rows < 80000 else max(int(chunk_rows), 120000)),
            "total_rows": total_rows + 1,  # Including header row
            "ncols": max(ncols, 1),
        }

    def save_workbook(self, wb, final_save_path: str | Path, *, progress_cb=None) -> None:
        """Save `wb` at fast compression and splice staged large sheets via parallel raw deflate."""
        target = Path(final_save_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        pool: ProcessPoolExecutor | None = None
        try:
            active_titles = set(wb.sheetnames)
            staged_active = {k: v for k, v in self._staged.items() if k in active_titles}
            if not staged_active:
                with compression(1):
                    wb.save(str(target))
                return

            total_staged_rows = sum(max(0, m["total_rows"] - 1) for m in staged_active.values())
            if total_staged_rows >= PARALLEL_STAGE_MIN_ROWS and process_pool_allowed():
                workers = max(2, min(6, (os.cpu_count() or 4) - 1))
                pool = ProcessPoolExecutor(
                    max_workers=workers,
                    mp_context=multiprocessing.get_context("spawn"),
                )

            base_tmp = self._temp_dir / "workbook_base.xlsx"
            out_tmp = target.with_name(f".{target.name}.{os.getpid()}.part")
            try:
                if progress_cb is not None:
                    try:
                        progress_cb(0.92, "正在保存公式与汇总工作表...")
                    except Exception:
                        pass
                with compression(1):
                    wb.save(str(base_tmp))

                with zipfile.ZipFile(base_tmp, "r") as src_zf:
                    sheet_map = _resolve_sheet_zip_paths(src_zf)
                    member_to_stage = {
                        sheet_map[title]: (title, meta)
                        for title, meta in staged_active.items()
                        if title in sheet_map
                    }
                    total_staged = max(len(member_to_stage), 1)
                    completed_staged = 0

                    with zipfile.ZipFile(
                        out_tmp,
                        "w",
                        compression=zipfile.ZIP_DEFLATED,
                        compresslevel=1,
                        allowZip64=True,
                    ) as dst_zf:
                        for info in src_zf.infolist():
                            if info.filename not in member_to_stage:
                                copy_raw_zip_member(src_zf, dst_zf, info)
                                continue

                            title, meta = member_to_stage[info.filename]
                            data_rows = meta["total_rows"] - 1
                            if progress_cb is not None:
                                try:
                                    frac = 0.93 + 0.06 * (completed_staged / total_staged)
                                    progress_cb(frac, f"正在并行封装子表【{title}】({data_rows:,} 行)...")
                                except Exception:
                                    pass

                            placeholder_bytes = src_zf.read(info.filename)
                            s_big = _extract_cell_style_attr(placeholder_bytes, b"A2").decode("ascii")
                            s_date = _extract_cell_style_attr(placeholder_bytes, b"B2").decode("ascii")
                            s_default = _extract_cell_style_attr(placeholder_bytes, b"C2").decode("ascii")

                            last_col = get_column_letter(meta["ncols"]).encode("ascii")
                            dim_tag = b'<dimension ref="A1:' + last_col + str(meta["total_rows"]).encode("ascii") + b'"/>'
                            updated = _DIMENSION_RE.sub(dim_tag, placeholder_bytes, count=1)

                            sd_match = _SHEET_DATA_RE.search(updated)
                            if not sd_match:
                                raise RuntimeError(f"worksheet XML missing sheetData for {title}")
                            inner = sd_match.group(1) or b""
                            r1_match = _ROW1_RE.search(inner)
                            row1_bytes = r1_match.group(1) if r1_match else b""

                            prefix = updated[: sd_match.start()] + b"<sheetData>" + row1_bytes
                            suffix = b"</sheetData>" + updated[sd_match.end() :]

                            frame = meta["frame"]
                            col_letters = meta["col_letters"]
                            chunk_step = meta["chunk_rows"]
                            chunk_results: list[tuple[str, int, int, int]] = []
                            futures = []

                            col_series_list = []
                            for c in range(len(col_letters)):
                                s_col = frame.iloc[:, c]
                                if pd.api.types.is_object_dtype(s_col.dtype) and not s_col.isna().any():
                                    col_series_list.append((s_col, True))
                                else:
                                    s_obj = s_col.astype(object)
                                    s_obj[pd.isna(s_obj)] = None
                                    col_series_list.append((s_obj, True))

                            for idx, start_offset in enumerate(range(0, data_rows, chunk_step)):
                                end_offset = start_offset + chunk_step
                                cols_data = [
                                    s_col.iloc[start_offset:end_offset].tolist()
                                    for s_col, _ in col_series_list
                                ]
                                bin_path = str(self._temp_dir / f"s{completed_staged}_c{idx}.deflate")
                                if pool is not None:
                                    futures.append(
                                        pool.submit(
                                            _render_xml_deflate_chunk,
                                            cols_data,
                                            col_letters,
                                            start_offset + 2,
                                            s_big,
                                            s_date,
                                            bin_path,
                                            s_default,
                                        )
                                    )
                                else:
                                    chunk_results.append(
                                        _render_xml_deflate_chunk(
                                            cols_data,
                                            col_letters,
                                            start_offset + 2,
                                            s_big,
                                            s_date,
                                            bin_path,
                                            s_default,
                                        )
                                    )

                            for fut in futures:
                                chunk_results.append(fut.result())

                            c_pre = zlib.compressobj(1, zlib.DEFLATED, -15)
                            pre_comp = c_pre.compress(prefix) + c_pre.flush(zlib.Z_SYNC_FLUSH)
                            total_raw = len(prefix)
                            total_comp = len(pre_comp)
                            total_crc = zlib.crc32(prefix) & 0xFFFFFFFF

                            for _, c_raw, c_comp, c_crc in chunk_results:
                                total_crc = _crc32_combine(total_crc, c_crc, c_raw)
                                total_raw += c_raw
                                total_comp += c_comp

                            c_suf = zlib.compressobj(1, zlib.DEFLATED, -15)
                            suf_comp = c_suf.compress(suffix) + c_suf.flush(zlib.Z_FINISH)
                            total_crc = _crc32_combine(total_crc, zlib.crc32(suffix) & 0xFFFFFFFF, len(suffix))
                            total_raw += len(suffix)
                            total_comp += len(suf_comp)

                            zinfo = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                            zinfo.compress_type = zipfile.ZIP_DEFLATED
                            zinfo.flag_bits = info.flag_bits & ~0x08
                            zinfo.internal_attr = info.internal_attr
                            zinfo.external_attr = info.external_attr
                            zinfo.create_system = info.create_system
                            zinfo.CRC = total_crc
                            zinfo.compress_size = total_comp
                            zinfo.file_size = total_raw
                            zip64 = total_raw > zipfile.ZIP64_LIMIT or total_comp > zipfile.ZIP64_LIMIT
                            zinfo.create_version = max(zinfo.create_version, 45 if zip64 else 20)
                            zinfo.extract_version = max(zinfo.extract_version, 45 if zip64 else 20)

                            dst_fp = dst_zf.fp
                            zinfo.header_offset = dst_fp.tell()
                            dst_fp.write(zinfo.FileHeader(zip64))
                            dst_fp.write(pre_comp)
                            for bin_path, _, _, _ in chunk_results:
                                with open(bin_path, "rb") as b_fp:
                                    shutil.copyfileobj(b_fp, dst_fp, length=4 * 1024 * 1024)
                                Path(bin_path).unlink(missing_ok=True)
                            dst_fp.write(suf_comp)

                            dst_zf.start_dir = dst_fp.tell()
                            dst_zf.filelist.append(zinfo)
                            dst_zf.NameToInfo[zinfo.filename] = zinfo
                            completed_staged += 1

                os.replace(out_tmp, target)
            finally:
                out_tmp.unlink(missing_ok=True)
                base_tmp.unlink(missing_ok=True)
        finally:
            if pool is not None:
                pool.shutdown(wait=True, cancel_futures=True)
            self.cleanup()
