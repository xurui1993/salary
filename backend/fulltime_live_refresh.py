"""One-click live data refresh engine for completed or locally-edited full-time payroll workbooks.

Supports 4 selectable live targets:
- ``rider_monthly``     -> ``风神骑手账单`` (+ ``MMDD`` suffix & formula rewrite)
- ``payment_binding``   -> ``骑手支付绑定`` (+ ``MMDD`` suffix & formula rewrite)
- ``rider_detail_next`` -> ``骑手详情`` (+ ``MMDD`` suffix & formula rewrite + ``是否异常`` update)
- ``lcmdr_exit_live``   -> Lanorange exit flows (``lcmdr_archive``, ``lcmdr_exit``, ``lcmdr_batch_exit``,
                           ``lcmdr_exit_report``) -> updates ``是否异常`` & ``蓝橙离职流程备注`` on ``配送所得表``

All manual sheets and manual columns (物资/住宿/薪资方案/首跑日期/自定义调整等) are 100% preserved.
"""
from __future__ import annotations

import calendar
import datetime as dt
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any, Callable

import openpyxl
import pandas as pd

from fulltime_abnormal_exit import compute_abnormal_and_exit_remarks
from fulltime_fast_writer import FulltimeFastSheetWriter
from fulltime_processor import (
    _clean_text,
    _coerce_source_dataframe_types,
    _load_source_frames,
    _norm_header,
    _norm_rider_id,
    _normalize_df_station_parens,
    _write_dataframe_to_sheet,
    apply_live_sheet_date_suffix,
)
from fulltime_template_spec import inspect_fulltime_template
from parttime_source import SourceError

LIVE_REFRESH_TARGETS: tuple[str, ...] = (
    "rider_monthly",
    "payment_binding",
    "rider_detail_next",
    "lcmdr_exit_live",
)

TARGET_TO_SHEET_BASE: dict[str, str] = {
    "rider_monthly": "风神骑手账单",
    "payment_binding": "骑手支付绑定",
    "rider_detail_next": "骑手详情",
}

TARGET_LABELS_CN: dict[str, str] = {
    "rider_monthly": "风神骑手账单",
    "payment_binding": "骑手支付绑定",
    "rider_detail_next": "骑手详情（次月）",
    "lcmdr_exit_live": "蓝橙离职流程",
}

LANORANGE_EXIT_DATASETS: tuple[str, ...] = (
    "lcmdr_archive",
    "lcmdr_exit",
    "lcmdr_batch_exit",
    "lcmdr_exit_report",
)


def _month_range(month: str) -> tuple[str, str]:
    parts = str(month or "").strip().split("-")
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        raise SourceError("结算月份格式无效，应为 YYYY-MM（例如 2026-11）")
    year, mon = int(parts[0]), int(parts[1])
    last_day = calendar.monthrange(year, mon)[1]
    return f"{year:04d}-{mon:02d}-01", f"{year:04d}-{mon:02d}-{last_day:02d}"


def _next_month_range(month: str) -> tuple[str, str]:
    year, mon = map(int, month.split("-"))
    ny, nm = (year + 1, 1) if mon == 12 else (year, mon + 1)
    start = f"{ny:04d}-{nm:02d}-01"
    today = dt.date.today()
    yesterday = today - dt.timedelta(days=1)
    last_day = dt.date(ny, nm, calendar.monthrange(ny, nm)[1])
    end_date = min(yesterday, last_day)
    if end_date < dt.date(ny, nm, 1):
        end_date = dt.date(ny, nm, 1)
    return start, end_date.isoformat()


def _submit_and_wait_download(
    manager: Any,
    owner: str,
    label: str,
    payload: dict[str, Any],
    key_override: str | None = None,
    log_cb: Callable[[str, str], None] | None = None,
) -> tuple[dict[str, list[Path]], float]:
    def log(msg: str, lvl: str = "INFO") -> None:
        if log_cb:
            log_cb(msg, lvl)

    t0 = time.perf_counter()
    log(f"开始拉取「{label}」...", "INFO")
    run = manager.create(owner, payload)
    run_id = run["id"]
    deadline = time.time() + 900
    while time.time() < deadline:
        latest = manager.get_run(owner, run_id)
        status = str(latest.get("status") or "")
        if status in ("success", "partial", "completed"):
            collected: dict[str, list[Path]] = {}
            for f in latest.get("files") or []:
                ds = key_override or str(f.get("dataset") or "")
                fid = str(f.get("id") or "")
                fpath: Path | None = None
                for _attempt in range(3):
                    try:
                        resolved, _ = manager.get_file(owner, run_id, fid, verify_integrity=False)
                        fpath = Path(resolved)
                    except Exception:
                        cand = manager.deliveries.location(run_id, fid)
                        if cand and Path(cand).is_file():
                            fpath = Path(cand)
                    if fpath and fpath.is_file() and fpath.stat().st_size > 0:
                        break
                    time.sleep(0.15)
                if fpath and fpath.is_file():
                    collected.setdefault(ds, []).append(fpath)
            elapsed = round(time.perf_counter() - t0, 2)
            total_files = sum(len(v) for v in collected.values())
            log(f"「{label}」拉取完成（{total_files} 个文件，耗时 {elapsed:.1f}s）", "SUCCESS")
            return collected, elapsed
        if status in ("error", "failed", "cancelled"):
            elapsed = round(time.perf_counter() - t0, 2)
            msg = str(latest.get("error") or latest.get("message") or f"{label}拉取失败")
            log(f"「{label}」拉取失败（耗时 {elapsed:.1f}s）：{msg}", "ERROR")
            raise SourceError(f"「{label}」实时拉取失败：{msg}")
        time.sleep(0.3)
    raise SourceError(f"「{label}」实时拉取超时")


def _download_live_targets(
    *,
    owner: str,
    city: str,
    month: str,
    targets: list[str],
    exclude_separation: bool = True,
    log_cb: Callable[[str, str], None] | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
) -> tuple[dict[str, list[Path]], dict[str, float]]:
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import contextvars
    from download_jobs import get_manager

    manager = get_manager()
    start, end = _month_range(month)
    collected: dict[str, list[Path]] = {}
    per_target_seconds: dict[str, float] = {}
    collect_lock = threading.Lock()

    jobs: list[tuple[str, str, dict[str, Any], str | None]] = []
    if "lcmdr_exit_live" in targets:
        jobs.append((
            "lcmdr_exit_live",
            "蓝橙离职流程",
            {
                "cities": [city],
                "datasets": list(LANORANGE_EXIT_DATASETS),
                "start": start,
                "end": end,
                "months": [month],
                "_payroll_child_internal": True,
            },
            None,
        ))
    if "rider_monthly" in targets:
        jobs.append((
            "rider_monthly",
            "风神骑手账单",
            {
                "cities": [city],
                "datasets": ["rider_monthly"],
                "start": start,
                "end": end,
                "months": [month],
                "exclude_separation": bool(exclude_separation),
                "_payroll_child_internal": True,
            },
            "rider_monthly",
        ))
    if "payment_binding" in targets:
        jobs.append((
            "payment_binding",
            "骑手支付绑定",
            {
                "cities": [city],
                "datasets": ["payment_binding"],
                "task_kind": "generate",
                "generation_target": "payment_binding",
                "start": start,
                "end": end,
                "months": [month],
                "_payroll_child_internal": True,
            },
            "payment_binding",
        ))
    if "rider_detail_next" in targets:
        n_start, n_end = _next_month_range(month)
        jobs.append((
            "rider_detail_next",
            "风神次月骑手详情",
            {
                "cities": [city],
                "datasets": ["rider_detail"],
                "start": n_start,
                "end": n_end,
                "months": [n_start[:7]],
                "exclude_separation": bool(exclude_separation),
                "_payroll_child_internal": True,
            },
            "rider_detail_next",
        ))

    if not jobs:
        return collected, per_target_seconds

    if log_cb:
        labels_str = "、".join(lbl for _, lbl, _, _ in jobs)
        log_cb(f"并行提交 {len(jobs)} 项实时数据源：{labels_str}", "INFO")
    if progress_cb:
        progress_cb(15, f"正在并行拉取 {len(jobs)} 项实时数据源…")

    completed_count = 0
    total_jobs = len(jobs)
    first_error: Exception | None = None

    with ThreadPoolExecutor(max_workers=total_jobs, thread_name_prefix="ft-live") as pool:
        future_map = {}
        for t_key, label, payload, key_override in jobs:
            ctx = contextvars.copy_context()
            fut = pool.submit(
                ctx.run,
                _submit_and_wait_download,
                manager,
                owner,
                label,
                payload,
                key_override,
                log_cb,
            )
            future_map[fut] = (t_key, label)

        for fut in as_completed(future_map):
            t_key, label = future_map[fut]
            try:
                part, elapsed = fut.result()
                with collect_lock:
                    for k, paths in part.items():
                        collected.setdefault(k, []).extend(paths)
                    per_target_seconds[t_key] = elapsed
                completed_count += 1
                if progress_cb:
                    pct = 15 + int((completed_count / total_jobs) * 50)
                    progress_cb(pct, f"已完成拉取 {completed_count}/{total_jobs} 项（最新：{label}）")
            except Exception as exc:
                if first_error is None:
                    first_error = exc

    if first_error is not None:
        raise first_error

    return collected, per_target_seconds


def _read_sheet_fast_df(
    wb_path: Path,
    sheet_name: str,
    header_row: int = 1,
    excel_reader: Any = None,
) -> pd.DataFrame:
    """Fast read-only worksheet reader using fastexcel + polars (zero pyarrow needed, ~0.4s on 35MB sheet)."""
    try:
        import fastexcel
        reader = excel_reader if excel_reader is not None else fastexcel.read_excel(str(wb_path))
        ws_fe = reader.load_sheet_by_name(sheet_name, header_row=max(0, header_row - 1), dtypes="string")
        pl_df = ws_fe.to_polars()
        return pd.DataFrame(pl_df.to_dict(as_series=False))
    except Exception:
        wb_ro = openpyxl.load_workbook(wb_path, read_only=True, data_only=True)
        try:
            if sheet_name not in wb_ro.sheetnames:
                return pd.DataFrame()
            ws = wb_ro[sheet_name]
            rows_iter = ws.iter_rows(min_row=header_row, values_only=True)
            raw_headers = next(rows_iter, None)
            if not raw_headers:
                return pd.DataFrame()
            headers = [_clean_text(h) or f"col_{i}" for i, h in enumerate(raw_headers, 1)]
            data_rows = [
                list(r)
                for r in rows_iter
                if any(v is not None and str(v).strip() != "" for v in r)
            ]
            return pd.DataFrame(data_rows, columns=headers) if data_rows else pd.DataFrame(columns=headers)
        finally:
            wb_ro.close()


_ROW_TAG_RE = re.compile(rb'<row\b[^>]*\br="(\d+)"[^>]*>.*?</row>|<row\b[^>]*\br="(\d+)"[^>]*/>', re.DOTALL)
_CELL_TAG_RE = re.compile(rb'<c\b([^>]*)>(.*?)</c>|<c\b([^>]*)/>', re.DOTALL)
_CELL_REF_RE = re.compile(rb'\br="([A-Z]+)(\d+)"')
_CELL_STYLE_RE = re.compile(rb'\bs="(\d+)"')
_FORMULA_TAG_RE = re.compile(rb'(<f\b[^>]*>)(.*?)(</f>)', re.DOTALL)
_SELECTION_TAG_RE = re.compile(rb'<selection\b[^>]*/>|<selection\b[^>]*>.*?</selection>', re.DOTALL)
_CALC_CHAIN_CT_RE = re.compile(rb'<Override[^>]+PartName="/xl/calcChain\.xml"[^>]*/>')
_CALC_CHAIN_REL_RE = re.compile(rb'<Relationship[^>]+Target="calcChain\.xml"[^>]*/>')


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - 64)
    return idx


def _parse_sample_row_xml(row_bytes: bytes) -> tuple[dict[int, str], dict[int, tuple[str, bool]]]:
    """Extract {col_idx: ' s="N"'} styles and {col_idx: (formula_text, is_array)} from a sample <row> XML."""
    import html as _html
    styles: dict[int, str] = {}
    formulas: dict[int, tuple[str, bool]] = {}
    for m in _CELL_TAG_RE.finditer(row_bytes):
        attrs = m.group(1) if m.group(1) is not None else (m.group(3) or b"")
        inner = m.group(2) or b""
        ref_m = _CELL_REF_RE.search(attrs)
        if not ref_m:
            continue
        col_idx = _col_letters_to_index(ref_m.group(1).decode("ascii"))
        st_m = _CELL_STYLE_RE.search(attrs)
        if st_m:
            styles[col_idx] = f' s="{st_m.group(1).decode("ascii")}"'
        if b"<f" in inner:
            f_m = _FORMULA_TAG_RE.search(inner)
            if f_m:
                f_open = f_m.group(1)
                f_body = _html.unescape(f_m.group(2).decode("utf-8", errors="replace")).strip()
                if f_body:
                    is_arr = b't="array"' in f_open
                    formulas[col_idx] = (f_body, is_arr)
    return styles, formulas


def _splice_source_sheet_xml_fast(
    orig_xml: bytes,
    sheet_spec: Any,
    df: pd.DataFrame,
    scratch_dir: Path,
) -> tuple[bytes, int]:
    """Replace rows >= data_start_row in a source worksheet XML using streaming deflate without openpyxl."""
    import zlib
    from openpyxl.utils import get_column_letter
    from fulltime_fast_writer import (
        _DIMENSION_RE,
        _SHEET_DATA_RE,
        _render_chunk_to_deflate,
        _sanitize_xml_member,
    )
    from fulltime_processor import _compile_formula_template

    sd_match = _SHEET_DATA_RE.search(orig_xml)
    if not sd_match:
        raise RuntimeError(f"无法定位工作表 {sheet_spec.name} 的 sheetData 节点")

    prefix = orig_xml[: sd_match.start()]
    suffix = orig_xml[sd_match.end() :]
    sd_body = sd_match.group(1) or b""

    start_row = int(sheet_spec.data_start_row)
    header_chunks: list[bytes] = []
    sample_row_bytes: bytes = b""
    for rm in _ROW_TAG_RE.finditer(sd_body):
        r_num = int((rm.group(1) or rm.group(2)).decode("ascii"))
        if r_num < start_row:
            header_chunks.append(rm.group(0))
        elif r_num == start_row:
            sample_row_bytes = rm.group(0)
            break
        else:
            break

    sample_styles, sample_formulas = _parse_sample_row_xml(sample_row_bytes) if sample_row_bytes else ({}, {})
    max_col = max(len(sheet_spec.headers), max(sample_styles.keys(), default=0), max(sample_formulas.keys(), default=0))

    # Match DataFrame columns identically to _write_dataframe_to_sheet
    df_norm_cols: dict[str, list[str]] = {}
    for c in df.columns:
        df_norm_cols.setdefault(_norm_header(c), []).append(c)
    df_exact_map = {_norm_header(c): c for c in df.columns}
    col_mapping: list[tuple[int, str]] = []
    seen_header_occ: dict[str, int] = {}
    for idx, header in enumerate(sheet_spec.headers, 1):
        if idx in sample_formulas or not header:
            continue
        norm_h = _norm_header(header)
        occ = seen_header_occ.get(norm_h, 0)
        seen_header_occ[norm_h] = occ + 1
        matched_col: str | None = None
        if occ == 0:
            if norm_h in df_norm_cols:
                matched_col = df_norm_cols[norm_h][0]
        else:
            dup_key = _norm_header(f"{header}.{occ}")
            if dup_key in df_exact_map:
                matched_col = df_exact_map[dup_key]
            elif norm_h in df_norm_cols and len(df_norm_cols[norm_h]) > occ:
                matched_col = df_norm_cols[norm_h][occ]
        if matched_col is not None:
            col_mapping.append((idx, matched_col))

    compiled_formulas: dict[int, tuple[list[str], bool]] = {}
    for col_idx, (f_body, is_arr) in sample_formulas.items():
        clean_f = f_body[1:] if f_body.startswith("=") else f_body
        compiled_formulas[col_idx] = (_compile_formula_template(clean_f, start_row), is_arr)

    data_col_map = {c: src for c, src in col_mapping}
    cols_data: list[list[Any]] = []
    col_letters: list[str] = []
    col_styles: list[str] = []
    formula_specs: list[tuple[str, str, list[str], bool]] = []
    all_col_order: list[tuple[int, str, int]] = []

    for col_idx in range(1, max_col + 1):
        col_l = get_column_letter(col_idx)
        s_attr = sample_styles.get(col_idx, "")
        if col_idx in compiled_formulas:
            parts, is_arr = compiled_formulas[col_idx]
            f_idx = len(formula_specs)
            formula_specs.append((col_l, s_attr, parts, is_arr))
            all_col_order.append((1, col_l, f_idx))
        elif col_idx in data_col_map:
            d_idx = len(cols_data)
            src_col = data_col_map[col_idx]
            cols_data.append(df[src_col].tolist())
            col_letters.append(col_l)
            col_styles.append(s_attr)
            all_col_order.append((0, col_l, d_idx))
        elif s_attr:
            e_idx = len(col_styles)
            col_styles.append(s_attr)
            all_col_order.append((2, col_l, e_idx))

    n_rows = len(df)
    last_row = max(start_row - 1, start_row + n_rows - 1)
    dim_ref = f'A1:{get_column_letter(max(1, max_col))}{max(1, last_row)}'.encode("ascii")
    if _DIMENSION_RE.search(prefix):
        prefix = _DIMENSION_RE.sub(b'<dimension ref="' + dim_ref + b'"/>', prefix, count=1)

    prefix = _SELECTION_TAG_RE.sub(b"", prefix)
    suffix = _SELECTION_TAG_RE.sub(b"", suffix)

    if n_rows > 0:
        tmp_bin = scratch_dir / f"chunk_{abs(hash(sheet_spec.name))}.bin"
        _render_chunk_to_deflate(
            cols_data,
            col_letters,
            col_styles,
            formula_specs,
            all_col_order,
            start_row,
            str(tmp_bin),
        )
        decomp = zlib.decompressobj(-15)
        rows_xml = decomp.decompress(tmp_bin.read_bytes()) + decomp.flush()
        tmp_bin.unlink(missing_ok=True)
    else:
        rows_xml = b""

    new_xml = prefix + b"<sheetData>" + b"".join(header_chunks) + rows_xml + b"</sheetData>" + suffix
    new_xml = _sanitize_xml_member("xl/worksheets/sheet_fast.xml", new_xml)
    return new_xml, n_rows


def _rewrite_formula_bytes_in_sheet(xml_bytes: bytes, rename_map: dict[str, str]) -> bytes | None:
    """Rewrite cross-sheet formula references inside <f> tags only if an old sheet name appears."""
    import html as _html
    from fulltime_processor import rewrite_formula_sheet_refs

    if not rename_map:
        return None
    if not any(old.encode("utf-8") in xml_bytes for old in rename_map):
        return None

    changed = False

    def _repl(m: re.Match) -> bytes:
        nonlocal changed
        raw_text = _html.unescape(m.group(2).decode("utf-8", errors="replace"))
        updated = rewrite_formula_sheet_refs(raw_text, rename_map)
        if updated != raw_text:
            changed = True
            escaped = (
                updated.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )
            return m.group(1) + escaped.encode("utf-8") + m.group(3)
        return m.group(0)

    out = _FORMULA_TAG_RE.sub(_repl, xml_bytes)
    return out if changed else None


def _rewrite_workbook_xml_sheet_names(wb_xml: bytes, rename_map: dict[str, str]) -> bytes:
    """Update <sheet name="OLD" .../> attributes in xl/workbook.xml."""
    import xml.etree.ElementTree as ET

    if not rename_map:
        return wb_xml
    ns_main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ET.register_namespace("", ns_main)
    ET.register_namespace("r", ns_rel)
    root = ET.fromstring(wb_xml)
    for sheet_el in root.findall(f".//{{{ns_main}}}sheet"):
        old_n = sheet_el.attrib.get("name", "")
        if old_n in rename_map:
            sheet_el.attrib["name"] = rename_map[old_n]
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _patch_delivery_income_xml_fast(
    orig_xml: bytes,
    *,
    header_row: int,
    updates: dict[int, list[tuple[int, str]]],
    header_additions: list[tuple[int, str]],
    rename_map: dict[str, str],
) -> bytes:
    """Surgically update specific cells (是否异常 / 蓝橙离职流程备注) in 配送所得表 XML."""
    import xml.etree.ElementTree as ET
    from openpyxl.utils import get_column_letter
    from fulltime_fast_writer import _sanitize_xml_member

    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ET.register_namespace("", ns)
    ET.register_namespace("r", ns_rel)

    root = ET.fromstring(orig_xml)
    sheet_data = root.find(f"{{{ns}}}sheetData")
    if sheet_data is None:
        return orig_xml

    row_map: dict[int, ET.Element] = {}
    for row_el in sheet_data.findall(f"{{{ns}}}row"):
        r_attr = row_el.attrib.get("r")
        if r_attr and r_attr.isdigit():
            row_map[int(r_attr)] = row_el

    def _set_inline_str(row_el: ET.Element, row_idx: int, col_idx: int, value: str) -> None:
        col_l = get_column_letter(col_idx)
        target_ref = f"{col_l}{row_idx}"
        target_cell = None
        insert_pos = len(row_el)
        for pos, c_el in enumerate(row_el):
            c_ref = c_el.attrib.get("r", "")
            if c_ref == target_ref:
                target_cell = c_el
                break
            m_col = "".join(ch for ch in c_ref if ch.isalpha())
            if m_col and _col_letters_to_index(m_col) > col_idx and insert_pos == len(row_el):
                insert_pos = pos
        if target_cell is None:
            target_cell = ET.Element(f"{{{ns}}}c", {"r": target_ref})
            row_el.insert(insert_pos, target_cell)
        # Preserve existing style 's' attribute, replace content with inlineStr
        saved_style = target_cell.attrib.get("s")
        target_cell.attrib.clear()
        target_cell.attrib["r"] = target_ref
        if saved_style is not None:
            target_cell.attrib["s"] = saved_style
        for child in list(target_cell):
            target_cell.remove(child)
        if value:
            target_cell.attrib["t"] = "inlineStr"
            is_el = ET.SubElement(target_cell, f"{{{ns}}}is")
            t_el = ET.SubElement(is_el, f"{{{ns}}}t")
            if value[0] in (" ", "\t", "\n") or value[-1] in (" ", "\t", "\n"):
                t_el.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            t_el.text = value

    if header_additions and header_row in row_map:
        h_el = row_map[header_row]
        for col_idx, h_text in header_additions:
            _set_inline_str(h_el, header_row, col_idx, h_text)

    for r_idx, cell_pairs in updates.items():
        r_el = row_map.get(r_idx)
        if r_el is None:
            continue
        for col_idx, text_val in cell_pairs:
            _set_inline_str(r_el, r_idx, col_idx, text_val)

    # Strip <selection> inside <sheetViews>
    for sv in root.findall(f".//{{{ns}}}sheetView"):
        for sel in list(sv.findall(f"{{{ns}}}selection")):
            sv.remove(sel)

    out_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    if rename_map:
        rewritten = _rewrite_formula_bytes_in_sheet(out_bytes, rename_map)
        if rewritten is not None:
            out_bytes = rewritten
    return _sanitize_xml_member("xl/worksheets/delivery_income.xml", out_bytes)


def _refresh_workbook_zip_fast(
    *,
    wb_path: Path,
    out_target: Path,
    city: str,
    month: str,
    req_targets: list[str],
    frames: dict[str, pd.DataFrame],
    stamp: str,
    log: Callable[[str, str], None],
    report_progress: Callable[[int, str], None],
) -> tuple[dict[str, int], dict[str, str], dict[str, Any] | None]:
    """Zero-copy ZIP-level surgical workbook refresh (avoids openpyxl full load/save of untouched giant sheets)."""
    import tempfile
    import zipfile
    from fulltime_fast_writer import _is_broken_comment_member, _sanitize_xml_member
    from payroll_fast_sheets import _resolve_sheet_zip_paths, copy_raw_zip_member
    from workbook_policy import compression

    t_spec = time.perf_counter()
    spec = inspect_fulltime_template(wb_path, city=city)
    log(f"工作簿结构识别完成（耗时 {time.perf_counter() - t_spec:.2f}s）", "INFO")

    scratch_dir = Path(tempfile.mkdtemp(prefix="ft_zip_refresh_", dir=str(out_target.parent)))
    refreshed_sheets: dict[str, int] = {}
    bases_to_rename: list[str] = []
    modified_members: dict[str, bytes] = {}
    abnormal_summary: dict[str, Any] | None = None

    try:
        with zipfile.ZipFile(wb_path, "r") as zf:
            sheet_zip_paths = _resolve_sheet_zip_paths(zf)
            all_sheetnames = list(sheet_zip_paths.keys())

            # 1. 流式直写勾选的实时底表 XML
            t_sheets = time.perf_counter()
            report_progress(76, "正在流式直写勾选的实时底表…")
            for role_key in ("rider_monthly", "payment_binding", "rider_detail_next"):
                if role_key not in req_targets:
                    continue
                s_spec = next((s for s in spec.source_sheets if s.role == role_key and s.name in sheet_zip_paths), None)
                if s_spec is None:
                    log(f"当前工作簿不含「{TARGET_LABELS_CN[role_key]}」对应底表，已跳过", "WARN")
                    continue
                raw_df = frames.get(role_key, pd.DataFrame())
                if raw_df is None or raw_df.empty:
                    log(f"「{TARGET_LABELS_CN[role_key]}」未获取到有效数据（0 行），保留原表内容未覆盖", "WARN")
                    continue
                coerced_df = _coerce_source_dataframe_types(role_key, raw_df)
                zpath = sheet_zip_paths[s_spec.name]
                orig_xml = zf.read(zpath)
                new_xml, cnt = _splice_source_sheet_xml_fast(orig_xml, s_spec, coerced_df, scratch_dir)
                modified_members[zpath] = new_xml
                refreshed_sheets[s_spec.name] = cnt
                base_name = TARGET_TO_SHEET_BASE[role_key]
                if base_name not in bases_to_rename:
                    bases_to_rename.append(base_name)
                log(f"已直写底表「{s_spec.name}」：{cnt} 行", "INFO")
            if refreshed_sheets:
                log(f"底表流式直写阶段完成（耗时 {time.perf_counter() - t_sheets:.2f}s）", "INFO")

            # 2. 计算 MMDD 日期后缀重命名映射
            rename_map: dict[str, str] = {}
            if bases_to_rename and re.fullmatch(r"\d{4}", stamp):
                for sn in all_sheetnames:
                    for base in bases_to_rename:
                        if sn == base or re.fullmatch(rf"{re.escape(base)}\d{{4}}", sn):
                            new_name = f"{base}{stamp}"
                            if sn != new_name and new_name not in all_sheetnames:
                                rename_map[sn] = new_name
                            break
            if rename_map:
                modified_members["xl/workbook.xml"] = _rewrite_workbook_xml_sheet_names(
                    zf.read("xl/workbook.xml"), rename_map
                )
                log(
                    f"实时底表已更新日期后缀 {stamp}："
                    + ", ".join(f"{k}→{v}" for k, v in rename_map.items()),
                    "INFO",
                )

            # 3. 精准重算并更新 配送所得表 的「是否异常」与「蓝橙离职流程备注」
            need_abn_refresh = ("rider_detail_next" in req_targets) or ("lcmdr_exit_live" in req_targets)
            income_zpath: str | None = None
            if need_abn_refresh:
                t_abn = time.perf_counter()
                report_progress(85, "正在高速重算「是否异常」与蓝橙离职备注…")
                income_spec = next(
                    (s for s in spec.summary_sheets if s.role == "delivery_income" and s.name in sheet_zip_paths),
                    None,
                )
                if income_spec is not None:
                    income_zpath = sheet_zip_paths[income_spec.name]
                    fe_reader = None
                    try:
                        import fastexcel
                        fe_reader = fastexcel.read_excel(str(wb_path))
                    except Exception:
                        fe_reader = None
                    inc_df = _read_sheet_fast_df(wb_path, income_spec.name, income_spec.header_row, excel_reader=fe_reader)
                    headers = [_clean_text(c) for c in inc_df.columns]
                    norm_h = [_norm_header(h) for h in headers]

                    def _find_col_idx(pred) -> int | None:
                        return next((i for i, (h, nh) in enumerate(zip(headers, norm_h), 1) if pred(h, nh)), None)

                    team_c = (
                        _find_col_idx(lambda h, nh: any(k in nh for k in ("团队名称", "站点名称", "所属站点")) and "id" not in nh)
                        or _find_col_idx(lambda h, nh: nh in ("站点", "团队") or ("站点" in nh and "id" not in nh))
                    )
                    rid_c = _find_col_idx(lambda h, nh: ("骑手" in nh or "人员" in nh) and "id" in nh) or _find_col_idx(lambda h, nh: nh == "id")
                    name_c = _find_col_idx(lambda h, nh: any(k in nh for k in ("骑手姓名", "骑手名称", "姓名"))) or _find_col_idx(lambda h, nh: nh == "骑手")
                    abn_c = _find_col_idx(lambda h, nh: nh == "是否异常")
                    rem_c = _find_col_idx(lambda h, nh: nh == "蓝橙离职流程备注")

                    roster: list[dict[str, str]] = []
                    row_refs: list[tuple[int, str, str]] = []
                    seen: set[tuple[str, str]] = set()
                    start_offset = max(0, int(income_spec.data_start_row) - int(income_spec.header_row) - 1)
                    if rid_c is not None and not inc_df.empty:
                        rid_vals = inc_df.iloc[:, rid_c - 1].tolist()
                        team_vals = inc_df.iloc[:, team_c - 1].tolist() if team_c else [""] * len(rid_vals)
                        name_vals = inc_df.iloc[:, name_c - 1].tolist() if name_c else [""] * len(rid_vals)
                        rem_vals = inc_df.iloc[:, rem_c - 1].tolist() if rem_c else [""] * len(rid_vals)
                        for idx_in_df in range(start_offset, len(rid_vals)):
                            r_excel = int(income_spec.header_row) + 1 + idx_in_df
                            rid = _norm_rider_id(rid_vals[idx_in_df])
                            if not rid:
                                continue
                            team = _clean_text(team_vals[idx_in_df])
                            name = _clean_text(name_vals[idx_in_df])
                            old_rem = _clean_text(rem_vals[idx_in_df])
                            row_refs.append((r_excel, rid, old_rem))
                            if (team, rid) not in seen:
                                seen.add((team, rid))
                                roster.append({"team": team, "rider_id": rid, "rider_name": name})

                    if roster:
                        frames_for_abn: dict[str, pd.DataFrame] = {}
                        curr_spec = next(
                            (s for s in spec.source_sheets if s.role == "rider_detail_curr" and s.name in sheet_zip_paths),
                            None,
                        )
                        if curr_spec is not None:
                            frames_for_abn["rider_detail"] = _read_sheet_fast_df(
                                wb_path, curr_spec.name, curr_spec.header_row, excel_reader=fe_reader
                            )
                        if "rider_detail_next" in frames and not frames["rider_detail_next"].empty:
                            frames_for_abn["rider_detail_next"] = frames["rider_detail_next"]
                        else:
                            next_spec = next(
                                (s for s in spec.source_sheets if s.role == "rider_detail_next" and s.name in sheet_zip_paths),
                                None,
                            )
                            if next_spec is not None:
                                frames_for_abn["rider_detail_next"] = _read_sheet_fast_df(
                                    wb_path, next_spec.name, next_spec.header_row, excel_reader=fe_reader
                                )

                        has_fresh_exit = "lcmdr_exit_live" in req_targets
                        if has_fresh_exit:
                            for lo_k in LANORANGE_EXIT_DATASETS:
                                if lo_k in frames and not frames[lo_k].empty:
                                    frames_for_abn[lo_k] = frames[lo_k]
                            if "lcmdr_exit_batch" in frames and not frames["lcmdr_exit_batch"].empty:
                                frames_for_abn["lcmdr_exit_batch"] = frames["lcmdr_exit_batch"]

                        abn_info = compute_abnormal_and_exit_remarks(roster, frames_for_abn, month=month)
                        by_rid = abn_info["by_rid"]

                        header_additions: list[tuple[int, str]] = []
                        next_col = len(headers) + 1
                        if not abn_c:
                            abn_c = next_col
                            next_col += 1
                            header_additions.append((abn_c, "是否异常"))
                        if not rem_c:
                            rem_c = next_col
                            header_additions.append((rem_c, "蓝橙离职流程备注"))

                        updates: dict[int, list[tuple[int, str]]] = {}
                        updated_rows = 0
                        for r_idx, rid, old_rem in row_refs:
                            rec = by_rid.get(rid)
                            if not rec:
                                continue
                            if has_fresh_exit:
                                updates[r_idx] = [
                                    (abn_c, rec["abnormal_status"]),
                                    (rem_c, rec["exit_remark"]),
                                ]
                            else:
                                status_val = rec["abnormal_status"]
                                if status_val.startswith("异常") and old_rem:
                                    status_val = "异常-有离职流程"
                                updates[r_idx] = [(abn_c, status_val)]
                            updated_rows += 1

                        modified_members[income_zpath] = _patch_delivery_income_xml_fast(
                            zf.read(income_zpath),
                            header_row=income_spec.header_row,
                            updates=updates,
                            header_additions=header_additions,
                            rename_map=rename_map,
                        )
                        abnormal_summary = {
                            "latest_date_n": abn_info["latest_date_n"],
                            "counts": abn_info["counts"],
                            "updated_rows": updated_rows,
                            "exit_refreshed": has_fresh_exit,
                        }
                        log(
                            f"已刷新「{income_spec.name}」异常与离职备注（最新有单日 N={abn_info['latest_date_n'] or '无'}，"
                            f"更新 {updated_rows} 行，重点预警 {abn_info['counts']['abnormal_no_exit']} 人，耗时 {time.perf_counter() - t_abn:.2f}s）",
                            "INFO",
                        )

            # 4. 仅对非纯数据底表扫描跨表公式引用（跳过 59MB/35MB 等纯数据表，直接零拷贝）
            _pure_data_prefixes = (
                "风神骑手账单", "骑手支付绑定", "骑手详情", "有效出勤天",
                "问题单", "违规索赔", "骑手考勤", "全城送订单", "配送单", "考核配送明细", "线上内推",
            )
            if rename_map:
                for sn, zpath in sheet_zip_paths.items():
                    if zpath in modified_members:
                        continue
                    if any(sn == p or sn.startswith(p) for p in _pure_data_prefixes):
                        continue
                    rewritten = _rewrite_formula_bytes_in_sheet(zf.read(zpath), rename_map)
                    if rewritten is not None:
                        modified_members[zpath] = _sanitize_xml_member(zpath, rewritten)

            # 5. ZIP 零拷贝封装：未修改的大表直接原始字节拷贝，仅压缩写入已修改成员
            t_pack = time.perf_counter()
            report_progress(93, "正在零拷贝封装保存更新后的工作簿…")
            drop_calc_chain = bool(modified_members)
            tmp_out = scratch_dir / f"{out_target.stem}_zipfast.xlsx"
            with zipfile.ZipFile(tmp_out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zout:
                for info in zf.infolist():
                    name = info.filename
                    if _is_broken_comment_member(name):
                        continue
                    if drop_calc_chain and name == "xl/calcChain.xml":
                        continue
                    if name in modified_members:
                        zout.writestr(name, modified_members[name])
                    elif drop_calc_chain and name == "[Content_Types].xml":
                        raw = _CALC_CHAIN_CT_RE.sub(b"", _sanitize_xml_member(name, zf.read(name)))
                        zout.writestr(name, raw)
                    elif drop_calc_chain and name == "xl/_rels/workbook.xml.rels":
                        raw = _CALC_CHAIN_REL_RE.sub(b"", _sanitize_xml_member(name, zf.read(name)))
                        zout.writestr(name, raw)
                    else:
                        copy_raw_zip_member(zf, zout, info)

            shutil.move(str(tmp_out), str(out_target))
            log(f"ZIP 零拷贝封装保存完成（耗时 {time.perf_counter() - t_pack:.2f}s）", "INFO")

        return refreshed_sheets, rename_map, abnormal_summary
    finally:
        shutil.rmtree(scratch_dir, ignore_errors=True)


def _worksheet_to_dataframe(ws, header_row: int = 1, data_start_row: int = 2) -> pd.DataFrame:
    """Read an openpyxl worksheet into a DataFrame (values only, skipping formula cells)."""
    max_col = ws.max_column or 0
    max_row = ws.max_row or 0
    if max_col == 0 or max_row < data_start_row:
        return pd.DataFrame()
    headers = [_clean_text(ws.cell(row=header_row, column=c).value) or f"col_{c}" for c in range(1, max_col + 1)]
    rows: list[list[Any]] = []
    for r in range(data_start_row, max_row + 1):
        vals = [ws.cell(row=r, column=c).value for c in range(1, max_col + 1)]
        if any(v is not None and str(v).strip() != "" for v in vals):
            rows.append(vals)
    if not rows:
        return pd.DataFrame(columns=headers)
    return pd.DataFrame(rows, columns=headers)


def _extract_delivery_income_roster(ws, header_row: int, data_start_row: int) -> tuple[
    list[dict[str, str]],
    list[tuple[int, str, str]],
    dict[str, int],
]:
    """Extract (roster_for_abn, [(row_idx, rid, existing_remark)], col_map) from 配送所得表."""
    max_col = ws.max_column or 0
    headers = [_clean_text(ws.cell(row=header_row, column=c).value) for c in range(1, max_col + 1)]
    norm_h = [_norm_header(h) for h in headers]

    def _find(pred) -> int | None:
        return next((i for i, (h, nh) in enumerate(zip(headers, norm_h), 1) if pred(h, nh)), None)

    team_c = (
        _find(lambda h, nh: any(k in nh for k in ("团队名称", "站点名称", "所属站点")) and "id" not in nh)
        or _find(lambda h, nh: nh in ("站点", "团队") or ("站点" in nh and "id" not in nh))
    )
    rid_c = _find(lambda h, nh: ("骑手" in nh or "人员" in nh) and "id" in nh) or _find(lambda h, nh: nh == "id")
    name_c = _find(lambda h, nh: any(k in nh for k in ("骑手姓名", "骑手名称", "姓名"))) or _find(lambda h, nh: nh == "骑手")
    abn_c = _find(lambda h, nh: nh == "是否异常")
    rem_c = _find(lambda h, nh: nh == "蓝橙离职流程备注")

    roster: list[dict[str, str]] = []
    row_refs: list[tuple[int, str, str]] = []
    seen: set[tuple[str, str]] = set()

    for r in range(data_start_row, (ws.max_row or 0) + 1):
        rid = _norm_rider_id(ws.cell(row=r, column=rid_c).value) if rid_c else ""
        if not rid:
            continue
        team = _clean_text(ws.cell(row=r, column=team_c).value) if team_c else ""
        name = _clean_text(ws.cell(row=r, column=name_c).value) if name_c else ""
        old_rem = _clean_text(ws.cell(row=r, column=rem_c).value) if rem_c else ""
        row_refs.append((r, rid, old_rem))
        if (team, rid) not in seen:
            seen.add((team, rid))
            roster.append({"team": team, "rider_id": rid, "rider_name": name})

    col_map: dict[str, int] = {}
    if abn_c:
        col_map["abnormal"] = abn_c
    if rem_c:
        col_map["remark"] = rem_c
    return roster, row_refs, col_map


def refresh_fulltime_live_sheets(
    *,
    owner: str,
    city: str,
    month: str,
    workbook_path: str | Path,
    targets: list[str] | tuple[str, ...] | None = None,
    output_path: str | Path | None = None,
    backup_dir: str | Path | None = None,
    exclude_separation: bool = True,
    date_suffix: str | None = None,
    source_files_override: dict[str, list[Path]] | None = None,
    log_cb: Callable[[str, str], None] | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
) -> dict[str, Any]:
    """Refresh selected live datasets in-place on a full-time payroll workbook.

    Preserves all manual sheets, manual columns, and formulas, updates ``MMDD`` suffixes on
    refreshed live source sheets, rewrites cross-sheet formulas, and refreshes ``是否异常``
    and ``蓝橙离职流程备注`` on ``配送所得表``.
    """
    t_start = time.perf_counter()

    def log(msg: str, lvl: str = "INFO") -> None:
        if log_cb:
            log_cb(msg, lvl)

    def report_progress(pct: int, stage: str) -> None:
        if progress_cb:
            progress_cb(pct, stage)

    wb_path = Path(workbook_path).resolve()
    if not wb_path.is_file():
        raise SourceError(f"未找到目标工资表文件：{wb_path.name}")

    req_targets = [t for t in (targets or LIVE_REFRESH_TARGETS) if t in LIVE_REFRESH_TARGETS]
    if not req_targets:
        raise SourceError("请至少勾选 1 项需要刷新的实时数据")

    report_progress(8, "正在备份原工资表并准备拉取实时数据…")
    out_target = Path(output_path).resolve() if output_path else wb_path
    backup_path: Path | None = None
    if out_target == wb_path:
        b_dir = Path(backup_dir) if backup_dir else (wb_path.parent / "_refresh_backups")
        b_dir.mkdir(parents=True, exist_ok=True)
        ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = b_dir / f"{wb_path.stem}_pre_refresh_{ts}{wb_path.suffix}"
        shutil.copy2(wb_path, backup_path)
        log(f"已留存刷新前备份：{backup_path.name}", "INFO")

    # 1. 并行拉取（或使用测试注入的）最新实时数据
    t_fetch_start = time.perf_counter()
    per_target_seconds: dict[str, float] = {}
    if source_files_override is not None:
        source_files = source_files_override
    else:
        source_files, per_target_seconds = _download_live_targets(
            owner=owner,
            city=city,
            month=month,
            targets=req_targets,
            exclude_separation=exclude_separation,
            log_cb=log_cb,
            progress_cb=progress_cb,
        )
    fetch_seconds = round(time.perf_counter() - t_fetch_start, 2)
    log(f"全部实时数据源拉取阶段结束，耗时 {fetch_seconds:.1f}s", "INFO")

    t_write_start = time.perf_counter()
    report_progress(70, "正在高速解析最新实时数据源…")
    t_parse = time.perf_counter()
    frames = _load_source_frames(source_files)
    for k_norm in ("rider_monthly", "rider_detail_next"):
        if k_norm in frames and not frames[k_norm].empty:
            frames[k_norm] = _normalize_df_station_parens(frames[k_norm])
    parsed_parts = [f"{k}={len(v)}行" for k, v in frames.items()]
    log(
        f"源文件解析完成（耗时 {time.perf_counter() - t_parse:.2f}s"
        + (f"：{', '.join(parsed_parts)}" if parsed_parts else "")
        + "）",
        "INFO",
    )

    stamp = date_suffix or dt.datetime.now().strftime("%m%d")
    refreshed_sheets: dict[str, int] = {}
    renamed_live: dict[str, str] = {}
    abnormal_summary: dict[str, Any] | None = None

    # 2. 优先走 ZIP 级零拷贝直改引擎（132s → 4~8s）；若遇到特殊工作簿格式自动回退 openpyxl 路径
    try:
        refreshed_sheets, renamed_live, abnormal_summary = _refresh_workbook_zip_fast(
            wb_path=wb_path,
            out_target=out_target,
            city=city,
            month=month,
            req_targets=req_targets,
            frames=frames,
            stamp=stamp,
            log=log,
            report_progress=report_progress,
        )
    except Exception as fast_exc:
        log(f"ZIP 直改引擎触发安全回退（{type(fast_exc).__name__}: {fast_exc}），切换标准回写模式", "WARN")
        spec = inspect_fulltime_template(wb_path, city=city)
        wb = openpyxl.load_workbook(wb_path)
        refreshed_sheets = {}
        bases_to_rename: list[str] = []
        fast_writer = FulltimeFastSheetWriter(scratch_root=out_target.parent / ".fast_ws_refresh_tmp")
        abnormal_summary = None
        renamed_live = {}
        try:
            report_progress(78, "正在原位回写实时底表…")
            for role_key in ("rider_monthly", "payment_binding", "rider_detail_next"):
                if role_key not in req_targets:
                    continue
                s_spec = next((s for s in spec.source_sheets if s.role == role_key and s.name in wb.sheetnames), None)
                if s_spec is None:
                    log(f"当前工作簿不含「{TARGET_LABELS_CN[role_key]}」对应底表，已跳过", "WARN")
                    continue
                raw_df = frames.get(role_key, pd.DataFrame())
                if raw_df is None or raw_df.empty:
                    log(f"「{TARGET_LABELS_CN[role_key]}」未获取到有效数据（0 行），保留原表内容未覆盖", "WARN")
                    continue
                coerced_df = _coerce_source_dataframe_types(role_key, raw_df)
                cnt = _write_dataframe_to_sheet(wb[s_spec.name], s_spec, coerced_df, fast_writer=fast_writer)
                refreshed_sheets[s_spec.name] = cnt
                base_name = TARGET_TO_SHEET_BASE[role_key]
                if base_name not in bases_to_rename:
                    bases_to_rename.append(base_name)
                log(f"已刷新底表「{s_spec.name}」：{cnt} 行", "INFO")

            if bases_to_rename:
                renamed_live = apply_live_sheet_date_suffix(wb, stamp, target_bases=tuple(bases_to_rename))
                for old_n, new_n in renamed_live.items():
                    if old_n in fast_writer._staged:
                        fast_writer._staged[new_n] = fast_writer._staged.pop(old_n)
                if renamed_live:
                    log(
                        f"实时底表已更新日期后缀 {stamp}："
                        + ", ".join(f"{k}→{v}" for k, v in renamed_live.items()),
                        "INFO",
                    )

            need_abn_refresh = ("rider_detail_next" in req_targets) or ("lcmdr_exit_live" in req_targets)
            if need_abn_refresh:
                report_progress(88, "正在重算「是否异常」与蓝橙离职备注…")
                income_spec = next((s for s in spec.summary_sheets if s.role == "delivery_income" and s.name in wb.sheetnames), None)
                if income_spec is not None:
                    inc_ws = wb[income_spec.name]
                    roster, row_refs, col_map = _extract_delivery_income_roster(
                        inc_ws, income_spec.header_row, income_spec.data_start_row
                    )
                    if roster:
                        frames_for_abn: dict[str, pd.DataFrame] = {}
                        curr_spec = next((s for s in spec.source_sheets if s.role == "rider_detail_curr" and s.name in wb.sheetnames), None)
                        if curr_spec is not None:
                            frames_for_abn["rider_detail"] = _worksheet_to_dataframe(
                                wb[curr_spec.name], curr_spec.header_row, curr_spec.data_start_row
                            )
                        if "rider_detail_next" in frames and not frames["rider_detail_next"].empty:
                            frames_for_abn["rider_detail_next"] = frames["rider_detail_next"]
                        else:
                            next_spec = next((s for s in spec.source_sheets if s.role == "rider_detail_next"), None)
                            next_sheet_name = renamed_live.get(next_spec.name, next_spec.name) if next_spec else None
                            if next_sheet_name and next_sheet_name in wb.sheetnames and next_spec is not None:
                                frames_for_abn["rider_detail_next"] = _worksheet_to_dataframe(
                                    wb[next_sheet_name], next_spec.header_row, next_spec.data_start_row
                                )
                        has_fresh_exit = "lcmdr_exit_live" in req_targets
                        if has_fresh_exit:
                            for lo_k in LANORANGE_EXIT_DATASETS:
                                if lo_k in frames and not frames[lo_k].empty:
                                    frames_for_abn[lo_k] = frames[lo_k]
                            if "lcmdr_exit_batch" in frames and not frames["lcmdr_exit_batch"].empty:
                                frames_for_abn["lcmdr_exit_batch"] = frames["lcmdr_exit_batch"]
                        abn_info = compute_abnormal_and_exit_remarks(roster, frames_for_abn, month=month)
                        by_rid = abn_info["by_rid"]
                        abn_col = col_map.get("abnormal")
                        rem_col = col_map.get("remark")
                        if not abn_col:
                            abn_col = (inc_ws.max_column or 0) + 1
                            inc_ws.cell(row=income_spec.header_row, column=abn_col, value="是否异常")
                        if not rem_col:
                            rem_col = (inc_ws.max_column or 0) + 1
                            inc_ws.cell(row=income_spec.header_row, column=rem_col, value="蓝橙离职流程备注")
                        updated_rows = 0
                        for r_idx, rid, old_rem in row_refs:
                            rec = by_rid.get(rid)
                            if not rec:
                                continue
                            if has_fresh_exit:
                                inc_ws.cell(row=r_idx, column=abn_col, value=rec["abnormal_status"])
                                inc_ws.cell(row=r_idx, column=rem_col, value=rec["exit_remark"])
                            else:
                                status_val = rec["abnormal_status"]
                                if status_val.startswith("异常") and old_rem:
                                    status_val = "异常-有离职流程"
                                inc_ws.cell(row=r_idx, column=abn_col, value=status_val)
                            updated_rows += 1
                        abnormal_summary = {
                            "latest_date_n": abn_info["latest_date_n"],
                            "counts": abn_info["counts"],
                            "updated_rows": updated_rows,
                            "exit_refreshed": has_fresh_exit,
                        }
                        log(
                            f"已刷新「{income_spec.name}」异常与离职备注（最新有单日 N={abn_info['latest_date_n'] or '无'}，"
                            f"更新 {updated_rows} 行，重点预警 {abn_info['counts']['abnormal_no_exit']} 人）",
                            "INFO",
                        )

            for s_name in wb.sheetnames:
                sv = wb[s_name].sheet_view
                if sv is not None:
                    sv.selection = []

            report_progress(95, "正在保存更新后的工资表…")
            fast_writer.save_workbook(wb, out_target)
            wb.close()
        finally:
            fast_writer.cleanup()

    write_seconds = round(time.perf_counter() - t_write_start, 2)
    total_seconds = round(time.perf_counter() - t_start, 2)
    log(
        f"工作簿回写与保存完成（回写 {write_seconds:.1f}s，总耗时 {total_seconds:.1f}s）",
        "SUCCESS",
    )
    report_progress(100, "实时数据刷新完成")

    refreshed_labels = [TARGET_LABELS_CN.get(t, t) for t in req_targets]
    summary_text = f"已刷新 {', '.join(refreshed_labels)}（日期后缀 {stamp}）"
    return {
        "success": True,
        "output_file": str(out_target),
        "filename": out_target.name,
        "backup_file": str(backup_path) if backup_path else "",
        "date_suffix": stamp,
        "targets": req_targets,
        "refreshed_sheets": refreshed_sheets,
        "renamed_sheets": renamed_live,
        "abnormal_summary": abnormal_summary,
        "timing": {
            "fetch_seconds": fetch_seconds,
            "write_seconds": write_seconds,
            "total_seconds": total_seconds,
            "per_target_seconds": per_target_seconds,
        },
        "summary": summary_text,
    }
