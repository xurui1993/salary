"""High-speed streaming XML sheet splicer for large full-time payroll source sheets.

Replaces openpyxl's per-cell DOM construction and serialization for large source
sheets (> FAST_SHEET_MIN_ROWS) while preserving 100% of:
- template header rows (rows 1 .. data_start_row - 1),
- per-column cell style indices (including layout-hygiene fonts/borders/number formats),
- regular formulas and Excel 365 ArrayFormulas translated row-by-row,
- exact Excel numeric, boolean, date/datetime serial, and inlineStr values.
"""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
import datetime as dt
import math
import multiprocessing
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any
import zipfile
import zlib

from openpyxl.utils import get_column_letter
import pandas as pd

from payroll_fast_sheets import (
    _crc32_combine,
    _extract_cell_style_attr,
    _resolve_sheet_zip_paths,
    copy_raw_zip_member,
    process_pool_allowed,
)
from workbook_policy import compression

FAST_SHEET_MIN_ROWS = 5000
PARALLEL_MIN_ROWS = 120000

_DIMENSION_RE = re.compile(rb"<dimension\b[^>]*/>")
_SHEET_DATA_RE = re.compile(rb"<sheetData\b[^>]*>(.*?)</sheetData>|<sheetData\s*/>", re.DOTALL)
_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_LEGACY_DRAWING_RE = re.compile(rb"<legacyDrawing\b[^>]*/>")
_SINGLE_CELL_ARRAY_F_RE = re.compile(
    rb'<f\s+(?:t="array"\s+ref="[A-Z]+\d+"|ref="[A-Z]+\d+"\s+t="array")>'
)
_CT_COMMENT_RE = re.compile(rb'<Override[^>]+PartName="/xl/(?:comments/|drawings/commentsDrawing)[^"]*"[^>]*/>')
_REL_COMMENT_RE = re.compile(rb'<Relationship[^>]+Target="[^"]*(?:comments|commentsDrawing)[^"]*"[^>]*/>')
_EXCEL_EPOCH_DT = dt.datetime(1899, 12, 30)
_EXCEL_EPOCH_DATE = dt.date(1899, 12, 30)


def _is_broken_comment_member(name: str) -> bool:
    return name.startswith("xl/comments/") or "commentsDrawing" in name


def _sanitize_xml_member(name: str, data: bytes) -> bytes:
    """Clean openpyxl-induced Excel compatibility issues:
    1. Broken comment/VML references (causes Excel 'unreadable content / repair' popup).
    2. Single-cell legacy CSE array formula tags (<f t="array" ref="G3">) without xl/metadata.xml
       (causes 1M-row full-column CSE scans and 5-10 min Excel recalc freezes).
    """
    if name == "[Content_Types].xml":
        return _CT_COMMENT_RE.sub(b"", data)
    if name.startswith("xl/worksheets/_rels/") and name.endswith(".rels"):
        return _REL_COMMENT_RE.sub(b"", data)
    if name.startswith("xl/worksheets/sheet") and name.endswith(".xml"):
        data = _LEGACY_DRAWING_RE.sub(b"", data)
        data = _SINGLE_CELL_ARRAY_F_RE.sub(b"<f>", data)
    return data


def _escape_xml(text: str) -> str:
    if "\x00" in text or any(ord(ch) < 32 and ch not in "\t\n\r" for ch in text):
        text = _ILLEGAL_XML_RE.sub("", text)
    if "&" in text:
        text = text.replace("&", "&amp;")
    if "<" in text:
        text = text.replace("<", "&lt;")
    if ">" in text:
        text = text.replace(">", "&gt;")
    return text


def _excel_serial_date(val: dt.date) -> int:
    days = (val - _EXCEL_EPOCH_DATE).days
    if days <= 60:
        days -= 1
    return days


def _excel_serial_datetime(val: dt.datetime) -> float:
    if val.tzinfo is not None:
        val = val.replace(tzinfo=None)
    delta = val - _EXCEL_EPOCH_DT
    serial = delta.days + (delta.seconds + delta.microseconds / 1_000_000.0) / 86400.0
    if serial <= 60:
        serial -= 1.0
    return serial


def _render_chunk_to_deflate(
    cols_data: list[list[Any]],
    col_letters: list[str],
    col_styles: list[str],
    formula_specs: list[tuple[str, str, list[str], bool]],
    all_col_order: list[tuple[int, str, int]],
    start_row_num: int,
    out_bin_path: str,
) -> tuple[str, int, int, int]:
    """Render a chunk of rows to XML and compress with raw deflate (level 1).

    `all_col_order` is a list of (kind, col_letter, idx) in ascending column order:
      kind == 0 -> data column (idx into cols_data)
      kind == 1 -> formula column (idx into formula_specs)
      kind == 2 -> empty styled column (idx into col_styles)
    """
    n_rows = len(cols_data[0]) if cols_data else 0
    if n_rows == 0 and formula_specs:
        return out_bin_path, 0, 0, 0

    compressor = zlib.compressobj(1, zlib.DEFLATED, -15)
    crc = 0
    raw_len = 0
    comp_len = 0
    buf: list[str] = []
    escape = _escape_xml
    _datetime = dt.datetime
    _date = dt.date
    _isnan = math.isnan
    _isinf = math.isinf

    def _flush(fp) -> None:
        nonlocal crc, raw_len, comp_len
        if not buf:
            return
        chunk_bytes = "".join(buf).encode("utf-8")
        buf.clear()
        raw_len += len(chunk_bytes)
        crc = zlib.crc32(chunk_bytes, crc)
        comp = compressor.compress(chunk_bytes)
        if comp:
            comp_len += len(comp)
            fp.write(comp)

    with open(out_bin_path, "wb") as fp:
        for row_off in range(n_rows):
            r_num = start_row_num + row_off
            r_str = str(r_num)
            buf.append('<row r="')
            buf.append(r_str)
            buf.append('">')
            for kind, col_l, idx in all_col_order:
                if kind == 0:
                    val = cols_data[idx][row_off]
                    s_attr = col_styles[idx]
                    if val is None:
                        if s_attr:
                            buf.append(f'<c r="{col_l}{r_str}"{s_attr}/>')
                    elif isinstance(val, bool):
                        buf.append(f'<c r="{col_l}{r_str}"{s_attr} t="b"><v>{1 if val else 0}</v></c>')
                    elif isinstance(val, int):
                        buf.append(f'<c r="{col_l}{r_str}"{s_attr}><v>{val}</v></c>')
                    elif isinstance(val, float):
                        if _isnan(val) or _isinf(val):
                            if s_attr:
                                buf.append(f'<c r="{col_l}{r_str}"{s_attr}/>')
                        else:
                            buf.append(f'<c r="{col_l}{r_str}"{s_attr}><v>{val!r}</v></c>')
                    elif isinstance(val, _datetime):
                        ser = _excel_serial_datetime(val)
                        buf.append(f'<c r="{col_l}{r_str}"{s_attr}><v>{ser!r}</v></c>')
                    elif isinstance(val, _date):
                        ser = _excel_serial_date(val)
                        buf.append(f'<c r="{col_l}{r_str}"{s_attr}><v>{ser}</v></c>')
                    else:
                        text_val = str(val)
                        if text_val:
                            buf.append(
                                f'<c r="{col_l}{r_str}"{s_attr} t="inlineStr">'
                                f'<is><t xml:space="preserve">{escape(text_val)}</t></is></c>'
                            )
                        elif s_attr:
                            buf.append(f'<c r="{col_l}{r_str}"{s_attr}/>')
                elif kind == 1:
                    f_col_l, f_style, parts, _is_arr = formula_specs[idx]
                    f_body = escape(r_str.join(parts))
                    # Single-cell formulas (including Excel 365 XLOOKUP) must be emitted as standard <f>
                    # rather than legacy CSE <f t="array" ref="..."> to avoid 1M-row recalc freezes.
                    buf.append(f'<c r="{f_col_l}{r_str}"{f_style}><f>{f_body}</f></c>')
                else:
                    s_attr = col_styles[idx]
                    if s_attr:
                        buf.append(f'<c r="{col_l}{r_str}"{s_attr}/>')
            buf.append("</row>")
            if len(buf) >= 16384:
                _flush(fp)
        _flush(fp)
        tail = compressor.flush(zlib.Z_SYNC_FLUSH)
        if tail:
            comp_len += len(tail)
            fp.write(tail)

    return out_bin_path, raw_len, comp_len, crc & 0xFFFFFFFF


class FulltimeFastSheetWriter:
    """Stages large full-time source sheets and splices them into the saved workbook zip."""

    def __init__(self, scratch_root: str | Path | None = None):
        base = Path(scratch_root) if scratch_root else None
        if base is not None:
            base.mkdir(parents=True, exist_ok=True)
        self._temp_dir = Path(tempfile.mkdtemp(prefix="fulltime_fast_ws_", dir=str(base) if base else None))
        self._staged: dict[str, dict[str, Any]] = {}

    @property
    def staged_sheet_names(self) -> set[str]:
        return set(self._staged.keys())

    @property
    def has_staged_sheets(self) -> bool:
        return bool(self._staged)

    def cleanup(self) -> None:
        shutil.rmtree(self._temp_dir, ignore_errors=True)

    def stage_source_sheet(
        self,
        ws,
        *,
        sheet_name: str,
        start_row: int,
        max_col: int,
        col_mapping: list[tuple[int, str]],
        sample_formulas: dict[int, tuple[str, bool]],
        df: pd.DataFrame,
        compile_formula_fn,
    ) -> int:
        """Prepare skeleton sheet (keep rows 1..start_row) and stage DataFrame for fast XML splicing."""
        if ws.max_row > start_row:
            ws.delete_rows(start_row + 1, ws.max_row - start_row)

        n_rows = len(df)
        compiled_formulas: dict[int, tuple[list[str], bool]] = {}
        for col_idx, (formula, is_arr) in sample_formulas.items():
            # Strip leading '=' because OOXML <f> tag stores formula without leading '='
            clean_f = formula[1:] if formula.startswith("=") else formula
            parts = compile_formula_fn(clean_f, start_row)
            compiled_formulas[col_idx] = (parts, is_arr)

        # Ensure date/datetime columns have explicit Excel number_format on the sample row:
        # pure-date columns (header == '日期' or all 00:00:00) ALWAYS use 'yyyy/m/d' (no 0:00:00),
        # and <=14-digit integer ID columns use 'General' instead of text '@'.
        for col_idx, src_col in col_mapping:
            sample_cell = ws.cell(row=start_row, column=col_idx)
            hdr_txt = str(ws.cell(row=max(1, start_row - 1), column=col_idx).value or "").strip()
            sample_vals = [
                v for v in df[src_col].iloc[:200].tolist()
                if v is not None and not (isinstance(v, float) and math.isnan(v)) and not (v is pd.NaT)
            ]
            if not sample_vals:
                continue
            dt_vals = [v for v in sample_vals if isinstance(v, (dt.date, dt.datetime, pd.Timestamp))]
            if dt_vals:
                has_time = any(
                    isinstance(v, (dt.datetime, pd.Timestamp)) and (v.hour or v.minute or v.second)
                    for v in dt_vals
                )
                if hdr_txt == "日期" or not has_time:
                    sample_cell.number_format = "yyyy/m/d"
                elif sample_cell.number_format in (None, "", "General"):
                    sample_cell.number_format = "yyyy-mm-dd hh:mm:ss"
            elif all(isinstance(v, int) and not isinstance(v, bool) for v in sample_vals[:50]):
                hdr_low = hdr_txt.lower()
                if hdr_low.endswith("id") or any(abs(v) >= 10**11 for v in sample_vals[:50]):
                    sample_cell.number_format = "0"
                elif sample_cell.number_format == "@":
                    sample_cell.number_format = "General"

        # Sample calibrated 微软雅黑 10pt column widths from first 500 rows (shared with fulltime_analysis)
        from fulltime_analysis import (
            _display_width as _yahei10_width,
            compute_yahei10_column_width,
        )

        col_widths: dict[str, float] = {}
        sample_n = min(n_rows, 500)
        for col_idx, src_col in col_mapping:
            col_l = get_column_letter(col_idx)
            hdr_cell = ws.cell(row=max(1, start_row - 1), column=col_idx)
            header_val = hdr_cell.value
            hdr_txt = str(header_val or "").strip()
            hdr_wrapped = bool(hdr_cell.alignment and hdr_cell.alignment.wrap_text) or ("\n" in hdr_txt)
            tpl_w = ws.column_dimensions[col_l].width
            if hdr_wrapped and tpl_w is not None and float(tpl_w) > 0:
                # 自动换行列严格锁定财务原表列宽
                continue

            sample_ws: list[float] = []
            series = df[src_col].iloc[:sample_n]
            for val in series.tolist():
                if val is None or (isinstance(val, float) and math.isnan(val)):
                    continue
                w = _yahei10_width(val)
                if w > 0:
                    sample_ws.append(w)

            if sample_ws:
                col_widths[col_l] = compute_yahei10_column_width(hdr_txt, sample_ws)
            elif tpl_w is None or float(tpl_w) <= 0:
                col_widths[col_l] = compute_yahei10_column_width(hdr_txt, [])

        self._staged[sheet_name] = {
            "start_row": start_row,
            "max_col": max_col,
            "col_mapping": col_mapping,
            "compiled_formulas": compiled_formulas,
            "df": df,
            "n_rows": n_rows,
            "col_widths": col_widths,
        }
        return n_rows

    def apply_staged_column_widths(self, wb) -> None:
        """Apply DataFrame-sampled compact column widths on non-wrapped staged sheet columns."""
        for sn, meta in self._staged.items():
            if sn not in wb.sheetnames:
                continue
            ws = wb[sn]
            for col_l, width in meta["col_widths"].items():
                ws.column_dimensions[col_l].width = width

    def save_workbook(self, wb, final_save_path: str | Path, *, progress_cb=None) -> None:
        """Save workbook skeleton with compression(1) and splice all staged large sheets."""
        target = Path(final_save_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        pool: ProcessPoolExecutor | None = None
        try:
            active_titles = set(wb.sheetnames)
            staged_active = {k: v for k, v in self._staged.items() if k in active_titles}

            if staged_active:
                self.apply_staged_column_widths(wb)
                total_staged_rows = sum(m["n_rows"] for m in staged_active.values())
                if total_staged_rows >= PARALLEL_MIN_ROWS and process_pool_allowed():
                    workers = max(2, min(4, (os.cpu_count() or 4) // 4 or 2))
                    pool = ProcessPoolExecutor(
                        max_workers=workers,
                        mp_context=multiprocessing.get_context("spawn"),
                    )

            base_tmp = self._temp_dir / "fulltime_base.xlsx"
            out_tmp = target.with_name(f".{target.name}.{os.getpid()}.part")
            try:
                if progress_cb is not None:
                    try:
                        progress_cb(0.88, "正在保存汇总与公式骨架...")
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
                    completed = 0

                    with zipfile.ZipFile(
                        out_tmp,
                        "w",
                        compression=zipfile.ZIP_DEFLATED,
                        compresslevel=1,
                        allowZip64=True,
                    ) as dst_zf:
                        for info in src_zf.infolist():
                            if _is_broken_comment_member(info.filename):
                                continue
                            if info.filename not in member_to_stage:
                                if (
                                    info.filename == "[Content_Types].xml"
                                    or info.filename.startswith("xl/worksheets/")
                                ):
                                    raw_bytes = src_zf.read(info.filename)
                                    cleaned_bytes = _sanitize_xml_member(info.filename, raw_bytes)
                                    if cleaned_bytes != raw_bytes:
                                        zinfo_c = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                                        zinfo_c.compress_type = zipfile.ZIP_DEFLATED
                                        dst_zf.writestr(zinfo_c, cleaned_bytes, compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
                                        continue
                                copy_raw_zip_member(src_zf, dst_zf, info)
                                continue

                            title, meta = member_to_stage[info.filename]
                            n_rows = meta["n_rows"]
                            start_row = meta["start_row"]
                            max_col = meta["max_col"]
                            if progress_cb is not None:
                                try:
                                    frac = 0.90 + 0.08 * (completed / total_staged)
                                    progress_cb(frac, f"正在高速封装底表「{title}」({n_rows:,} 行)...")
                                except Exception:
                                    pass

                            placeholder_bytes = _sanitize_xml_member(info.filename, src_zf.read(info.filename))
                            last_col_letter = get_column_letter(max(max_col, 1)).encode("ascii")
                            last_row_num = start_row + n_rows - 1
                            dim_tag = (
                                b'<dimension ref="A1:'
                                + last_col_letter
                                + str(last_row_num).encode("ascii")
                                + b'"/>'
                            )
                            updated = _DIMENSION_RE.sub(dim_tag, placeholder_bytes, count=1)

                            sd_match = _SHEET_DATA_RE.search(updated)
                            if not sd_match:
                                raise RuntimeError(f"worksheet XML missing sheetData for {title}")
                            inner = sd_match.group(1) or b""

                            # Split right before sample row <row r="{start_row}" ...> to preserve all header rows
                            sample_row_pat = re.compile(
                                rb'<row\b[^>]*\br="' + str(start_row).encode("ascii") + rb'"'
                            )
                            sr_match = sample_row_pat.search(inner)
                            header_rows_bytes = inner[: sr_match.start()] if sr_match else inner

                            prefix = updated[: sd_match.start()] + b"<sheetData>" + header_rows_bytes
                            suffix = b"</sheetData>" + updated[sd_match.end() :]

                            # Extract per-column style attribute from sample row in placeholder_bytes
                            sample_styles_by_col: dict[int, str] = {}
                            for c_idx in range(1, max_col + 1):
                                coord = f"{get_column_letter(c_idx)}{start_row}".encode("ascii")
                                sample_styles_by_col[c_idx] = _extract_cell_style_attr(
                                    placeholder_bytes, coord
                                ).decode("ascii")

                            col_mapping: list[tuple[int, str]] = meta["col_mapping"]
                            compiled_formulas: dict[int, tuple[list[str], bool]] = meta["compiled_formulas"]
                            df: pd.DataFrame = meta["df"]

                            mapped_col_to_idx: dict[int, int] = {}
                            col_series_list: list[list[Any]] = []
                            data_col_styles: list[str] = []
                            for data_idx, (c_idx, src_col) in enumerate(col_mapping):
                                mapped_col_to_idx[c_idx] = data_idx
                                col_series_list.append(_series_to_python_list(df[src_col]))
                                data_col_styles.append(sample_styles_by_col.get(c_idx, ""))

                            formula_col_to_idx: dict[int, int] = {}
                            formula_specs: list[tuple[str, str, list[str], bool]] = []
                            for f_idx, (c_idx, (parts, is_arr)) in enumerate(sorted(compiled_formulas.items())):
                                formula_col_to_idx[c_idx] = f_idx
                                formula_specs.append(
                                    (
                                        get_column_letter(c_idx),
                                        sample_styles_by_col.get(c_idx, ""),
                                        parts,
                                        is_arr,
                                    )
                                )

                            # Build column emission order (ascending column index, required by OOXML)
                            all_col_order: list[tuple[int, str, int]] = []
                            col_styles_all = list(data_col_styles)
                            for c_idx in range(1, max_col + 1):
                                col_l = get_column_letter(c_idx)
                                if c_idx in mapped_col_to_idx:
                                    all_col_order.append((0, col_l, mapped_col_to_idx[c_idx]))
                                elif c_idx in formula_col_to_idx:
                                    all_col_order.append((1, col_l, formula_col_to_idx[c_idx]))
                                else:
                                    s_attr = sample_styles_by_col.get(c_idx, "")
                                    if s_attr:
                                        extra_idx = len(col_styles_all)
                                        col_styles_all.append(s_attr)
                                        all_col_order.append((2, col_l, extra_idx))

                            col_letters = [get_column_letter(c_idx) for c_idx, _ in col_mapping]
                            chunk_step = 120000 if n_rows >= PARALLEL_MIN_ROWS else max(n_rows, 1)
                            chunk_results: list[tuple[str, int, int, int]] = []
                            futures = []

                            for c_i, offset in enumerate(range(0, n_rows, chunk_step)):
                                end_off = offset + chunk_step
                                cols_slice = [col_vals[offset:end_off] for col_vals in col_series_list]
                                bin_path = str(self._temp_dir / f"ft_s{completed}_c{c_i}.deflate")
                                args = (
                                    cols_slice,
                                    col_letters,
                                    col_styles_all,
                                    formula_specs,
                                    all_col_order,
                                    start_row + offset,
                                    bin_path,
                                )
                                if pool is not None and n_rows >= PARALLEL_MIN_ROWS:
                                    futures.append(pool.submit(_render_chunk_to_deflate, *args))
                                else:
                                    chunk_results.append(_render_chunk_to_deflate(*args))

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
                            total_crc = _crc32_combine(
                                total_crc, zlib.crc32(suffix) & 0xFFFFFFFF, len(suffix)
                            )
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
                            completed += 1

                os.replace(out_tmp, target)
            finally:
                out_tmp.unlink(missing_ok=True)
                base_tmp.unlink(missing_ok=True)
        finally:
            if pool is not None:
                pool.shutdown(wait=True, cancel_futures=True)
            self.cleanup()


def _approx_width(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, dt.datetime):
        return 17.5 if (value.hour or value.minute or value.second) else 10.5
    if isinstance(value, dt.date):
        return 10.5
    s = str(value).strip()
    if not s:
        return 0.0
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if not lines:
        return 0.0
    return max(sum(1.75 if ord(ch) > 127 else 0.95 for ch in ln) for ln in lines)


def _series_to_python_list(series: pd.Series) -> list[Any]:
    """Convert pandas Series to clean Python objects with NaN/NaT/pd.NA normalized to None."""
    if pd.api.types.is_object_dtype(series.dtype):
        raw = series.tolist()
        out = []
        for v in raw:
            if v is None:
                out.append(None)
            elif isinstance(v, (str, int, bool, dt.date, dt.datetime)):
                out.append(v)
            elif isinstance(v, float):
                out.append(None if math.isnan(v) else v)
            else:
                try:
                    out.append(None if pd.isna(v) else v)
                except Exception:
                    out.append(v)
        return out
    if pd.api.types.is_datetime64_any_dtype(series.dtype):
        return [None if pd.isna(v) else v.to_pydatetime() for v in series]
    s_obj = series.astype(object)
    s_obj[pd.isna(s_obj)] = None
    return s_obj.tolist()
