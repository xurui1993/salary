"""Fast streaming OOXML worksheet writer and calamine sheet reader for payroll."""
from __future__ import annotations

import datetime as dt
import html
import math
import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
import zipfile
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
        chunk_rows: int = 50000,
        progress_cb=None,
    ) -> None:
        """Measure exact column widths on placeholder `ws` and stream rows to XML file."""
        ncols = len(frame.columns)
        total_rows = len(frame)
        col_letters = [get_column_letter(c) for c in range(1, max(ncols, 2) + 1)]

        # Probe row 2 on placeholder sheet so openpyxl registers number_format='0' and datetime styles
        ws.cell(row=2, column=1, value=10_000_000_000)
        ws.cell(row=2, column=2, value=dt.datetime(2026, 1, 1, 0, 0))

        widths: dict[int, int] = {}
        width_cache: dict[str, int] = {}

        def measure_row(row_vals) -> None:
            for col_idx, value in enumerate(row_vals, 1):
                if value is None or widths.get(col_idx, 0) >= 60:
                    continue
                text = str(value)
                w = width_cache.get(text)
                if w is None:
                    w = min(60, sum(2 if ord(ch) > 127 else 1 for ch in text) + 2)
                    if len(width_cache) < 8192:
                        width_cache[text] = w
                if w > widths.get(col_idx, 8):
                    widths[col_idx] = w
                elif col_idx not in widths:
                    widths[col_idx] = 8

        measure_row([cell.value for cell in ws[1]])

        xml_file = self._temp_dir / f"sheet_{len(self._staged)}.rows.xml"
        inline_cache: dict[str, str] = {}

        with timed("write_details_seconds", "生成配送明细工作表"):
            with xml_file.open("wb", buffering=4 * 1024 * 1024) as out_fp:
                for start_offset in range(0, total_rows, chunk_rows):
                    chunk = frame.iloc[start_offset : start_offset + chunk_rows].astype(object)
                    chunk[pd.isna(chunk)] = None
                    lines_buf: list[str] = []
                    row_num = start_offset + 2  # Row 1 is header
                    for row in chunk.itertuples(index=False, name=None):
                        measure_row(row)
                        cells_xml: list[str] = [f'<row r="{row_num}">']
                        for col_zero, val in enumerate(row):
                            if val is None:
                                continue
                            coord = f"{col_letters[col_zero]}{row_num}"
                            t_val = type(val)
                            if t_val is str:
                                if val.startswith("="):
                                    cells_xml.append(f'<c r="{coord}"><f>{_escape_xml_text(val[1:])}</f></c>')
                                else:
                                    frag = inline_cache.get(val)
                                    if frag is None:
                                        frag = _inline_str_fragment(val)
                                        if len(inline_cache) < 16384:
                                            inline_cache[val] = frag
                                    cells_xml.append(f'<c r="{coord}"{frag}')
                            elif t_val is int:
                                if val >= 10_000_000_000:
                                    cells_xml.append(f'<c r="{coord}"__S_BIG__><v>{val}</v></c>')
                                else:
                                    cells_xml.append(f'<c r="{coord}"><v>{val}</v></c>')
                            elif t_val is float:
                                if not math.isfinite(val):
                                    continue
                                if val >= 1e10:
                                    v_txt = format(val, ".0f") if abs(val) < 1e15 and val == int(val) else repr(val)
                                    cells_xml.append(f'<c r="{coord}"__S_BIG__><v>{v_txt}</v></c>')
                                else:
                                    cells_xml.append(f'<c r="{coord}"><v>{val}</v></c>')
                            elif t_val is bool:
                                cells_xml.append(f'<c r="{coord}" t="b"><v>{1 if val else 0}</v></c>')
                            elif isinstance(val, (dt.datetime, dt.date)):
                                serial = to_excel(val)
                                if serial is not None:
                                    cells_xml.append(f'<c r="{coord}"__S_DATE__><v>{serial}</v></c>')
                            else:
                                text_val = str(val)
                                cells_xml.append(f'<c r="{coord}"{_inline_str_fragment(text_val)}')
                        cells_xml.append("</row>")
                        lines_buf.append("".join(cells_xml))
                        row_num += 1
                    out_fp.write("".join(lines_buf).encode("utf-8"))
                    if progress_cb is not None and total_rows >= 100000:
                        done = min(start_offset + chunk_rows, total_rows)
                        try:
                            progress_cb(f"正在生成【{sheet_name}】明细 ({done:,}/{total_rows:,} 行)")
                        except Exception:
                            pass

            for col_idx, width in widths.items():
                ws.column_dimensions[get_column_letter(col_idx)].width = width

        self._staged[sheet_name] = {
            "xml_file": xml_file,
            "total_rows": total_rows + 1,  # Including header row
            "ncols": max(ncols, 1),
        }

    def save_workbook(self, wb, final_save_path: str | Path, *, progress_cb=None) -> None:
        """Save `wb` at fast compression and splice any staged large sheet XML streams."""
        target = Path(final_save_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            active_titles = set(wb.sheetnames)
            staged_active = {k: v for k, v in self._staged.items() if k in active_titles}
            if not staged_active:
                with compression(1):
                    wb.save(str(target))
                return

            base_tmp = self._temp_dir / "workbook_base.xlsx"
            out_tmp = target.with_name(f".{target.name}.{os.getpid()}.part")
            try:
                if progress_cb is not None:
                    try:
                        progress_cb(0.98, "正在保存公式与汇总工作表...")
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
                                with src_zf.open(info, "r") as r_fp, dst_zf.open(
                                    info.filename, "w", force_zip64=True
                                ) as w_fp:
                                    shutil.copyfileobj(r_fp, w_fp, length=1024 * 1024)
                                continue

                            title, meta = member_to_stage[info.filename]
                            if progress_cb is not None:
                                try:
                                    frac = 0.985 + 0.012 * (completed_staged / total_staged)
                                    progress_cb(frac, f"正在封装子表【{title}】({meta['total_rows'] - 1:,} 行)...")
                                except Exception:
                                    pass

                            placeholder_bytes = src_zf.read(info.filename)
                            s_big = _extract_cell_style_attr(placeholder_bytes, b"A2")
                            s_date = _extract_cell_style_attr(placeholder_bytes, b"B2")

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

                            with dst_zf.open(info.filename, "w", force_zip64=True) as w_fp:
                                w_fp.write(prefix)
                                with meta["xml_file"].open("rb") as rows_fp:
                                    carry = b""
                                    while True:
                                        block = rows_fp.read(4 * 1024 * 1024)
                                        if not block:
                                            if carry:
                                                w_fp.write(
                                                    carry.replace(b"__S_BIG__", s_big).replace(b"__S_DATE__", s_date)
                                                )
                                            break
                                        buf = carry + block
                                        # Guard against splitting a __S_BIG__ / __S_DATE__ token at chunk boundary
                                        last_lt = buf.rfind(b"<c ")
                                        if last_lt > 0 and len(buf) - last_lt < 128:
                                            process_part, carry = buf[:last_lt], buf[last_lt:]
                                        else:
                                            process_part, carry = buf, b""
                                        w_fp.write(
                                            process_part.replace(b"__S_BIG__", s_big).replace(b"__S_DATE__", s_date)
                                        )
                                w_fp.write(suffix)
                            completed_staged += 1

                os.replace(out_tmp, target)
            finally:
                out_tmp.unlink(missing_ok=True)
                base_tmp.unlink(missing_ok=True)
        finally:
            self.cleanup()
