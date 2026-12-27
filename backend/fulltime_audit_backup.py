"""Cleaned monthly audit & source deliverables saved in `{output_dir}/核算数据源/` alongside full-time payroll workbooks.

All files in `{target_dir}/核算数据源/` follow the unified `{M}月{名称}{MMDD}` naming convention:
1. `{M}月配送单{MMDD}.csv`      — UTF-8-BOM CSV (split at 900k rows), cleaned delivery fee rows
2. `{M}月骑手考勤{MMDD}.csv`    — UTF-8-BOM CSV (split at 900k rows), full-month cleaned rider attendance
3. `{M}月运单详情{MMDD}.csv`    — UTF-8-BOM CSV (split at 900k rows), full-month cleaned waybills
4. `{M}月问题单明细{MMDD}.xlsx` — Multi-sheet styled Excel workbook (剔除看板 + 差评/投诉/物流责/不准时单等)
5. `{M}月问题单汇总{MMDD}.xlsx` — Single-sheet styled summary Excel workbook (工作表「问题单汇总」)
6. All remaining raw checklist files (月度UB账单、违规扣款、骑手详情、骑手支付绑定、欺诈单、蓝橙档案/离职等)
"""
from __future__ import annotations

import datetime as dt
import gc
import hashlib
import io
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
from typing import Any, Callable

import pandas as pd

EXCEL_SAFE_SPLIT_ROWS = 900_000
_XLSX_WRITE_BATCH_ROWS = 50_000

_ID_COL_EXACT = frozenset({
    "运单号", "运单id", "运单ID", "订单号", "配送单号",
    "骑手ID", "骑手id", "团队ID", "团队id", "站点ID", "站点id",
    "加盟商ID", "加盟商id", "门店ID", "门店id",
})
_DATE_ONLY_COL_KEYWORDS = ("账单时间", "考勤日期", "日期")
_DATETIME_COL_KEYWORDS = ("业务交易时间", "创建时间", "完成时间", "下单时间", "交易时间")
_NUM_STR_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$")


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _cleanup_split_variants(base_path: Path) -> None:
    stem, suf = base_path.stem, base_path.suffix
    _safe_unlink(base_path)
    if base_path.parent.is_dir():
        for pat in (f"{stem}-[0-9]*{suf}", f"{stem}_第*部分{suf}"):
            for old in base_path.parent.glob(pat):
                _safe_unlink(old)
        for stale in base_path.parent.glob(f".{stem}*{suf}.*.part"):
            _safe_unlink(stale)


def _xlsx_workbook_options() -> dict[str, Any]:
    return {
        "constant_memory": True,
        "strings_to_numbers": False,
        "strings_to_urls": False,
        "strings_to_formulas": False,
        "nan_inf_to_errors": True,
        "use_zip64": True,
    }


def _dedup_columns(df: pd.DataFrame) -> pd.DataFrame:
    seen: dict[str, int] = {}
    new_cols: list[str] = []
    changed = False
    for c in df.columns:
        c_str = str(c).strip()
        if c_str in seen:
            seen[c_str] += 1
            new_cols.append(f"{c_str}_{seen[c_str]}")
            changed = True
        else:
            seen[c_str] = 0
            new_cols.append(c_str)
            if c_str != c:
                changed = True
    if changed:
        out = df.copy()
        out.columns = new_cols
        return out
    return df


def _is_id_col(col_name: str) -> bool:
    cn = col_name.strip()
    if cn in _ID_COL_EXACT:
        return True
    low = cn.lower()
    return low.endswith("id") or "运单号" in cn or "订单号" in cn


def _is_date_only_col(col_name: str) -> bool:
    cn = col_name.strip()
    if "时长" in cn or "时间戳" in cn:
        return False
    return any(k in cn for k in _DATE_ONLY_COL_KEYWORDS) and not any(k in cn for k in _DATETIME_COL_KEYWORDS)


def _is_datetime_col(col_name: str) -> bool:
    cn = col_name.strip()
    if "时长" in cn:
        return False
    return any(k in cn for k in _DATETIME_COL_KEYWORDS)


def _format_clean_number_str(val: Any) -> Any:
    if val is None or (isinstance(val, float) and (math.isnan(val) or math.isinf(val))):
        return ""
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if val.is_integer() else round(val, 6)
    s = str(val).strip().lstrip("'").strip()
    if not s or s.lower() in ("nan", "none", "null", "nat"):
        return ""
    if _NUM_STR_RE.match(s):
        try:
            f = float(s)
            if math.isnan(f) or math.isinf(f):
                return ""
            return int(f) if f.is_integer() else round(f, 6)
        except Exception:
            return s
    return s


def _normalize_date_series(series: pd.Series, *, date_only: bool) -> pd.Series:
    raw = series.astype(object).where(pd.notna(series), "")
    cleaned = raw.map(lambda v: str(v).strip().lstrip("'").strip() if v is not None else "")
    uniques = [u for u in pd.unique(cleaned) if u and u.lower() not in ("nan", "none", "nat")]
    if not uniques:
        return cleaned
    u_ser = pd.Series(uniques, dtype=object)
    num = pd.to_numeric(u_ser, errors="coerce")
    is_serial = num.notna() & (num > 30000) & (num < 60000)
    parsed = pd.Series(pd.NaT, index=u_ser.index, dtype="datetime64[ns]")
    if is_serial.any():
        parsed.loc[is_serial] = pd.to_datetime(num[is_serial], origin="1899-12-30", unit="D", errors="coerce")
    if (~is_serial).any():
        parsed.loc[~is_serial] = pd.to_datetime(u_ser[~is_serial], errors="coerce")
    fmt = "%Y-%m-%d" if date_only else "%Y-%m-%d %H:%M:%S"
    mapping: dict[str, str] = {"": ""}
    for orig, dt_val in zip(uniques, parsed):
        if pd.notna(dt_val):
            mapping[orig] = dt_val.strftime(fmt)
        else:
            mapping[orig] = orig
    return cleaned.map(lambda v: mapping.get(v, v))


def _clean_df_types(df: pd.DataFrame) -> pd.DataFrame:
    """Clean ID columns (strip leading apostrophe and .0), text dates -> standard YYYY-MM-DD / YYYY-MM-DD HH:MM:SS,
    and text numeric columns -> clean numeric values.
    """
    df = _dedup_columns(df)
    out = df.copy()
    for col in out.columns:
        cn = str(col).strip()
        if _is_id_col(cn):
            s = out[col].astype(object).where(pd.notna(out[col]), "")
            s = s.map(lambda v: str(v).strip().lstrip("'").strip())
            s = s.map(lambda v: "" if v.lower() in ("nan", "none", "null") else (v[:-2] if v.endswith(".0") else v))
            out[col] = s
            continue
        if _is_date_only_col(cn):
            out[col] = _normalize_date_series(out[col], date_only=True)
            continue
        if _is_datetime_col(cn):
            out[col] = _normalize_date_series(out[col], date_only=False)
            continue
        # Detect text-numeric columns by sampling non-empty values
        if pd.api.types.is_numeric_dtype(out[col]):
            out[col] = out[col].map(_format_clean_number_str)
            continue
        non_empty = [
            str(v).strip().lstrip("'").strip()
            for v in out[col].dropna().head(200).tolist()
            if str(v).strip().lstrip("'").strip() not in ("", "nan", "None", "null", "NaT")
        ]
        if non_empty and all(_NUM_STR_RE.match(v) for v in non_empty):
            out[col] = out[col].map(_format_clean_number_str)
    return out


def _write_df_rows_batched(ws: Any, chunk: pd.DataFrame) -> None:
    """Write a pandas DataFrame chunk to xlsxwriter worksheet in bounded batches,
    converting NaN/NaT/pd.NA cleanly to None without materializing all rows at once.
    """
    n_rows = len(chunk)
    row_offset = 1
    for start in range(0, n_rows, _XLSX_WRITE_BATCH_ROWS):
        sub = chunk.iloc[start : start + _XLSX_WRITE_BATCH_ROWS]
        cols_list = [
            sub[c].astype(object).where(pd.notna(sub[c]), None).tolist()
            for c in sub.columns
        ]
        for r_idx, row_vals in enumerate(zip(*cols_list), row_offset):
            ws.write_row(r_idx, 0, row_vals)
        row_offset += len(sub)


def _write_styled_df_sheet(
    wb: Any,
    sheet_name: str,
    chunk: pd.DataFrame,
    *,
    hdr_fmt: Any,
    data_fmt: Any,
    int_id_fmt: Any,
    date_fmt: Any,
    float2_fmt: Any | None = None,
) -> None:
    from fulltime_analysis import _display_width as _yahei10_width, compute_yahei10_column_width

    headers = [str(c) for c in chunk.columns]
    ws = wb.add_worksheet(sheet_name[:31])
    ws.write_row(0, 0, headers, hdr_fmt)
    ws.freeze_panes(1, 0)
    col_lists: list[list[Any]] = []
    col_fmts: list[Any] = []
    for col_idx, h in enumerate(headers):
        col_vals = chunk.iloc[:, col_idx].tolist()
        cleaned_vals = [None if pd.isna(v) else (v.to_pydatetime() if hasattr(v, "to_pydatetime") else v) for v in col_vals]
        if _is_pure_date_header(h):
            cleaned_vals = [_try_parse_pure_date(v) for v in cleaned_vals]
            col_fmt = date_fmt
            w = 13.5
        elif _is_short_id_header(h):
            cleaned_vals = [_try_parse_short_int_id(v) for v in cleaned_vals]
            col_fmt = int_id_fmt
            sample_ws = [
                w_v for v in cleaned_vals[:500] if v is not None
                for w_v in (_yahei10_width(v),) if w_v > 0
            ]
            w = round(compute_yahei10_column_width(h, sample_ws) + 0.7, 1)
        elif float2_fmt is not None and "有效在线时长" in h and any(isinstance(v, (int, float)) for v in cleaned_vals[:200]):
            col_fmt = float2_fmt
            sample_ws = [
                w_v for v in cleaned_vals[:500] if v is not None
                for w_v in (_yahei10_width(v),) if w_v > 0
            ]
            w = round(compute_yahei10_column_width(h, sample_ws) + 0.7, 1)
        else:
            col_fmt = data_fmt
            sample_ws = [
                w_v for v in cleaned_vals[:500] if v is not None
                for w_v in (_yahei10_width(v),) if w_v > 0
            ]
            w = round(compute_yahei10_column_width(h, sample_ws) + 0.7, 1)
        ws.set_column(col_idx, col_idx, w, col_fmt)
        col_lists.append(cleaned_vals)
        col_fmts.append(col_fmt)
    ws_write = ws.write
    for r_idx, row_vals in enumerate(zip(*col_lists), 1):
        for col_idx, (val, col_fmt) in enumerate(zip(row_vals, col_fmts)):
            ws_write(r_idx, col_idx, val, col_fmt)


def _write_xlsx_split_df(
    df: pd.DataFrame,
    out_xlsx: Path,
    sheet_name: str,
    max_rows: int = EXCEL_SAFE_SPLIT_ROWS,
    extra_sheets: list[tuple[str, pd.DataFrame]] | None = None,
) -> list[Path]:
    import xlsxwriter

    out_xlsx.parent.mkdir(parents=True, exist_ok=True)
    _cleanup_split_variants(out_xlsx)
    total = len(df)
    if total == 0:
        return []
    parts = max(1, math.ceil(total / max_rows))
    # 多分卷时通过独立进程池真正多核并行写 XLSX（绕开 Python GIL 与单核 ZIP 压缩瓶颈）
    if parts >= 2 and parallel_workers >= 2 and _can_spawn_child_pool():
        import multiprocessing
        from concurrent.futures import ProcessPoolExecutor, as_completed

        specs: list[dict[str, Any]] = []
        tmp_parquets: list[Path] = []
        try:
            for p_idx in range(parts):
                chunk = pl_df.slice(p_idx * max_rows, max_rows)
                target_p = out_xlsx.with_name(f"{out_xlsx.stem}-{p_idx + 1}{out_xlsx.suffix}")
                slice_pq = out_xlsx.parent / f".{target_p.name}.{os.getpid()}.slice.parquet"
                chunk.write_parquet(slice_pq, compression="lz4")
                tmp_parquets.append(slice_pq)
                specs.append({
                    "slice_parquet": str(slice_pq),
                    "target_p": str(target_p),
                    "sheet_name": sheet_name,
                    "headers": headers,
                    "col_widths": col_widths,
                    "short_id_cols": sorted(short_id_cols),
                    "pure_date_cols": sorted(pure_date_cols),
                    "part_idx": p_idx + 1,
                })
            if part_progress_cb is not None:
                try:
                    part_progress_cb(1, parts, f"{out_xlsx.stem}-1~{parts}{out_xlsx.suffix}")
                except Exception:
                    pass
            results_by_idx: dict[int, Path] = {}
            ctx = multiprocessing.get_context("spawn")
            with ProcessPoolExecutor(max_workers=min(parts, parallel_workers), mp_context=ctx) as pool:
                futs = {pool.submit(_write_polars_xlsx_part_worker, sp): sp for sp in specs}
                for fut in as_completed(futs):
                    res = fut.result()
                    p_num = int(res["part_idx"])
                    p_path = Path(res["target_p"])
                    results_by_idx[p_num] = p_path
                    if part_done_cb is not None:
                        try:
                            part_done_cb(p_num, parts, p_path.name, int(res["part_rows"]), float(res["elapsed"]))
                        except Exception:
                            pass
            return [results_by_idx[i] for i in sorted(results_by_idx)]
        finally:
            for pq in tmp_parquets:
                _safe_unlink(pq)

    written: list[Path] = []
    for p_idx in range(parts):
        chunk = df if parts == 1 else df.iloc[p_idx * max_rows : (p_idx + 1) * max_rows]
        target_p = out_xlsx if parts == 1 else out_xlsx.with_name(f"{out_xlsx.stem}-{p_idx + 1}{out_xlsx.suffix}")
        tmp_path = target_p.with_name(f".{target_p.name}.{os.getpid()}.part")
        try:
            wb = xlsxwriter.Workbook(str(tmp_path), _xlsx_workbook_options())
            try:
                hdr_fmt = wb.add_format({
                    "font_name": "微软雅黑",
                    "font_size": 10,
                    "font_color": "#000000",
                    "bold": False,
                    "bg_color": "#F8CBAD",
                    "align": "center",
                    "valign": "vcenter",
                })
                data_fmt = wb.add_format({
                    "font_name": "微软雅黑",
                    "font_size": 10,
                    "font_color": "#000000",
                    "align": "center",
                    "valign": "vcenter",
                })
                int_id_fmt = wb.add_format({
                    "font_name": "微软雅黑",
                    "font_size": 10,
                    "font_color": "#000000",
                    "align": "center",
                    "valign": "vcenter",
                    "num_format": "0",
                })
                date_fmt = wb.add_format({
                    "font_name": "微软雅黑",
                    "font_size": 10,
                    "font_color": "#000000",
                    "align": "center",
                    "valign": "vcenter",
                    "num_format": "yyyy/m/d",
                })
                float2_fmt = wb.add_format({
                    "font_name": "微软雅黑",
                    "font_size": 10,
                    "font_color": "#000000",
                    "align": "center",
                    "valign": "vcenter",
                    "num_format": "0.00",
                })
                _write_styled_df_sheet(
                    wb,
                    sheet_name,
                    chunk,
                    hdr_fmt=hdr_fmt,
                    data_fmt=data_fmt,
                    int_id_fmt=int_id_fmt,
                    date_fmt=date_fmt,
                )
                if p_idx == 0 and extra_sheets:
                    for extra_name, extra_df in extra_sheets:
                        if extra_df is not None and not extra_df.empty:
                            _write_styled_df_sheet(
                                wb,
                                extra_name,
                                extra_df,
                                hdr_fmt=hdr_fmt,
                                data_fmt=data_fmt,
                                int_id_fmt=int_id_fmt,
                                date_fmt=date_fmt,
                                float2_fmt=float2_fmt,
                            )
            finally:
                wb.close()
            os.replace(tmp_path, target_p)
            written.append(target_p)
        finally:
            _safe_unlink(tmp_path)
    return written


_SHORT_ID_SKIP_KW = ("运单", "订单", "账单", "违规", "手机", "银行", "身份", "流水")
_PURE_DATE_EXACT_HDRS = frozenset({"日期", "账单日期", "数据日期", "考勤日期", "账单时间", "最新入职时间", "最新离职时间"})


def _is_pure_date_header(header: str) -> bool:
    h = str(header or "").strip()
    if not h or "时间段" in h or "周期" in h:
        return False
    return (h in _PURE_DATE_EXACT_HDRS) or ("日期" in h)


def _is_short_id_header(header: str) -> bool:
    h = str(header or "").strip().lower()
    if any(k in h for k in _SHORT_ID_SKIP_KW):
        return False
    return h.endswith("id") or h in ("骑手编号", "代理商编号")


def _try_parse_short_int_id(val: Any) -> Any:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, float) and not math.isnan(val) and val.is_integer() and abs(val) < 1e14:
        return int(val)
    if isinstance(val, str):
        s = val.strip().lstrip("'")
        if s.endswith(".0") and s[:-2].isdigit():
            s = s[:-2]
        if s.isdigit() and len(s) <= 14:
            return int(s)
    return val


def _try_parse_pure_date(val: Any) -> Any:
    if isinstance(val, dt.datetime):
        return val.date()
    if isinstance(val, dt.date):
        return val
    if isinstance(val, str):
        s = val.strip()
        m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:\s+00:00(?::00)?)?$", s)
        if m:
            try:
                return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                return val
    return val


def _write_polars_xlsx_part_worker(spec: dict[str, Any]) -> dict[str, Any]:
    """Top-level picklable worker that writes one split Polars parquet slice to a styled XLSX part."""
    import time as _time
    import polars as pl
    import xlsxwriter

    slice_parquet = Path(spec["slice_parquet"])
    target_p = Path(spec["target_p"])
    sheet_name = str(spec["sheet_name"])
    headers = list(spec["headers"])
    col_widths = list(spec["col_widths"])
    short_id_cols = set(spec["short_id_cols"])
    pure_date_cols = set(spec["pure_date_cols"])
    part_idx = int(spec["part_idx"])
    t_part = _time.monotonic()
    tmp_path = target_p.with_name(f".{target_p.name}.{os.getpid()}.part")
    try:
        chunk = pl.read_parquet(slice_parquet)
        part_rows = int(chunk.height)
        wb = xlsxwriter.Workbook(str(tmp_path), {**_xlsx_workbook_options(), "default_date_format": "yyyy/m/d"})
        try:
            ws = wb.add_worksheet(sheet_name[:31])
            hdr_fmt = wb.add_format({
                "font_name": "微软雅黑",
                "font_size": 10,
                "font_color": "#000000",
                "bold": False,
                "bg_color": "#F8CBAD",
                "align": "center",
                "valign": "vcenter",
            })
            data_fmt = wb.add_format({
                "font_name": "微软雅黑",
                "font_size": 10,
                "font_color": "#000000",
                "align": "center",
                "valign": "vcenter",
            })
            int_id_fmt = wb.add_format({
                "font_name": "微软雅黑",
                "font_size": 10,
                "font_color": "#000000",
                "align": "center",
                "valign": "vcenter",
                "num_format": "0",
            })
            date_fmt = wb.add_format({
                "font_name": "微软雅黑",
                "font_size": 10,
                "font_color": "#000000",
                "align": "center",
                "valign": "vcenter",
                "num_format": "yyyy/m/d",
            })
            ws.write_row(0, 0, headers, hdr_fmt)
            ws.freeze_panes(1, 0)
            col_fmts = [
                date_fmt if ci in pure_date_cols else (int_id_fmt if ci in short_id_cols else data_fmt)
                for ci in range(len(headers))
            ]
            for col_idx, (w, cf) in enumerate(zip(col_widths, col_fmts)):
                ws.set_column(col_idx, col_idx, w, cf)

            if not pure_date_cols and not short_id_cols:
                ws_write_row = ws.write_row
                for r_idx, row_vals in enumerate(chunk.iter_rows(), 1):
                    ws_write_row(r_idx, 0, row_vals, data_fmt)
            else:
                ws_write = ws.write
                ws_write_string = ws.write_string
                ws_write_blank = ws.write_blank
                str_col_mask = tuple(
                    (ci not in pure_date_cols) and (ci not in short_id_cols)
                    for ci in range(len(headers))
                )
                col_specs = tuple(zip(range(len(headers)), col_fmts, str_col_mask))
                for r_idx, row_vals in enumerate(chunk.iter_rows(), 1):
                    for ci, fmt, is_str_col in col_specs:
                        v = row_vals[ci]
                        if v is None:
                            ws_write_blank(r_idx, ci, None, fmt)
                        elif is_str_col and type(v) is str:
                            ws_write_string(r_idx, ci, v, fmt)
                        else:
                            ws_write(r_idx, ci, v, fmt)
        finally:
            wb.close()
        os.replace(tmp_path, target_p)
        return {
            "part_idx": part_idx,
            "target_p": str(target_p),
            "part_rows": part_rows,
            "elapsed": round(_time.monotonic() - t_part, 1),
        }
    finally:
        _safe_unlink(tmp_path)
        _safe_unlink(slice_parquet)


def _archive_one_raw_source_worker(spec: dict[str, Any]) -> dict[str, Any]:
    """Top-level picklable worker that archives one raw source item (CSV->XLSX or copy+format XLSX)."""
    import time as _time

    src_key = str(spec["src_key"])
    cn_title = str(spec["cn_title"])
    base_label = str(spec["base_label"])
    backup_dir = Path(spec["backup_dir"])
    valid_paths = [Path(p) for p in spec["valid_paths"]]
    t0 = _time.monotonic()
    copied_raw: list[str] = []
    try:
        for idx, src_p in enumerate(valid_paths, 1):
            ext = (src_p.suffix or ".xlsx").lower()
            if ext == ".csv":
                dst_name = f"{base_label}.xlsx" if len(valid_paths) == 1 else f"{base_label}_{idx}.xlsx"
                dst_p = backup_dir / dst_name
                written_ps = _convert_csv_to_styled_xlsx(src_p, dst_p, cn_title)
                copied_raw.extend(str(p) for p in written_ps)
            else:
                dst_name = f"{base_label}{ext}" if len(valid_paths) == 1 else f"{base_label}_{idx}{ext}"
                dst_p = backup_dir / dst_name
                if src_p.resolve() != dst_p.resolve():
                    shutil.copy2(src_p, dst_p)
                if dst_p.suffix.lower() == ".xlsx":
                    _format_archived_source_xlsx(dst_p)
                copied_raw.append(str(dst_p))
        return {
            "src_key": src_key,
            "copied_raw": copied_raw,
            "elapsed": round(_time.monotonic() - t0, 1),
            "error": "",
        }
    except Exception as exc:
        return {
            "src_key": src_key,
            "copied_raw": [],
            "elapsed": round(_time.monotonic() - t0, 1),
            "error": str(exc),
        }


def _archive_attendance_worker(spec: dict[str, Any]) -> dict[str, Any]:
    """Top-level picklable worker that runs attendance cleaning + 2-sheet XLSX export in parallel."""
    import time as _time

    att_sources = [Path(p) for p in spec["att_sources"]]
    att_path = Path(spec["att_path"])
    t0 = _time.monotonic()
    try:
        att_df = _load_source_frames({"attendance_detail": att_sources}).get("attendance_detail")
        att_rows = export_cleaned_attendance_xlsx(att_df, att_path)
        del att_df
        gc.collect()
        return {
            "att_rows": int(att_rows),
            "att_files": [str(p) for p in _written_split_paths(att_path)] if att_rows > 0 else [],
            "elapsed": round(_time.monotonic() - t0, 1),
            "error": "",
        }
    except Exception as exc:
        return {
            "att_rows": 0,
            "att_files": [],
            "elapsed": round(_time.monotonic() - t0, 1),
            "error": str(exc),
        }


def _can_spawn_child_pool() -> bool:
    import multiprocessing
    try:
        return not multiprocessing.current_process().daemon
    except Exception:
        return False


def _write_xlsx_split_polars(
    pl_df,
    out_xlsx: Path,
    sheet_name: str,
    max_rows: int = EXCEL_SAFE_SPLIT_ROWS,
    part_progress_cb: Callable[[int, int, str], None] | None = None,
    row_progress_cb: Callable[[int, int, int, int, str, float], None] | None = None,
    part_done_cb: Callable[[int, int, str, int, float], None] | None = None,
    parallel_workers: int = 2,
) -> list[Path]:
    import time as _time
    import xlsxwriter
    from fulltime_analysis import _display_width as _yahei10_width, compute_yahei10_column_width

    out_xlsx.parent.mkdir(parents=True, exist_ok=True)
    _cleanup_split_variants(out_xlsx)
    total = pl_df.height
    if total == 0:
        return []
    parts = max(1, math.ceil(total / max_rows))
    headers = [str(c) for c in pl_df.columns]
    short_id_cols = {i for i, h in enumerate(headers) if _is_short_id_header(h)}
    pure_date_cols = {i for i, h in enumerate(headers) if _is_pure_date_header(h)}

    # Vectorize short ID -> Int64 and pure date -> Date in Polars Rust (100x faster than Python cell loop)
    import polars as pl
    vec_exprs = []
    for ci, h in enumerate(headers):
        if ci in short_id_cols:
            s_expr = (
                pl.col(h)
                .cast(pl.Utf8)
                .str.strip_chars(" \t\r\n'")
                .str.replace(r"\.0+$", "")
            )
            vec_exprs.append(
                pl.when(s_expr.str.contains(r"^\d{1,14}$"))
                .then(s_expr.cast(pl.Int64, strict=False))
                .otherwise(None)
                .alias(h)
            )
        elif ci in pure_date_cols:
            s_expr = (
                pl.col(h)
                .cast(pl.Utf8)
                .str.strip_chars()
                .str.replace(r"\s+00:00(?::00)?$", "")
                .str.replace_all("/", "-")
            )
            vec_exprs.append(
                pl.coalesce([
                    s_expr.str.strptime(pl.Date, "%Y-%m-%d", strict=False),
                    s_expr.str.strptime(pl.Date, "%Y-%m-%d %H:%M:%S", strict=False),
                ]).alias(h)
            )
    if vec_exprs:
        try:
            pl_df = pl_df.with_columns(vec_exprs)
        except Exception:
            pass

    # Precompute calibrated widths from first 500 rows
    sample_df = pl_df.head(500)
    col_widths: list[float] = []
    for col_idx, h in enumerate(headers):
        if col_idx in pure_date_cols:
            col_widths.append(13.5)
        else:
            vals = sample_df[h].to_list()
            sw = [w for v in vals if v is not None for w in (_yahei10_width(v),) if w > 0]
            col_widths.append(round(compute_yahei10_column_width(h, sw) + 0.7, 1))

    # 多分卷时通过独立进程池真正多核并行写 XLSX（绕开 Python GIL 与单核 ZIP 压缩瓶颈）
    if parts >= 2 and parallel_workers >= 2 and _can_spawn_child_pool():
        import multiprocessing
        from concurrent.futures import ProcessPoolExecutor, as_completed

        specs: list[dict[str, Any]] = []
        tmp_parquets: list[Path] = []
        try:
            for p_idx in range(parts):
                chunk = pl_df.slice(p_idx * max_rows, max_rows)
                target_p = out_xlsx.with_name(f"{out_xlsx.stem}-{p_idx + 1}{out_xlsx.suffix}")
                slice_pq = out_xlsx.parent / f".{target_p.name}.{os.getpid()}.slice.parquet"
                chunk.write_parquet(slice_pq, compression="lz4")
                tmp_parquets.append(slice_pq)
                specs.append({
                    "slice_parquet": str(slice_pq),
                    "target_p": str(target_p),
                    "sheet_name": sheet_name,
                    "headers": headers,
                    "col_widths": col_widths,
                    "short_id_cols": sorted(short_id_cols),
                    "pure_date_cols": sorted(pure_date_cols),
                    "part_idx": p_idx + 1,
                })
            if part_progress_cb is not None:
                try:
                    part_progress_cb(1, parts, f"{out_xlsx.stem}-1~{parts}{out_xlsx.suffix}")
                except Exception:
                    pass
            results_by_idx: dict[int, Path] = {}
            ctx = multiprocessing.get_context("spawn")
            with ProcessPoolExecutor(max_workers=min(parts, parallel_workers), mp_context=ctx) as pool:
                futs = {pool.submit(_write_polars_xlsx_part_worker, sp): sp for sp in specs}
                for fut in as_completed(futs):
                    res = fut.result()
                    p_num = int(res["part_idx"])
                    p_path = Path(res["target_p"])
                    results_by_idx[p_num] = p_path
                    if part_done_cb is not None:
                        try:
                            part_done_cb(p_num, parts, p_path.name, int(res["part_rows"]), float(res["elapsed"]))
                        except Exception:
                            pass
            return [results_by_idx[i] for i in sorted(results_by_idx)]
        finally:
            for pq in tmp_parquets:
                _safe_unlink(pq)

    written: list[Path] = []
    for p_idx in range(parts):
        chunk = pl_df if parts == 1 else pl_df.slice(p_idx * max_rows, max_rows)
        part_rows = int(chunk.height)
        target_p = out_xlsx if parts == 1 else out_xlsx.with_name(f"{out_xlsx.stem}-{p_idx + 1}{out_xlsx.suffix}")
        t_part = _time.monotonic()
        if part_progress_cb is not None:
            try:
                part_progress_cb(p_idx + 1, parts, target_p.name)
            except Exception:
                pass
        tmp_path = target_p.with_name(f".{target_p.name}.{os.getpid()}.part")
        try:
            wb = xlsxwriter.Workbook(str(tmp_path), {**_xlsx_workbook_options(), "default_date_format": "yyyy/m/d"})
            try:
                ws = wb.add_worksheet(sheet_name[:31])
                hdr_fmt = wb.add_format({
                    "font_name": "微软雅黑",
                    "font_size": 10,
                    "font_color": "#000000",
                    "bold": False,
                    "bg_color": "#F8CBAD",
                    "align": "center",
                    "valign": "vcenter",
                })
                data_fmt = wb.add_format({
                    "font_name": "微软雅黑",
                    "font_size": 10,
                    "font_color": "#000000",
                    "align": "center",
                    "valign": "vcenter",
                })
                int_id_fmt = wb.add_format({
                    "font_name": "微软雅黑",
                    "font_size": 10,
                    "font_color": "#000000",
                    "align": "center",
                    "valign": "vcenter",
                    "num_format": "0",
                })
                date_fmt = wb.add_format({
                    "font_name": "微软雅黑",
                    "font_size": 10,
                    "font_color": "#000000",
                    "align": "center",
                    "valign": "vcenter",
                    "num_format": "yyyy/m/d",
                })
                ws.write_row(0, 0, headers, hdr_fmt)
                ws.freeze_panes(1, 0)
                col_fmts = [
                    date_fmt if ci in pure_date_cols else (int_id_fmt if ci in short_id_cols else data_fmt)
                    for ci in range(len(headers))
                ]
                for col_idx, (w, cf) in enumerate(zip(col_widths, col_fmts)):
                    ws.set_column(col_idx, col_idx, w, cf)

                if not pure_date_cols and not short_id_cols:
                    ws_write_row = ws.write_row
                    for r_idx, row_vals in enumerate(chunk.iter_rows(), 1):
                        ws_write_row(r_idx, 0, row_vals, data_fmt)
                        if row_progress_cb is not None and (r_idx % 50000 == 0):
                            try:
                                row_progress_cb(p_idx + 1, parts, r_idx, part_rows, target_p.name, _time.monotonic() - t_part)
                            except Exception:
                                pass
                else:
                    ws_write = ws.write
                    ws_write_string = ws.write_string
                    ws_write_blank = ws.write_blank
                    str_col_mask = tuple(
                        (ci not in pure_date_cols) and (ci not in short_id_cols)
                        for ci in range(len(headers))
                    )
                    col_specs = tuple(zip(range(len(headers)), col_fmts, str_col_mask))
                    for r_idx, row_vals in enumerate(chunk.iter_rows(), 1):
                        for ci, fmt, is_str_col in col_specs:
                            v = row_vals[ci]
                            if v is None:
                                ws_write_blank(r_idx, ci, None, fmt)
                            elif is_str_col and type(v) is str:
                                ws_write_string(r_idx, ci, v, fmt)
                            else:
                                ws_write(r_idx, ci, v, fmt)
                        if row_progress_cb is not None and (r_idx % 50000 == 0):
                            try:
                                row_progress_cb(p_idx + 1, parts, r_idx, part_rows, target_p.name, _time.monotonic() - t_part)
                            except Exception:
                                pass
                if row_progress_cb is not None:
                    try:
                        row_progress_cb(p_idx + 1, parts, part_rows, part_rows, target_p.name, _time.monotonic() - t_part)
                    except Exception:
                        pass
            finally:
                wb.close()
            os.replace(tmp_path, target_p)
            written.append(target_p)
            if part_done_cb is not None:
                try:
                    part_done_cb(p_idx + 1, parts, target_p.name, part_rows, round(_time.monotonic() - t_part, 1))
                except Exception:
                    pass
        finally:
            _safe_unlink(tmp_path)
    return written


def _write_pandas_csv_split(df: pd.DataFrame, out_csv: Path, max_rows: int = EXCEL_SAFE_SPLIT_ROWS) -> list[Path]:
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    _cleanup_split_variants(out_csv)
    total = len(df)
    if total == 0:
        return []
    if total <= max_rows:
        tmp_path = out_csv.with_name(f".{out_csv.name}.{os.getpid()}.part")
        try:
            df.to_csv(tmp_path, index=False, encoding="utf-8-sig")
            os.replace(tmp_path, out_csv)
        finally:
            _safe_unlink(tmp_path)
        return [out_csv]
    parts = math.ceil(total / max_rows)
    # 多分卷时通过独立进程池真正多核并行写 XLSX（绕开 Python GIL 与单核 ZIP 压缩瓶颈）
    if parts >= 2 and parallel_workers >= 2 and _can_spawn_child_pool():
        import multiprocessing
        from concurrent.futures import ProcessPoolExecutor, as_completed

        specs: list[dict[str, Any]] = []
        tmp_parquets: list[Path] = []
        try:
            for p_idx in range(parts):
                chunk = pl_df.slice(p_idx * max_rows, max_rows)
                target_p = out_xlsx.with_name(f"{out_xlsx.stem}-{p_idx + 1}{out_xlsx.suffix}")
                slice_pq = out_xlsx.parent / f".{target_p.name}.{os.getpid()}.slice.parquet"
                chunk.write_parquet(slice_pq, compression="lz4")
                tmp_parquets.append(slice_pq)
                specs.append({
                    "slice_parquet": str(slice_pq),
                    "target_p": str(target_p),
                    "sheet_name": sheet_name,
                    "headers": headers,
                    "col_widths": col_widths,
                    "short_id_cols": sorted(short_id_cols),
                    "pure_date_cols": sorted(pure_date_cols),
                    "part_idx": p_idx + 1,
                })
            if part_progress_cb is not None:
                try:
                    part_progress_cb(1, parts, f"{out_xlsx.stem}-1~{parts}{out_xlsx.suffix}")
                except Exception:
                    pass
            results_by_idx: dict[int, Path] = {}
            ctx = multiprocessing.get_context("spawn")
            with ProcessPoolExecutor(max_workers=min(parts, parallel_workers), mp_context=ctx) as pool:
                futs = {pool.submit(_write_polars_xlsx_part_worker, sp): sp for sp in specs}
                for fut in as_completed(futs):
                    res = fut.result()
                    p_num = int(res["part_idx"])
                    p_path = Path(res["target_p"])
                    results_by_idx[p_num] = p_path
                    if part_done_cb is not None:
                        try:
                            part_done_cb(p_num, parts, p_path.name, int(res["part_rows"]), float(res["elapsed"]))
                        except Exception:
                            pass
            return [results_by_idx[i] for i in sorted(results_by_idx)]
        finally:
            for pq in tmp_parquets:
                _safe_unlink(pq)

    written: list[Path] = []
    for idx in range(parts):
        chunk = df.iloc[idx * max_rows : (idx + 1) * max_rows]
        part_path = out_csv.with_name(f"{out_csv.stem}-{idx + 1}{out_csv.suffix}")
        tmp_path = part_path.with_name(f".{part_path.name}.{os.getpid()}.part")
        try:
            chunk.to_csv(tmp_path, index=False, encoding="utf-8-sig")
            os.replace(tmp_path, part_path)
        finally:
            _safe_unlink(tmp_path)
        written.append(part_path)
    return written


def _write_polars_csv_split(pl_df, out_csv: Path, max_rows: int = EXCEL_SAFE_SPLIT_ROWS) -> list[Path]:
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    _cleanup_split_variants(out_csv)
    total = pl_df.height
    if total == 0:
        return []
    if total <= max_rows:
        tmp_path = out_csv.with_name(f".{out_csv.name}.{os.getpid()}.part")
        try:
            with open(tmp_path, "wb") as fp:
                fp.write(b"\xef\xbb\xbf")
                pl_df.write_csv(fp)
            os.replace(tmp_path, out_csv)
        finally:
            _safe_unlink(tmp_path)
        return [out_csv]
    parts = math.ceil(total / max_rows)
    # 多分卷时通过独立进程池真正多核并行写 XLSX（绕开 Python GIL 与单核 ZIP 压缩瓶颈）
    if parts >= 2 and parallel_workers >= 2 and _can_spawn_child_pool():
        import multiprocessing
        from concurrent.futures import ProcessPoolExecutor, as_completed

        specs: list[dict[str, Any]] = []
        tmp_parquets: list[Path] = []
        try:
            for p_idx in range(parts):
                chunk = pl_df.slice(p_idx * max_rows, max_rows)
                target_p = out_xlsx.with_name(f"{out_xlsx.stem}-{p_idx + 1}{out_xlsx.suffix}")
                slice_pq = out_xlsx.parent / f".{target_p.name}.{os.getpid()}.slice.parquet"
                chunk.write_parquet(slice_pq, compression="lz4")
                tmp_parquets.append(slice_pq)
                specs.append({
                    "slice_parquet": str(slice_pq),
                    "target_p": str(target_p),
                    "sheet_name": sheet_name,
                    "headers": headers,
                    "col_widths": col_widths,
                    "short_id_cols": sorted(short_id_cols),
                    "pure_date_cols": sorted(pure_date_cols),
                    "part_idx": p_idx + 1,
                })
            if part_progress_cb is not None:
                try:
                    part_progress_cb(1, parts, f"{out_xlsx.stem}-1~{parts}{out_xlsx.suffix}")
                except Exception:
                    pass
            results_by_idx: dict[int, Path] = {}
            ctx = multiprocessing.get_context("spawn")
            with ProcessPoolExecutor(max_workers=min(parts, parallel_workers), mp_context=ctx) as pool:
                futs = {pool.submit(_write_polars_xlsx_part_worker, sp): sp for sp in specs}
                for fut in as_completed(futs):
                    res = fut.result()
                    p_num = int(res["part_idx"])
                    p_path = Path(res["target_p"])
                    results_by_idx[p_num] = p_path
                    if part_done_cb is not None:
                        try:
                            part_done_cb(p_num, parts, p_path.name, int(res["part_rows"]), float(res["elapsed"]))
                        except Exception:
                            pass
            return [results_by_idx[i] for i in sorted(results_by_idx)]
        finally:
            for pq in tmp_parquets:
                _safe_unlink(pq)

    written: list[Path] = []
    for idx in range(parts):
        chunk = pl_df.slice(idx * max_rows, max_rows)
        part_path = out_csv.with_name(f"{out_csv.stem}-{idx + 1}{out_csv.suffix}")
        tmp_path = part_path.with_name(f".{part_path.name}.{os.getpid()}.part")
        try:
            with open(tmp_path, "wb") as fp:
                fp.write(b"\xef\xbb\xbf")
                chunk.write_csv(fp)
            os.replace(tmp_path, part_path)
        finally:
            _safe_unlink(tmp_path)
        written.append(part_path)
    return written


from fulltime_processor import (
    _clean_order_no,
    _clean_text,
    _find_col,
    _load_source_frames,
    _norm_station_parens,
    _normalize_df_station_parens,
)


def _extract_waybill_set(df: pd.DataFrame | None, *, type_filter: tuple[str, ...] | None = None) -> set[str]:
    if df is None or df.empty:
        return set()
    cols = [str(c) for c in df.columns]
    wb_col = _find_col(cols, ("运单号", "运单id", "运单ID", "订单号"), ("运单号", "运单id"))
    if not wb_col:
        return set()
    if type_filter:
        type_col = _find_col(cols, ("类型", "问题类型"), ("类型",))
        if not type_col:
            return set()
        out: set[str] = set()
        for t_val, w_val in zip(df[type_col].tolist(), df[wb_col].tolist()):
            t_low = _clean_text(t_val).lower()
            if any(k in t_low for k in type_filter):
                cw = _clean_order_no(w_val)
                if cw:
                    out.add(str(cw))
        return out
    out = set()
    for w_val in df[wb_col].tolist():
        cw = _clean_order_no(w_val)
        if cw:
            out.add(str(cw))
    return out


def _clean_polars_delivery_frame(pl_df, *, fraud_wbs: set[str], late_wbs: set[str]):
    """Fast Polars pipeline for 1.86M+ row delivery bill cleaning:
    - Retains only rows where `详情` contains '完成单' (original `详情` content preserved untouched).
    - Cleans `运单号` / `订单号` / ID columns (strips leading `'`, spaces, trailing `.0`).
    - Excludes fraud waybills and deduplicates by `运单号`.
    - Normalizes full-width parentheses in station/team columns.
    - Normalizes text numbers and text date/datetime columns.
    - Appends `配送单分类` (`完成单` / `完成单-不准时`) at the end of columns.
    """
    import polars as pl

    # Strip BOM / whitespace on headers
    rename_map = {c: str(c).lstrip("\ufeff").strip() for c in pl_df.columns}
    pl_df = pl_df.rename(rename_map)
    cols = list(pl_df.columns)
    detail_col = _find_col(cols, ("详情", "订单详情"), ("详情",))
    wb_col = _find_col(cols, ("运单号", "运单id", "配送单号"), ("运单号", "运单id"))

    if detail_col:
        pl_df = pl_df.filter(pl.col(detail_col).cast(pl.Utf8).fill_null("").str.contains("完成单"))
    if pl_df.height == 0:
        return pl_df, {"total_rows": 0, "valid_rows": 0, "late_rows": 0, "fraud_excluded": 0}

    fraud_excluded = 0
    if wb_col:
        wb_norm_expr = (
            pl.col(wb_col)
            .cast(pl.Utf8)
            .fill_null("")
            .str.strip_chars(" \t\r\n'\"")
            .str.replace(r"\.0+$", "")
        )
        pl_df = pl_df.with_columns(wb_norm_expr.alias("__wb_norm"))
        if fraud_wbs:
            before_n = pl_df.height
            pl_df = pl_df.filter(~pl.col("__wb_norm").is_in(list(fraud_wbs)))
            fraud_excluded = before_n - pl_df.height
        # Deduplicate non-empty waybills while preserving order
        pl_df = pl_df.with_row_index("__row_idx")
        non_empty_wb = pl_df.filter(pl.col("__wb_norm") != "").unique(
            subset=["__wb_norm"], keep="first", maintain_order=True
        )
        empty_wb = pl_df.filter(pl.col("__wb_norm") == "")
        if empty_wb.height > 0:
            pl_df = pl.concat([non_empty_wb, empty_wb], how="vertical").sort("__row_idx")
        else:
            pl_df = non_empty_wb
        pl_df = pl_df.drop("__row_idx")

    if pl_df.height == 0:
        return pl_df.drop("__wb_norm", strict=False), {
            "total_rows": 0, "valid_rows": 0, "late_rows": 0, "fraud_excluded": fraud_excluded,
        }

    # Build column cleaning expressions
    clean_exprs = []
    sample_df = pl_df.head(200)
    for c in cols:
        if _is_id_col(c):
            clean_exprs.append(
                pl.col(c)
                .cast(pl.Utf8)
                .fill_null("")
                .str.strip_chars(" \t\r\n'\"")
                .str.replace(r"\.0+$", "")
                .alias(c)
            )
            continue
        if any(k in c for k in ("团队名称", "站点名称", "所属站点", "站点", "团队")) and "id" not in c.lower():
            clean_exprs.append(
                pl.col(c)
                .cast(pl.Utf8)
                .fill_null("")
                .str.replace_all("（", "(")
                .str.replace_all("）", ")")
                .alias(c)
            )
            continue
        if _is_date_only_col(c):
            s_expr = pl.col(c).cast(pl.Utf8).fill_null("").str.strip_chars(" \t\r\n'\"")
            dt_parsed = pl.coalesce([
                s_expr.str.strptime(pl.Datetime, "%Y-%m-%d %H:%M:%S", strict=False),
                s_expr.str.strptime(pl.Datetime, "%Y/%m/%d %H:%M:%S", strict=False),
                s_expr.str.strptime(pl.Date, "%Y-%m-%d", strict=False).cast(pl.Datetime),
                s_expr.str.strptime(pl.Date, "%Y/%m/%d", strict=False).cast(pl.Datetime),
            ])
            clean_exprs.append(
                pl.when(dt_parsed.is_not_null())
                .then(dt_parsed.dt.strftime("%Y-%m-%d"))
                .otherwise(s_expr)
                .alias(c)
            )
            continue
        if _is_datetime_col(c):
            s_expr = pl.col(c).cast(pl.Utf8).fill_null("").str.strip_chars(" \t\r\n'\"")
            dt_parsed = pl.coalesce([
                s_expr.str.strptime(pl.Datetime, "%Y-%m-%d %H:%M:%S", strict=False),
                s_expr.str.strptime(pl.Datetime, "%Y/%m/%d %H:%M:%S", strict=False),
                s_expr.str.strptime(pl.Date, "%Y-%m-%d", strict=False).cast(pl.Datetime),
                s_expr.str.strptime(pl.Date, "%Y/%m/%d", strict=False).cast(pl.Datetime),
            ])
            clean_exprs.append(
                pl.when(dt_parsed.is_not_null())
                .then(dt_parsed.dt.strftime("%Y-%m-%d %H:%M:%S"))
                .otherwise(s_expr)
                .alias(c)
            )
            continue
        # Numeric text columns
        sample_vals = [
            str(v).strip().lstrip("'").strip()
            for v in sample_df[c].to_list()
            if v is not None and str(v).strip().lstrip("'").strip() not in ("", "nan", "None", "null")
        ]
        if sample_vals and all(_NUM_STR_RE.match(v) for v in sample_vals):
            num_expr = (
                pl.col(c)
                .cast(pl.Utf8)
                .fill_null("")
                .str.strip_chars(" \t\r\n'\"")
                .cast(pl.Float64, strict=False)
            )
            # Emit clean integer when fractional part is 0, else clean float
            clean_exprs.append(
                pl.when(num_expr.is_null() | num_expr.is_nan())
                .then(pl.lit(""))
                .when((num_expr % 1) == 0)
                .then(num_expr.cast(pl.Int64).cast(pl.Utf8))
                .otherwise(num_expr.round(6).cast(pl.Utf8))
                .alias(c)
            )

    if clean_exprs:
        pl_df = pl_df.with_columns(clean_exprs)

    # Append `配送单分类` at the end while keeping original `详情` intact
    late_cond = pl.lit(False)
    if wb_col and late_wbs:
        late_cond = late_cond | pl.col("__wb_norm").is_in(list(late_wbs))
    if detail_col:
        d_str = pl.col(detail_col).cast(pl.Utf8).fill_null("")
        late_cond = late_cond | d_str.str.contains("超时") | d_str.str.contains("不准时")

    pl_df = pl_df.with_columns(
        pl.when(late_cond).then(pl.lit("完成单-不准时")).otherwise(pl.lit("完成单")).alias("配送单分类")
    )
    if "__wb_norm" in pl_df.columns:
        pl_df = pl_df.drop("__wb_norm")

    late_rows = int(pl_df.filter(pl.col("配送单分类") == "完成单-不准时").height)
    total_rows = int(pl_df.height)
    valid_rows = total_rows - late_rows
    return pl_df, {
        "total_rows": total_rows,
        "valid_rows": valid_rows,
        "late_rows": late_rows,
        "fraud_excluded": fraud_excluded,
    }


def _export_cleaned_delivery_bill_from_csv_paths(
    csv_paths: list[Path],
    out_csv: Path,
    *,
    problem_df: pd.DataFrame | None = None,
    fraud_df: pd.DataFrame | None = None,
    part_progress_cb: Callable[[int, int, str], None] | None = None,
    row_progress_cb: Callable[[int, int, int, int, str, float], None] | None = None,
    part_done_cb: Callable[[int, int, str, int, float], None] | None = None,
) -> dict[str, Any]:
    import polars as pl

    pieces = []
    for p in csv_paths:
        if not p.is_file():
            continue
        pieces.append(
            pl.read_csv(
                p,
                encoding="utf8-lossy",
                infer_schema_length=0,
                truncate_ragged_lines=True,
                ignore_errors=True,
            )
        )
    if not pieces:
        return {"total_rows": 0, "valid_rows": 0, "late_rows": 0, "fraud_excluded": 0, "files": []}
    pl_df = pieces[0] if len(pieces) == 1 else pl.concat(pieces, how="diagonal_relaxed")
    del pieces

    fraud_wbs = _extract_waybill_set(fraud_df)
    late_wbs = _extract_waybill_set(problem_df, type_filter=("不准时", "超时", "t10"))
    cleaned_pl, stats = _clean_polars_delivery_frame(pl_df, fraud_wbs=fraud_wbs, late_wbs=late_wbs)
    del pl_df

    if cleaned_pl.height == 0:
        stats["files"] = []
        return stats

    if out_csv.suffix.lower() == ".xlsx":
        written_files = _write_xlsx_split_polars(
            cleaned_pl,
            out_csv,
            "整月配送账单",
            part_progress_cb=part_progress_cb,
            row_progress_cb=row_progress_cb,
            part_done_cb=part_done_cb,
        )
    else:
        written_files = _write_polars_csv_split(cleaned_pl, out_csv)
    stats["files"] = [str(p) for p in written_files]
    return stats


def export_cleaned_delivery_bill_csv(
    delivery_df: pd.DataFrame | None,
    out_csv: Path,
    *,
    problem_df: pd.DataFrame | None = None,
    fraud_df: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Clean & export full-month delivery bill to UTF-8-BOM CSV (split at 900k rows):
    - Retains only completed orders (详情 contains `完成单`), preserving original `详情` untouched.
    - Excludes fraud orders (欺诈单) and deduplicates by `运单号`.
    - Cleans `运单号`/`订单号` text IDs (strips `'` and `.0`), text numbers, and text dates.
    - Appends `配送单分类` (`完成单` vs `完成单-不准时`) at the end.
    """
    stats: dict[str, Any] = {"total_rows": 0, "valid_rows": 0, "late_rows": 0, "fraud_excluded": 0}
    if delivery_df is None or delivery_df.empty:
        return stats

    df = _normalize_df_station_parens(_dedup_columns(delivery_df))
    cols = [str(c) for c in df.columns]
    detail_col = _find_col(cols, ("详情", "订单详情"), ("详情",))
    wb_col = _find_col(cols, ("运单号", "运单id", "配送单号"), ("运单号", "运单id"))

    if detail_col:
        mask = df[detail_col].astype(str).str.contains("完成单", na=False)
        df = df.loc[mask].copy()
    else:
        df = df.copy()
    if df.empty:
        return stats

    fraud_wbs = _extract_waybill_set(fraud_df)
    late_wbs = _extract_waybill_set(problem_df, type_filter=("不准时", "超时", "t10"))

    if wb_col:
        norm_wbs = [str(_clean_order_no(v) or "") for v in df[wb_col].tolist()]
        keep_mask: list[bool] = []
        seen_wbs: set[str] = set()
        for w in norm_wbs:
            if w and w in fraud_wbs:
                stats["fraud_excluded"] += 1
                keep_mask.append(False)
                continue
            if w:
                if w in seen_wbs:
                    keep_mask.append(False)
                    continue
                seen_wbs.add(w)
            keep_mask.append(True)
        df = df.loc[keep_mask].copy()
        kept_wbs = [w for w, k in zip(norm_wbs, keep_mask) if k]
    else:
        kept_wbs = [""] * len(df)

    if df.empty:
        return stats

    raw_details = df[detail_col].tolist() if detail_col else [""] * len(df)
    categories: list[str] = []
    for w, d_val in zip(kept_wbs, raw_details):
        d_txt = _clean_text(d_val)
        is_late = bool((w and w in late_wbs) or ("超时" in d_txt) or ("不准时" in d_txt))
        if is_late:
            categories.append("完成单-不准时")
            stats["late_rows"] += 1
        else:
            categories.append("完成单")
            stats["valid_rows"] += 1

    # Clean IDs, text numbers, and text dates while preserving original `详情` untouched
    df = _clean_df_types(df)
    df["配送单分类"] = categories

    if out_csv.suffix.lower() == ".xlsx":
        written_files = _write_xlsx_split_df(df, out_csv, "整月配送账单")
    else:
        written_files = _write_pandas_csv_split(df, out_csv)
    stats["total_rows"] = len(df)
    stats["files"] = [str(p) for p in written_files]
    return stats


DAILY_ATTENDANCE_SUMMARY_COLUMNS = [
    "考勤日期",
    "站点名称",
    "骑手ID",
    "骑手姓名",
    "全天排班",
    "全天出勤得分",
    "全天完单量",
    "全天达成",
    "全天有效在线时长",
    "午高峰达成",
    "午高峰有效在线时长",
    "晚高峰达成",
    "晚高峰有效在线时长",
]

_CN_DURATION_RE = re.compile(r"(?:(\d+)\s*小时)?\s*(?:(\d+)\s*分(?:钟)?)?")


def _parse_hours_float(val: Any) -> float:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return 0.0
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return round(float(val), 2)
    s = str(val).strip().lstrip("'")
    if not s or s.lower() in ("nan", "none", "null", "nat"):
        return 0.0
    try:
        return round(float(s), 2)
    except ValueError:
        pass
    m = _CN_DURATION_RE.search(s)
    if m and (m.group(1) or m.group(2)):
        hrs = int(m.group(1) or 0)
        mins = int(m.group(2) or 0)
        return round(hrs + mins / 60.0, 2)
    return 0.0


def _parse_num_float(val: Any) -> float:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return 0.0
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    s = str(val).strip().lstrip("'")
    if not s or s.lower() in ("nan", "none", "null", "nat"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def build_daily_attendance_summary_df(df: pd.DataFrame) -> pd.DataFrame:
    """Build the 13-column formula-ready 「日出勤汇总」 sheet from cleaned attendance rows.

    Rules:
    - Retains all date records (排班 / 休息 / 未排班).
    - Flattens 全天 + 午高峰 + 晚高峰 into one row per (骑手ID, 考勤日期).
    - Cross-station deduplication: if a rider has multiple stations on the same date,
      keeps only the rider's main station (highest monthly total orders across 时段='全天');
      non-duplicate dates retain their original station.
    - Durations are pure decimal hours (float, 0.0 when missing); missing peak status is blank.
    """
    if df is None or df.empty:
        return pd.DataFrame(columns=DAILY_ATTENDANCE_SUMMARY_COLUMNS)

    cols = [str(c) for c in df.columns]
    date_col = _find_col(cols, ("考勤日期", "日期"), ("日期",))
    station_col = _find_col(cols, ("站点名称", "团队名称", "所属站点"), ("站点", "团队"))
    rid_col = _find_col(cols, ("骑手ID", "骑手id"), ("骑手id",))
    name_col = _find_col(cols, ("骑手姓名", "姓名"), ("姓名",))
    slot_col = _find_col(cols, ("时段",), ("时段",))
    sched_col = _find_col(cols, ("是否排班",), ("排班",))
    ach_col = _find_col(cols, ("是否达成",), ("达成",))
    score_col = _find_col(cols, ("出勤得分",), ("出勤得分",))
    orders_col = _find_col(cols, ("完单量", "有效完成单", "完成单量"), ("完单量", "完成单"))
    hours_num_col = _find_col(cols, ("有效在线时长_1",), ())
    hours_txt_col = _find_col(cols, ("有效在线时长",), ("有效在线时长",))

    if not (date_col and station_col and rid_col and slot_col):
        return pd.DataFrame(columns=DAILY_ATTENDANCE_SUMMARY_COLUMNS)

    def _clean_s(v: Any) -> str:
        if v is None or (isinstance(v, float) and math.isnan(v)):
            return ""
        s = str(v).strip()
        return "" if s.lower() in ("nan", "none", "null", "nat") else s

    def _norm_rid(v: Any) -> str:
        s = _clean_s(v).lstrip("'").strip()
        if s.endswith(".0") and s[:-2].isdigit():
            s = s[:-2]
        return s

    date_vals = df[date_col].tolist()
    station_vals = df[station_col].tolist()
    rid_vals = df[rid_col].tolist()
    name_vals = df[name_col].tolist() if name_col else [""] * len(df)
    slot_vals = df[slot_col].tolist()
    sched_vals = df[sched_col].tolist() if sched_col else [""] * len(df)
    ach_vals = df[ach_col].tolist() if ach_col else [""] * len(df)
    score_vals = df[score_col].tolist() if score_col else [0] * len(df)
    order_vals = df[orders_col].tolist() if orders_col else [0] * len(df)
    h_num_vals = df[hours_num_col].tolist() if hours_num_col else [None] * len(df)
    h_txt_vals = df[hours_txt_col].tolist() if hours_txt_col else [None] * len(df)

    # 1) Aggregate per (date_key, station, rid) and accumulate monthly 全天 orders per (rid, station)
    station_full_orders: dict[tuple[str, str], float] = {}
    station_full_days: dict[tuple[str, str], int] = {}
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}

    for raw_dt, raw_st, raw_rid, raw_nm, raw_slot, raw_sc, raw_ac, raw_pt, raw_od, raw_hn, raw_ht in zip(
        date_vals, station_vals, rid_vals, name_vals, slot_vals, sched_vals, ach_vals, score_vals, order_vals, h_num_vals, h_txt_vals
    ):
        rid = _norm_rid(raw_rid)
        st = _clean_s(raw_st)
        parsed_d = _try_parse_pure_date(raw_dt)
        if isinstance(parsed_d, dt.date):
            d_key = parsed_d.isoformat()
            d_obj: Any = parsed_d
        else:
            d_key = _clean_s(raw_dt)
            d_obj = d_key
        if not (rid and st and d_key):
            continue

        slot = _clean_s(raw_slot)
        gkey = (d_key, st, rid)
        rec = grouped.get(gkey)
        if rec is None:
            rec = {
                "date_key": d_key,
                "考勤日期": d_obj,
                "站点名称": st,
                "骑手ID": int(rid) if (rid.isdigit() and len(rid) <= 14) else rid,
                "_rid_key": rid,
                "骑手姓名": _clean_s(raw_nm),
                "全天排班": "",
                "全天出勤得分": 0.0,
                "全天完单量": 0,
                "全天达成": "",
                "全天有效在线时长": 0.0,
                "午高峰达成": "",
                "午高峰有效在线时长": 0.0,
                "晚高峰达成": "",
                "晚高峰有效在线时长": 0.0,
            }
            grouped[gkey] = rec
        elif not rec["骑手姓名"]:
            nm = _clean_s(raw_nm)
            if nm:
                rec["骑手姓名"] = nm

        hrs = _parse_hours_float(raw_hn) if (raw_hn is not None and _clean_s(raw_hn) != "") else _parse_hours_float(raw_ht)
        if slot == "全天":
            od_val = _parse_num_float(raw_od)
            pt_val = _parse_num_float(raw_pt)
            rec["全天排班"] = _clean_s(raw_sc)
            rec["全天达成"] = _clean_s(raw_ac)
            rec["全天出勤得分"] = int(pt_val) if pt_val.is_integer() else round(pt_val, 2)
            rec["全天完单量"] = int(round(od_val))
            rec["全天有效在线时长"] = hrs
            sk = (rid, st)
            station_full_orders[sk] = station_full_orders.get(sk, 0.0) + od_val
            station_full_days[sk] = station_full_days.get(sk, 0) + 1
        elif slot == "午高峰":
            rec["午高峰达成"] = _clean_s(raw_ac)
            rec["午高峰有效在线时长"] = hrs
        elif slot == "晚高峰":
            rec["晚高峰达成"] = _clean_s(raw_ac)
            rec["晚高峰有效在线时长"] = hrs

    if not grouped:
        return pd.DataFrame(columns=DAILY_ATTENDANCE_SUMMARY_COLUMNS)

    # 2) Cross-station same-day deduplication by (rid, date_key):
    #    prefer the station with highest monthly 全天 total orders (main station).
    by_rid_date: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for rec in grouped.values():
        by_rid_date.setdefault((rec["_rid_key"], rec["date_key"]), []).append(rec)

    deduped: list[dict[str, Any]] = []
    for (rid, _dkey), candidates in by_rid_date.items():
        if len(candidates) == 1:
            deduped.append(candidates[0])
        else:
            best = max(
                candidates,
                key=lambda r: (
                    station_full_orders.get((rid, r["站点名称"]), 0.0),
                    station_full_days.get((rid, r["站点名称"]), 0),
                    float(r["全天完单量"] or 0),
                    r["站点名称"],
                ),
            )
            deduped.append(best)

    deduped.sort(
        key=lambda r: (
            r["date_key"],
            r["站点名称"],
            int(r["_rid_key"]) if r["_rid_key"].isdigit() else 0,
            r["_rid_key"],
        )
    )
    return pd.DataFrame(
        [{col: r[col] for col in DAILY_ATTENDANCE_SUMMARY_COLUMNS} for r in deduped],
        columns=DAILY_ATTENDANCE_SUMMARY_COLUMNS,
    )


def export_cleaned_attendance_xlsx(att_df: pd.DataFrame | None, out_path: Path) -> int:
    """Clean & export full-month attendance (retains all non-empty rows, cleans text numbers & text dates).
    Supports both `.csv` (UTF-8-BOM, split at 900k rows) and `.xlsx` depending on `out_path` suffix.
    For `.xlsx`, appends Sheet 2 「日出勤汇总」 (13 formula-ready columns, cross-station same-day deduped).
    """
    if att_df is None or att_df.empty:
        return 0
    df = _normalize_df_station_parens(_dedup_columns(att_df))
    df = df.dropna(how="all")
    if df.empty:
        return 0
    df = _clean_df_types(df)

    if out_path.suffix.lower() == ".csv":
        _write_pandas_csv_split(df, out_path)
        return len(df)

    daily_summary_df = build_daily_attendance_summary_df(df)
    extra_sheets = [("日出勤汇总", daily_summary_df)] if not daily_summary_df.empty else None
    _write_xlsx_split_df(df, out_path, "整月骑手考勤", extra_sheets=extra_sheets)
    return len(df)


def _resolve_agency_id(city: str) -> str | None:
    try:
        import fengshen_city_catalog as cat
        cities = cat.all_cities() or {}
        if city in cities:
            return str(cities[city])
        for k, v in cities.items():
            if city in str(k):
                return str(v)
    except Exception:
        pass
    return None


def _locate_prepared_waybill_parquets(ref_paths: list[Path], city: str) -> list[Path]:
    """Locate `order_processed/prepared/*_waybills.parquet` slices adjacent to current run's problem/fraud files."""
    try:
        from download_archive import archive_component
        city_dir = archive_component(city)
    except Exception:
        city_dir = str(city or "").strip()

    seen: set[Path] = set()
    for src in ref_paths:
        p = Path(src)
        candidates = [
            p.parent / "原始资料" / city_dir / "order_processed" / "prepared",
            p.parent / "prepared",
            p.parent.parent / "原始资料" / city_dir / "order_processed" / "prepared",
        ]
        for cand in candidates:
            try:
                resolved = cand.resolve()
            except Exception:
                resolved = cand
            if resolved in seen:
                continue
            seen.add(resolved)
            if resolved.is_dir():
                wb_files = sorted(resolved.glob("*_waybills.parquet"))
                if wb_files:
                    return wb_files
    return []


def export_cleaned_waybills_csv(
    *,
    owner: str,
    city: str,
    start: str,
    end: str,
    out_csv: Path,
    waybill_df: pd.DataFrame | None = None,
    fraud_df: pd.DataFrame | None = None,
    exclude_separation: bool = True,
    backend_root: Path | None = None,
    prepared_ref_paths: list[Path] | None = None,
) -> int:
    """Export cleaned full-month waybill details to UTF-8-BOM CSV (split at 900k rows).
    Priority:
      1. Current run's `order_processed/prepared/*_waybills.parquet` slices (full-month fresh data).
      2. Explicit `waybill_df` if supplied.
      3. Cached daily parquet slices in `order_cache/{owner_hash}/sources.sqlite3`.
    """
    import polars as pl

    fraud_wbs = _extract_waybill_set(fraud_df)
    pl_df: pl.DataFrame | None = None

    if prepared_ref_paths:
        pq_files = _locate_prepared_waybill_parquets(prepared_ref_paths, city)
        if pq_files:
            try:
                pieces = [pl.read_parquet(p) for p in pq_files]
                if pieces:
                    pl_df = pl.concat(pieces, how="diagonal_relaxed")
            except Exception:
                pl_df = None

    if (pl_df is None or pl_df.height == 0) and waybill_df is not None and not waybill_df.empty:
        cleaned_pd = _normalize_df_station_parens(_dedup_columns(waybill_df))
        pl_df = pl.DataFrame({
            str(c): ["" if pd.isna(v) else str(v) for v in cleaned_pd[c].tolist()]
            for c in cleaned_pd.columns
        })

    if pl_df is None or pl_df.height == 0:
        agency_id = _resolve_agency_id(city)
        base_dir = backend_root or Path(__file__).resolve().parent
        owner_key = hashlib.sha256(str(owner or "").encode("utf-8")).hexdigest()[:24]
        cache_path = base_dir / ".local_downloads" / "order_cache" / owner_key / "sources.sqlite3"
        if agency_id and cache_path.is_file():
            try:
                conn = sqlite3.connect(str(cache_path), timeout=15)
                try:
                    rows = conn.execute(
                        "SELECT payload FROM slices WHERE agency=? AND kind='waybills' AND day>=? AND day<=? ORDER BY day ASC",
                        (agency_id, start, end),
                    ).fetchall()
                finally:
                    conn.close()
                pieces = []
                for (payload,) in rows:
                    if isinstance(payload, (bytes, bytearray)) and bytes(payload[:4]) == b"PAR1":
                        pieces.append(pl.read_parquet(io.BytesIO(payload)))
                if pieces:
                    pl_df = pl.concat(pieces, how="diagonal_relaxed")
            except Exception:
                pl_df = None

    if pl_df is None or pl_df.height == 0:
        return 0

    # Normalize full-width parentheses in station/team columns
    exprs = []
    for col in pl_df.columns:
        cn = str(col).strip().lower()
        if any(k in cn for k in ("团队名称", "站点名称", "所属站点", "站点", "团队")) and "id" not in cn:
            exprs.append(
                pl.col(col).cast(pl.Utf8).str.replace_all("（", "(").str.replace_all("）", ")").alias(col)
            )
    if exprs:
        pl_df = pl_df.with_columns(exprs)

    # Exclude separation stations when requested
    if exclude_separation:
        team_col = _find_col(list(pl_df.columns), ("团队名称", "站点名称", "所属站点", "骑手所属站点名称"), ("团队名称", "站点"))
        if team_col:
            pl_df = pl_df.filter(~pl.col(team_col).cast(pl.Utf8).fill_null("").str.contains("取分离"))

    # Deduplicate by waybill id & exclude fraud waybills
    wb_col = _find_col(list(pl_df.columns), ("运单id", "运单ID", "运单号", "配送单号"), ("运单id", "运单号"))
    if wb_col:
        pl_df = pl_df.with_columns(
            pl.col(wb_col).cast(pl.Utf8).str.strip_chars(" \t\r\n'\"").str.replace(r"\.0+$", "").alias("__wb_norm")
        )
        if fraud_wbs:
            pl_df = pl_df.filter(~pl.col("__wb_norm").is_in(list(fraud_wbs)))
        pl_df = pl_df.unique(subset=["__wb_norm"], keep="first", maintain_order=True).drop("__wb_norm")

    if out_csv.suffix.lower() == ".xlsx":
        _write_xlsx_split_polars(pl_df, out_csv, "整月运单详情")
    else:
        _write_polars_csv_split(pl_df, out_csv)
    return pl_df.height


def _locate_prepared_order_dir(problem_paths_list: list[Path], city: str) -> Path | None:
    """Locate `order_processed/prepared` parquet slice directory adjacent to cached problem files."""
    try:
        from download_archive import archive_component
        city_dir = archive_component(city)
    except Exception:
        city_dir = str(city or "").strip()

    seen: set[Path] = set()
    for src in problem_paths_list:
        p = Path(src)
        candidates = [
            p.parent / "原始资料" / city_dir / "order_processed" / "prepared",
            p.parent / "prepared",
            p.parent.parent / "原始资料" / city_dir / "order_processed" / "prepared",
        ]
        for cand in candidates:
            try:
                resolved = cand.resolve()
            except Exception:
                resolved = cand
            if resolved in seen:
                continue
            seen.add(resolved)
            if resolved.is_dir():
                wb_files = list(resolved.glob("*_waybills.parquet"))
                vi_files = list(resolved.glob("*_violations.parquet"))
                if wb_files and vi_files:
                    return resolved
    return None


def rebuild_problem_deliverables_from_prepared(
    problem_paths_list: list[Path],
    city: str,
    *,
    exclude_separation: bool = True,
) -> dict[str, Path] | None:
    """Rebuild multi-sheet problem detail + summary workbooks offline from cached prepared parquet slices.

    Returns `{"detail": Path, "summary": Path, "csv": Path}` when prepared slices exist and rebuild succeeds,
    otherwise `None`.
    """
    prepared_dir = _locate_prepared_order_dir(problem_paths_list, city)
    if prepared_dir is None:
        return None

    wb_files = sorted(prepared_dir.glob("*_waybills.parquet"))
    vi_files = sorted(prepared_dir.glob("*_violations.parquet"))
    if not wb_files or not vi_files:
        return None

    from issue_orders import DataCleaner, MergePenaltyRecords
    from issue_rules import config_for as issue_rule_config
    from order_dates import natural_dates
    from order_pipeline import load_frame
    from order_sources import (
        _filter_sites,
        _problem_details,
        _write_problem_deliverables,
        clean_violations,
        issue_types,
        merge_slices,
        problem_paths,
    )

    waybills = [load_frame(p) for p in wb_files]
    orders = merge_slices(waybills, "运单id")
    del waybills
    violations = [load_frame(p) for p in vi_files]
    merged_vi = merge_slices(violations, "违规编号")
    del violations
    penalties = clean_violations(merged_vi)
    del merged_vi

    cleaner = DataCleaner.from_frames(
        orders,
        penalties,
        copy=False,
        issue_rules=issue_rule_config(city),
        city=city,
    )
    kinds = cleaner.run(issue_types(city))
    del orders, penalties
    cleaner.waybill_data = None
    cleaner.bad_unit_data = None

    separation_include = False if exclude_separation else None
    summary = MergePenaltyRecords.__new__(MergePenaltyRecords).build_sum_data(kinds)
    summary["日期"] = natural_dates(summary["日期"])
    details, _ = _problem_details(kinds, separation_include)
    del kinds
    summarised, _ = _filter_sites(summary, separation_include, "问题单汇总")
    del summary

    targets = problem_paths(prepared_dir.parent, city)
    _write_problem_deliverables(summarised, details, targets, csv_only=False)
    gc.collect()
    return targets


def _split_problem_xlsx_sources(paths: list[Path]) -> tuple[list[Path], list[Path]]:
    """Separate multi-sheet problem detail workbooks from single-sheet summary workbooks."""
    detail_xlsx: list[Path] = []
    summary_xlsx: list[Path] = []
    for p in paths:
        if p.suffix.lower() != ".xlsx" or not p.is_file():
            continue
        if "汇总" in p.name:
            summary_xlsx.append(p)
        else:
            detail_xlsx.append(p)
    return detail_xlsx, summary_xlsx


_CLEANED_DEDUP_KEYS = frozenset({"delivery_fee", "attendance_detail", "problem", "delivery_waybill"})

_RAW_SOURCE_LABELS: dict[str, str] = {
    "rider_monthly": "月度UB账单",
    "penalty": "违规扣款",
    "rider_detail": "骑手详情",
    "payment_binding": "骑手支付绑定",
    "fraud": "欺诈单",
    "invitation_records": "线上拉新",
    "online_invite": "线上拉新",
    "material_rental": "物资租用登记",
    "lcmdr_archive": "蓝橙骑手档案",
    "lcmdr_rider_archive": "蓝橙骑手档案",
    "lcmdr_roster": "蓝橙骑手档案",
    "lcmdr_exit": "蓝橙离职列表",
    "lcmdr_exit_list": "蓝橙离职列表",
    "lcmdr_batch_exit": "蓝橙批量离职",
    "lcmdr_exit_report": "蓝橙异常离职",
    "lcmdr_part_price": "蓝橙兼职价格档案",
    "lcmdr_type_change": "蓝橙兼全职变更",
    "lcmdr_role_change": "蓝橙兼全职变更",
    "lcmdr_employment_change": "蓝橙兼全职变更",
    "lcmdr_leave": "蓝橙请假记录",
    "lcmdr_resign_leave": "蓝橙离职请假",
}


def _format_archived_source_xlsx(path: Path) -> None:
    """Apply unified 微软雅黑 10pt, center alignment, #F8CBAD row-1 fill, A2 freeze,
    and calibrated auto-fit column widths to an archived raw `.xlsx` in `核算数据源/`.
    """
    if path.suffix.lower() != ".xlsx" or not path.is_file() or path.stat().st_size == 0:
        return
    import openpyxl
    from openpyxl.cell.cell import MergedCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from fulltime_analysis import _display_width as _yahei10_width, compute_yahei10_column_width

    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.fmt.xlsx")
    wb = openpyxl.load_workbook(path)
    try:
        hdr_font = Font(name="微软雅黑", size=10, bold=False, color="FF000000")
        data_font = Font(name="微软雅黑", size=10, bold=False, color="FF000000")
        center_al = Alignment(horizontal="center", vertical="center")
        hdr_fill = PatternFill(fill_type="solid", start_color="FFF8CBAD", end_color="FFF8CBAD")

        for ws in wb.worksheets:
            if ws.sheet_state != "visible":
                continue
            max_row = ws.max_row or 0
            max_col = ws.max_column or 0
            if max_row < 1 or max_col < 1:
                continue
            sample_end = min(max_row, 500)
            has_af = bool(ws.auto_filter and ws.auto_filter.ref)
            hdrs = [str(ws.cell(1, c).value or "").strip() for c in range(1, max_col + 1)]
            short_id_cols = {c for c, h in enumerate(hdrs, 1) if _is_short_id_header(h)}
            pure_date_cols = {c for c, h in enumerate(hdrs, 1) if _is_pure_date_header(h)}
            col_samples: dict[int, list[float]] = {c: [] for c in range(1, max_col + 1)}
            for r_idx, row in enumerate(ws.iter_rows(min_row=1, max_row=max_row, min_col=1, max_col=max_col), start=1):
                is_hdr = r_idx == 1
                for c_idx, cell in enumerate(row, start=1):
                    if isinstance(cell, MergedCell):
                        continue
                    cell.font = hdr_font if is_hdr else data_font
                    cell.alignment = center_al
                    if is_hdr:
                        cell.fill = hdr_fill
                    else:
                        if cell.value is not None:
                            if c_idx in short_id_cols:
                                nv = _try_parse_short_int_id(cell.value)
                                if nv is not cell.value:
                                    cell.value = nv
                                if isinstance(cell.value, int):
                                    cell.number_format = "0"
                            elif c_idx in pure_date_cols:
                                dv = _try_parse_pure_date(cell.value)
                                if dv is not cell.value:
                                    cell.value = dv
                                if isinstance(cell.value, (dt.date, dt.datetime)):
                                    cell.number_format = "yyyy/m/d"
                            elif isinstance(cell.value, int) and not isinstance(cell.value, bool) and abs(cell.value) >= 10**11:
                                cell.number_format = "0"
                            if r_idx <= sample_end:
                                w = _yahei10_width(cell.value)
                                if w > 0:
                                    col_samples[c_idx].append(w)
            for c_idx in range(1, max_col + 1):
                hdr_txt = hdrs[c_idx - 1]
                w = compute_yahei10_column_width(hdr_txt, col_samples[c_idx], has_autofilter=has_af)
                ws.column_dimensions[get_column_letter(c_idx)].width = w
            ws.freeze_panes = "A2"
        wb.save(tmp_path)
    except Exception:
        _safe_unlink(tmp_path)
        return
    finally:
        wb.close()
    try:
        os.replace(tmp_path, path)
    except Exception:
        _safe_unlink(tmp_path)


def _convert_csv_to_styled_xlsx(src_csv: Path, dst_xlsx: Path, sheet_name: str) -> list[Path]:
    """Convert a raw CSV source file into a uniformly styled `.xlsx` (split at 900k rows)."""
    import polars as pl
    pl_df = pl.read_csv(
        src_csv,
        encoding="utf8-lossy",
        infer_schema_length=0,
        truncate_ragged_lines=True,
        ignore_errors=True,
    )
    pl_df = pl_df.rename({c: str(c).lstrip("\ufeff") for c in pl_df.columns})
    if pl_df.height == 0:
        return []
    return _write_xlsx_split_polars(pl_df, dst_xlsx, sheet_name)


def _month_short(month: str) -> str:
    m_str = str(month or "").strip()
    if "-" in m_str:
        return m_str.split("-")[-1].lstrip("0") or "1"
    return m_str.lstrip("0") or "1"


def _shift_month_short(month: str, delta: int) -> str:
    try:
        y_s, m_s = str(month).strip().split("-")[:2]
        y, m = int(y_s), int(m_s) + delta
        while m > 12:
            m -= 12
            y += 1
        while m < 1:
            m += 12
            y -= 1
        return str(m)
    except Exception:
        return _month_short(month)


def _written_split_paths(base_path: Path) -> list[Path]:
    if base_path.is_file():
        return [base_path]
    return sorted(base_path.parent.glob(f"{base_path.stem}-[0-9]*{base_path.suffix}"))


def plan_audit_backup_items(
    month: str,
    source_files: dict[str, list[Path]],
    *,
    city: str = "",
    date_suffix: str | None = None,
) -> list[dict[str, Any]]:
    """Build the ordered checklist of all planned `核算数据源` items before archiving starts."""
    m_short = _month_short(month)
    stamp = date_suffix or dt.datetime.now().strftime("%m%d")
    items: list[dict[str, Any]] = []

    def _add(key: str, label: str, filename: str) -> None:
        items.append({
            "key": key,
            "label": label,
            "filename": filename,
            "status": "pending",
            "total_rows": None,
            "elapsed_seconds": None,
            "detail": "",
        })

    prob_sources = [Path(p) for p in (source_files.get("problem") or []) if Path(p).is_file()]
    if prob_sources:
        prob_detail, _ = _split_problem_xlsx_sources(prob_sources)
        if prob_detail:
            _add("problem_detail", "问题单明细", f"{m_short}月问题单明细{stamp}.xlsx")
        _add("problem_summary", "问题单汇总", f"{m_short}月问题单汇总{stamp}.xlsx")

    for src_key, raw_paths in source_files.items():
        if src_key in _CLEANED_DEDUP_KEYS:
            continue
        valid_paths = [Path(p) for p in (raw_paths or []) if Path(p).is_file()]
        if not valid_paths:
            continue
        if src_key == "rider_detail_next":
            cn_title = f"{_shift_month_short(month, 1)}月骑手详情"
            base_label = f"{cn_title}{stamp}"
        elif src_key == "rider_detail_prev":
            cn_title = f"{_shift_month_short(month, -1)}月骑手详情"
            base_label = f"{cn_title}{stamp}"
        else:
            cn_title = _RAW_SOURCE_LABELS.get(src_key, src_key)
            base_label = f"{m_short}月{cn_title}{stamp}"
        ext = (valid_paths[0].suffix or ".xlsx").lower()
        out_ext = ".xlsx" if ext == ".csv" else ext
        _add(src_key, cn_title, f"{base_label}{out_ext}")

    if any(Path(p).is_file() for p in (source_files.get("attendance_detail") or [])):
        _add("attendance_detail", "骑手考勤", f"{m_short}月骑手考勤{stamp}.xlsx")
    if any(Path(p).is_file() for p in (source_files.get("delivery_fee") or [])):
        _add("delivery_fee", "配送单", f"{m_short}月配送单{stamp}.xlsx")
    if prob_sources or any(Path(p).is_file() for p in (source_files.get("fraud") or [])):
        wb_ext = ".csv" if "宁波" in str(city or "") else ".xlsx"
        _add("waybill_detail", "运单详情", f"{m_short}月运单详情{stamp}{wb_ext}")

    return items


def generate_monthly_audit_backups(
    *,
    owner: str,
    city: str,
    month: str,
    start: str,
    end: str,
    source_files: dict[str, list[Path]],
    target_dir: Path,
    exclude_separation: bool = True,
    date_suffix: str | None = None,
    log_cb: Callable[[str, str], None] | None = None,
    progress_cb: Callable[[list[dict[str, Any]], str], None] | None = None,
) -> list[dict[str, Any]]:
    """Generate deduplicated cleaned deliverables + raw checklist files in `{target_dir}/核算数据源/`
    using unified `{M}月{名称}{MMDD}` naming, with optional per-file real-time progress callbacks.
    """
    import threading as _threading
    import time as _time

    def log(msg: str, level: str = "INFO") -> None:
        if log_cb:
            log_cb(msg, level)

    m_short = _month_short(month)
    stamp = date_suffix or dt.datetime.now().strftime("%m%d")
    target_dir.mkdir(parents=True, exist_ok=True)
    backup_dir = target_dir / "核算数据源"
    backup_dir.mkdir(parents=True, exist_ok=True)

    plan_items = plan_audit_backup_items(month, source_files, city=city, date_suffix=stamp)
    item_lock = _threading.Lock()
    item_by_key: dict[str, dict[str, Any]] = {it["key"]: it for it in plan_items}

    def _emit_progress(current_name: str = "") -> None:
        if not progress_cb:
            return
        with item_lock:
            snap = [dict(it) for it in plan_items]
            active_name = current_name or next(
                (str(it.get("filename") or it.get("label") or "") for it in snap if it.get("status") == "running"),
                "",
            )
        try:
            progress_cb(snap, active_name)
        except Exception:
            pass

    def _mark_item(key: str, *, status: str, filename: str | None = None, total_rows: int | None = None,
                   elapsed_seconds: float | None = None, detail: str | None = None, label: str | None = None) -> None:
        with item_lock:
            it = item_by_key.get(key)
            if it is None:
                it = {
                    "key": key,
                    "label": label or key,
                    "filename": filename or key,
                    "status": status,
                    "total_rows": total_rows,
                    "elapsed_seconds": elapsed_seconds,
                    "detail": detail or "",
                }
                plan_items.append(it)
                item_by_key[key] = it
            else:
                it["status"] = status
                if filename is not None:
                    it["filename"] = filename
                if total_rows is not None:
                    it["total_rows"] = total_rows
                if elapsed_seconds is not None:
                    it["elapsed_seconds"] = elapsed_seconds
                if detail is not None:
                    it["detail"] = detail
        _emit_progress(filename if status == "running" else "")

    _emit_progress("")

    # 先加载体积较小的 problem / fraud 供后续清洗与去重共用，大型文件按步骤逐项加载并释放，严格控制峰值内存
    small_frames = _load_source_frames({
        k: source_files.get(k, [])
        for k in ("problem", "fraud")
        if source_files.get(k)
    })
    problem_df = small_frames.get("problem")
    fraud_df = small_frames.get("fraud")

    backups: list[dict[str, Any]] = []
    from concurrent.futures import ThreadPoolExecutor

    def _job_delivery() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        deliv_path = backup_dir / f"{m_short}月配送单{stamp}.xlsx"
        deliv_sources = [Path(p) for p in (source_files.get("delivery_fee") or []) if Path(p).is_file()]
        if not deliv_sources:
            return out
        t0 = _time.monotonic()
        _mark_item("delivery_fee", status="running", filename=deliv_path.name, detail="正在读取并清洗配送单...")
        log(f"开始归档「核算数据源」配送单：{deliv_path.name}...")
        try:
            def _on_deliv_part(part_idx: int, total_parts: int, part_name: str) -> None:
                el_now = round(_time.monotonic() - t0, 1)
                detail_txt = f"第 {part_idx}/{total_parts} 份 · 准备写入" if total_parts > 1 else "正在写入..."
                _mark_item(
                    "delivery_fee",
                    status="running",
                    filename=part_name,
                    elapsed_seconds=el_now,
                    detail=detail_txt,
                )
                if total_parts > 1:
                    log(f"配送单归档：开始写入 {part_name}（第 {part_idx}/{total_parts} 份）")

            def _on_deliv_rows(
                part_idx: int, total_parts: int, written_rows: int, part_rows: int, part_name: str, _part_el: float
            ) -> None:
                el_now = round(_time.monotonic() - t0, 1)
                pct = int((written_rows / part_rows) * 100) if part_rows > 0 else 100
                prefix = f"第 {part_idx}/{total_parts} 份 · " if total_parts > 1 else ""
                stage_hint = "打包落盘中..." if written_rows >= part_rows else f"{written_rows / 10000:.1f}万/{part_rows / 10000:.1f}万行 ({pct}%)"
                _mark_item(
                    "delivery_fee",
                    status="running",
                    filename=part_name,
                    elapsed_seconds=el_now,
                    detail=f"{prefix}{stage_hint}",
                )

            def _on_deliv_part_done(
                part_idx: int, total_parts: int, part_name: str, part_rows: int, part_el: float
            ) -> None:
                if total_parts > 1:
                    log(f"配送单归档进度：{part_name}（第 {part_idx}/{total_parts} 份，{part_rows:,} 行）已落盘，耗时 {part_el}s")

            if all(p.suffix.lower() == ".csv" for p in deliv_sources):
                d_stats = _export_cleaned_delivery_bill_from_csv_paths(
                    deliv_sources,
                    deliv_path,
                    problem_df=problem_df,
                    fraud_df=fraud_df,
                    part_progress_cb=_on_deliv_part,
                    row_progress_cb=_on_deliv_rows,
                    part_done_cb=_on_deliv_part_done,
                )
            else:
                deliv_df = _load_source_frames({"delivery_fee": deliv_sources}).get("delivery_fee")
                d_stats = export_cleaned_delivery_bill_csv(
                    deliv_df, deliv_path, problem_df=problem_df, fraud_df=fraud_df,
                )
                del deliv_df
            gc.collect()
            el = round(_time.monotonic() - t0, 1)
            if d_stats["total_rows"] > 0:
                files_list = d_stats.get("files") or [str(deliv_path)]
                part_count = len(files_list)
                fn = Path(files_list[0]).name if part_count == 1 else deliv_path.name
                out.append({
                    "key": "delivery_fee",
                    "filename": fn,
                    "path": files_list[0],
                    **d_stats,
                })
                part_tip = f"（已按 90 万行拆分为 {part_count} 份）" if part_count > 1 else ""
                _mark_item("delivery_fee", status="done", filename=fn, total_rows=d_stats["total_rows"],
                           elapsed_seconds=el, detail=f"拆分为 {part_count} 份" if part_count > 1 else "")
                log(
                    f"已存入「核算数据源」{part_tip}：{deliv_path.name} 共 {d_stats['total_rows']} 条（完成单 {d_stats['valid_rows']} / "
                    f"完成单-不准时 {d_stats['late_rows']}，已剔除欺诈单 {d_stats['fraud_excluded']} 条）"
                )
            else:
                _mark_item("delivery_fee", status="done", filename=deliv_path.name, total_rows=0, elapsed_seconds=el, detail="无有效数据")
        except Exception as exc:
            _mark_item("delivery_fee", status="error", elapsed_seconds=round(_time.monotonic() - t0, 1), detail=str(exc)[:80])
            log(f"配送单备份失败（不影响工资表）：{exc}", "WARN")
        return out

    def _job_attendance() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        att_path = backup_dir / f"{m_short}月骑手考勤{stamp}.xlsx"
        if not source_files.get("attendance_detail"):
            return out
        t0 = _time.monotonic()
        _mark_item("attendance_detail", status="running", filename=att_path.name)
        try:
            att_df = _load_source_frames({"attendance_detail": source_files["attendance_detail"]}).get("attendance_detail")
            att_rows = export_cleaned_attendance_xlsx(att_df, att_path)
            del att_df
            gc.collect()
            el = round(_time.monotonic() - t0, 1)
            if att_rows > 0:
                att_files = _written_split_paths(att_path)
                out.append({
                    "key": "attendance_detail",
                    "filename": att_path.name,
                    "path": str(att_files[0]) if att_files else str(att_path),
                    "files": [str(p) for p in att_files],
                    "total_rows": att_rows,
                })
                _mark_item("attendance_detail", status="done", filename=att_path.name, total_rows=att_rows, elapsed_seconds=el)
                log(f"已存入「核算数据源」：{att_path.name}（全量清洗 {att_rows} 条）")
            else:
                _mark_item("attendance_detail", status="done", filename=att_path.name, total_rows=0, elapsed_seconds=el, detail="无有效数据")
        except Exception as exc:
            _mark_item("attendance_detail", status="error", elapsed_seconds=round(_time.monotonic() - t0, 1), detail=str(exc)[:80])
            log(f"骑手考勤备份失败（不影响工资表）：{exc}", "WARN")
        return out

    def _job_waybills() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        wb_ext = ".csv" if "宁波" in str(city or "") else ".xlsx"
        wb_path = backup_dir / f"{m_short}月运单详情{stamp}{wb_ext}"
        t0 = _time.monotonic()
        if "waybill_detail" in item_by_key:
            _mark_item("waybill_detail", status="running", filename=wb_path.name)
        try:
            prepared_refs = [
                Path(p)
                for k in ("problem", "fraud")
                for p in (source_files.get(k) or [])
                if Path(p).is_file()
            ]
            wb_rows = export_cleaned_waybills_csv(
                owner=owner,
                city=city,
                start=start,
                end=end,
                out_csv=wb_path,
                waybill_df=None,
                fraud_df=fraud_df,
                exclude_separation=exclude_separation,
                prepared_ref_paths=prepared_refs,
            )
            gc.collect()
            el = round(_time.monotonic() - t0, 1)
            if wb_rows > 0:
                wb_files = _written_split_paths(wb_path)
                part_tip = f"（已按 90 万行拆分为 {len(wb_files)} 份）" if len(wb_files) > 1 else ""
                out.append({
                    "key": "waybill_detail",
                    "filename": wb_path.name,
                    "path": str(wb_files[0]) if wb_files else str(wb_path),
                    "files": [str(p) for p in wb_files],
                    "total_rows": wb_rows,
                })
                _mark_item("waybill_detail", status="done", filename=wb_path.name, total_rows=wb_rows,
                           elapsed_seconds=el, detail=f"拆分为 {len(wb_files)} 份" if len(wb_files) > 1 else "")
                log(f"已存入「核算数据源」{part_tip}：{wb_path.name}（共 {wb_rows} 条）")
            elif "waybill_detail" in item_by_key:
                _mark_item("waybill_detail", status="done", filename=wb_path.name, total_rows=0, elapsed_seconds=el, detail="无运单数据")
        except Exception as exc:
            _mark_item("waybill_detail", status="error", elapsed_seconds=round(_time.monotonic() - t0, 1), detail=str(exc)[:80])
            log(f"运单详情备份失败（不影响工资表）：{exc}", "WARN")
        return out

    def _job_problems() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        prob_sources = [Path(p) for p in (source_files.get("problem") or []) if Path(p).is_file()]
        prob_detail_sources, prob_summary_sources = _split_problem_xlsx_sources(prob_sources)
        if not prob_detail_sources and prob_sources:
            try:
                rebuilt = rebuild_problem_deliverables_from_prepared(
                    prob_sources, city, exclude_separation=exclude_separation
                )
                if rebuilt:
                    if rebuilt.get("detail") and rebuilt["detail"].is_file():
                        prob_detail_sources = [rebuilt["detail"]]
                    if not prob_summary_sources and rebuilt.get("summary") and rebuilt["summary"].is_file():
                        prob_summary_sources = [rebuilt["summary"]]
                    log("已从本地分片缓存离线重建多子表问题单明细与汇总工作簿")
            except Exception as exc:
                log(f"从本地分片缓存重建多子表问题单明细失败（不影响工资表）：{exc}", "WARN")

        if prob_detail_sources:
            t0 = _time.monotonic()
            _mark_item("problem_detail", status="running", filename=f"{m_short}月问题单明细{stamp}.xlsx")
            try:
                copied_detail: list[str] = []
                for idx, src_p in enumerate(prob_detail_sources, 1):
                    dst_name = (
                        f"{m_short}月问题单明细{stamp}.xlsx"
                        if len(prob_detail_sources) == 1
                        else f"{m_short}月问题单明细{stamp}_{idx}.xlsx"
                    )
                    dst_p = backup_dir / dst_name
                    shutil.copy2(src_p, dst_p)
                    copied_detail.append(str(dst_p))
                out.append({
                    "key": "problem_detail",
                    "filename": Path(copied_detail[0]).name,
                    "path": copied_detail[0],
                    "files": copied_detail,
                })
                _mark_item("problem_detail", status="done", filename=Path(copied_detail[0]).name,
                           elapsed_seconds=round(_time.monotonic() - t0, 1))
                log(f"已存入「核算数据源」：{', '.join(Path(p).name for p in copied_detail)}")
            except Exception as exc:
                _mark_item("problem_detail", status="error", elapsed_seconds=round(_time.monotonic() - t0, 1), detail=str(exc)[:80])
                log(f"问题单明细备份失败（不影响工资表）：{exc}", "WARN")

        if prob_summary_sources:
            t0 = _time.monotonic()
            _mark_item("problem_summary", status="running", filename=f"{m_short}月问题单汇总{stamp}.xlsx")
            try:
                copied_summary: list[str] = []
                for idx, src_p in enumerate(prob_summary_sources, 1):
                    dst_name = (
                        f"{m_short}月问题单汇总{stamp}.xlsx"
                        if len(prob_summary_sources) == 1
                        else f"{m_short}月问题单汇总{stamp}_{idx}.xlsx"
                    )
                    dst_p = backup_dir / dst_name
                    shutil.copy2(src_p, dst_p)
                    copied_summary.append(str(dst_p))
                summary_entry: dict[str, Any] = {
                    "key": "problem_summary",
                    "filename": Path(copied_summary[0]).name,
                    "path": copied_summary[0],
                    "files": copied_summary,
                }
                rows_cnt = len(problem_df) if (problem_df is not None and not problem_df.empty) else None
                if rows_cnt is not None:
                    summary_entry["total_rows"] = rows_cnt
                out.append(summary_entry)
                _mark_item("problem_summary", status="done", filename=Path(copied_summary[0]).name,
                           total_rows=rows_cnt, elapsed_seconds=round(_time.monotonic() - t0, 1))
                log(f"已存入「核算数据源」：{', '.join(Path(p).name for p in copied_summary)}")
            except Exception as exc:
                _mark_item("problem_summary", status="error", elapsed_seconds=round(_time.monotonic() - t0, 1), detail=str(exc)[:80])
                log(f"问题单汇总备份失败（不影响工资表）：{exc}", "WARN")
        elif problem_df is not None and not problem_df.empty:
            t0 = _time.monotonic()
            _mark_item("problem_summary", status="running", filename=f"{m_short}月问题单汇总{stamp}.xlsx")
            try:
                prob_sum_xlsx = backup_dir / f"{m_short}月问题单汇总{stamp}.xlsx"
                prob_written = _write_xlsx_split_df(problem_df, prob_sum_xlsx, "问题单汇总")
                out.append({
                    "key": "problem_summary",
                    "filename": prob_sum_xlsx.name,
                    "path": str(prob_written[0]) if prob_written else str(prob_sum_xlsx),
                    "total_rows": len(problem_df),
                    "files": [str(p) for p in prob_written],
                })
                _mark_item("problem_summary", status="done", filename=prob_sum_xlsx.name,
                           total_rows=len(problem_df), elapsed_seconds=round(_time.monotonic() - t0, 1))
                log(f"已存入「核算数据源」：{prob_sum_xlsx.name}（共 {len(problem_df)} 条）")
            except Exception as exc:
                _mark_item("problem_summary", status="error", elapsed_seconds=round(_time.monotonic() - t0, 1), detail=str(exc)[:80])
                log(f"问题单汇总备份失败（不影响工资表）：{exc}", "WARN")
        return out

    def _job_raw_sources() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        raw_specs: list[dict[str, Any]] = []
        total_raw_bytes = 0
        for src_key, raw_paths in source_files.items():
            if src_key in _CLEANED_DEDUP_KEYS:
                continue
            valid_paths = [Path(p) for p in (raw_paths or []) if Path(p).is_file()]
            if not valid_paths:
                continue
            if src_key == "rider_detail_next":
                cn_title = f"{_shift_month_short(month, 1)}月骑手详情"
                base_label = f"{cn_title}{stamp}"
            elif src_key == "rider_detail_prev":
                cn_title = f"{_shift_month_short(month, -1)}月骑手详情"
                base_label = f"{cn_title}{stamp}"
            else:
                cn_title = _RAW_SOURCE_LABELS.get(src_key, src_key)
                base_label = f"{m_short}月{cn_title}{stamp}"
            ext0 = (valid_paths[0].suffix or ".xlsx").lower()
            expected_fn = f"{base_label}{'.xlsx' if ext0 == '.csv' else ext0}"
            f_bytes = sum(p.stat().st_size for p in valid_paths)
            total_raw_bytes += f_bytes
            raw_specs.append({
                "src_key": src_key,
                "cn_title": cn_title,
                "base_label": base_label,
                "expected_fn": expected_fn,
                "backup_dir": str(backup_dir),
                "valid_paths": [str(p) for p in valid_paths],
                "bytes": f_bytes,
            })

        if not raw_specs:
            return out

        # 按文件体积从大到小排程（LPT 调度），最大化多进程并发利用率
        raw_specs.sort(key=lambda sp: sp["bytes"], reverse=True)
        use_mp_raw = len(raw_specs) >= 3 and total_raw_bytes >= 512 * 1024 and _can_spawn_child_pool()

        if use_mp_raw:
            import multiprocessing
            from concurrent.futures import ProcessPoolExecutor, as_completed

            for sp in raw_specs:
                _mark_item(sp["src_key"], status="running", filename=sp["expected_fn"], label=sp["cn_title"])
            ctx = multiprocessing.get_context("spawn")
            raw_workers = min(4, len(raw_specs), max(2, (os.cpu_count() or 4) // 2))
            with ProcessPoolExecutor(max_workers=raw_workers, mp_context=ctx) as pool:
                futs = {pool.submit(_archive_one_raw_source_worker, sp): sp for sp in raw_specs}
                for fut in as_completed(futs):
                    sp = futs[fut]
                    src_key = sp["src_key"]
                    try:
                        res = fut.result()
                    except Exception as exc:
                        res = {"src_key": src_key, "copied_raw": [], "elapsed": 0.0, "error": str(exc)}
                    el = float(res.get("elapsed") or 0.0)
                    err = str(res.get("error") or "")
                    copied_raw = list(res.get("copied_raw") or [])
                    if err:
                        _mark_item(src_key, status="error", elapsed_seconds=el, detail=err[:80])
                        log(f"资料「{src_key}」归档至核算数据源失败（不影响工资表）：{err}", "WARN")
                    elif copied_raw:
                        out.append({
                            "key": src_key,
                            "filename": Path(copied_raw[0]).name,
                            "path": copied_raw[0],
                            "files": copied_raw,
                        })
                        _mark_item(src_key, status="done", filename=Path(copied_raw[0]).name, elapsed_seconds=el)
                        log(f"已存入「核算数据源」：{', '.join(Path(p).name for p in copied_raw)}（{el}s）")
                    else:
                        _mark_item(src_key, status="done", elapsed_seconds=el, detail="空文件")
            return out

        for sp in raw_specs:
            src_key = sp["src_key"]
            _mark_item(src_key, status="running", filename=sp["expected_fn"], label=sp["cn_title"])
            res = _archive_one_raw_source_worker(sp)
            el = float(res.get("elapsed") or 0.0)
            err = str(res.get("error") or "")
            copied_raw = list(res.get("copied_raw") or [])
            if err:
                _mark_item(src_key, status="error", elapsed_seconds=el, detail=err[:80])
                log(f"资料「{src_key}」归档至核算数据源失败（不影响工资表）：{err}", "WARN")
            elif copied_raw:
                out.append({
                    "key": src_key,
                    "filename": Path(copied_raw[0]).name,
                    "path": copied_raw[0],
                    "files": copied_raw,
                })
                _mark_item(src_key, status="done", filename=Path(copied_raw[0]).name, elapsed_seconds=el)
                log(f"已存入「核算数据源」：{', '.join(Path(p).name for p in copied_raw)}")
            else:
                _mark_item(src_key, status="done", elapsed_seconds=el, detail="空文件")
        return out

    # 第一阶段：问题单 + 中小表多进程并发落盘
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="ft-src-fast") as fast_pool:
        f_prob = fast_pool.submit(_job_problems)
        f_raw = fast_pool.submit(_job_raw_sources)
        backups.extend(f_prob.result())
        backups.extend(f_raw.result())

    # 第二阶段：骑手考勤（独立进程）与配送单（多进程并行分卷）并发执行，随后写出运单详情
    att_sources = [Path(p) for p in (source_files.get("attendance_detail") or []) if Path(p).is_file()]
    deliv_sources_chk = [Path(p) for p in (source_files.get("delivery_fee") or []) if Path(p).is_file()]
    big_bytes = sum(p.stat().st_size for p in att_sources + deliv_sources_chk)
    if att_sources and deliv_sources_chk and big_bytes >= 512 * 1024 and _can_spawn_child_pool():
        import multiprocessing
        from concurrent.futures import ProcessPoolExecutor

        att_path = backup_dir / f"{m_short}月骑手考勤{stamp}.xlsx"
        _mark_item("attendance_detail", status="running", filename=att_path.name, detail="独立进程并行清洗中...")
        log(f"开始并行归档「核算数据源」：{att_path.name} 与 配送单分卷...")
        ctx = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(max_workers=1, mp_context=ctx) as att_pool:
            att_fut = att_pool.submit(_archive_attendance_worker, {
                "att_sources": [str(p) for p in att_sources],
                "att_path": str(att_path),
            })
            backups.extend(_job_delivery())
            try:
                att_res = att_fut.result()
            except Exception as exc:
                att_res = {"att_rows": 0, "att_files": [], "elapsed": 0.0, "error": str(exc)}
        att_el = float(att_res.get("elapsed") or 0.0)
        att_err = str(att_res.get("error") or "")
        att_rows = int(att_res.get("att_rows") or 0)
        att_files = list(att_res.get("att_files") or [])
        if att_err:
            _mark_item("attendance_detail", status="error", elapsed_seconds=att_el, detail=att_err[:80])
            log(f"骑手考勤备份失败（不影响工资表）：{att_err}", "WARN")
        elif att_rows > 0:
            backups.append({
                "key": "attendance_detail",
                "filename": att_path.name,
                "path": att_files[0] if att_files else str(att_path),
                "files": att_files,
                "total_rows": att_rows,
            })
            _mark_item("attendance_detail", status="done", filename=att_path.name, total_rows=att_rows, elapsed_seconds=att_el)
            log(f"已存入「核算数据源」：{att_path.name}（全量清洗 {att_rows} 条，耗时 {att_el}s）")
        else:
            _mark_item("attendance_detail", status="done", filename=att_path.name, total_rows=0, elapsed_seconds=att_el, detail="无有效数据")
        backups.extend(_job_waybills())
    else:
        for big_job in (_job_attendance, _job_delivery, _job_waybills):
            backups.extend(big_job())

    _emit_progress("")
    return backups


def _audit_backup_subprocess_entry(result_q: Any, payload: dict[str, Any]) -> None:
    try:
        src_files = {
            k: [Path(p) for p in paths]
            for k, paths in (payload.get("source_files") or {}).items()
        }

        def _on_progress(items_snap: list[dict[str, Any]], current_name: str) -> None:
            try:
                result_q.put(("progress", items_snap, current_name))
            except Exception:
                pass

        def _on_log(msg: str, lvl: str = "INFO") -> None:
            try:
                result_q.put(("log", lvl, msg))
            except Exception:
                pass

        backups = generate_monthly_audit_backups(
            owner=str(payload.get("owner") or ""),
            city=str(payload.get("city") or ""),
            month=str(payload.get("month") or ""),
            start=str(payload.get("start") or ""),
            end=str(payload.get("end") or ""),
            source_files=src_files,
            target_dir=Path(payload["target_dir"]),
            exclude_separation=bool(payload.get("exclude_separation", True)),
            date_suffix=payload.get("date_suffix"),
            log_cb=_on_log,
            progress_cb=_on_progress,
        )
        result_q.put(("ok", backups, []))
    except Exception as exc:
        result_q.put(("error", f"{type(exc).__name__}: {exc}", []))


def generate_monthly_audit_backups_isolated(
    *,
    owner: str,
    city: str,
    month: str,
    start: str,
    end: str,
    source_files: dict[str, list[Path]],
    target_dir: Path,
    exclude_separation: bool = True,
    date_suffix: str | None = None,
    log_cb: Callable[[str, str], None] | None = None,
    progress_cb: Callable[[list[dict[str, Any]], str], None] | None = None,
    timeout_seconds: float = 300.0,
) -> list[dict[str, Any]]:
    """Run monthly audit backup generation in an isolated spawned subprocess so
    large DataFrames (e.g. 1.86M-order cities) are freed immediately on exit and
    never bloat the main FastAPI server process RSS. Streams per-file progress live.
    """
    import multiprocessing
    import queue as py_queue
    import time as _time

    ctx = multiprocessing.get_context("spawn")
    result_q = ctx.Queue()
    payload = {
        "owner": owner,
        "city": city,
        "month": month,
        "start": start,
        "end": end,
        "source_files": {k: [str(p) for p in paths] for k, paths in source_files.items()},
        "target_dir": str(target_dir),
        "exclude_separation": bool(exclude_separation),
        "date_suffix": date_suffix,
    }
    proc = ctx.Process(
        target=_audit_backup_subprocess_entry,
        args=(result_q, payload),
        name=f"ft-audit-{city}",
        daemon=False,
    )
    proc.start()

    def _terminate_tree() -> None:
        if not proc.is_alive():
            return
        if os.name == "nt" and proc.pid:
            try:
                import subprocess
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
            except Exception:
                pass
        if proc.is_alive():
            proc.terminate()
    deadline = _time.monotonic() + float(timeout_seconds)
    last_items_snap: list[dict[str, Any]] | None = None

    def _emit_aborted_items(reason: str) -> None:
        if progress_cb is None or not last_items_snap:
            return
        converged: list[dict[str, Any]] = []
        for it in last_items_snap:
            it_copy = dict(it)
            st = it_copy.get("status")
            if st == "running":
                it_copy["status"] = "error"
                it_copy["detail"] = reason
            elif st == "pending":
                it_copy["status"] = "error"
                it_copy["detail"] = "前置归档中断未执行"
            converged.append(it_copy)
        try:
            progress_cb(converged, "")
        except Exception:
            pass

    try:
        while True:
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                _terminate_tree()
                _emit_aborted_items(f"归档超时（>{int(timeout_seconds)}s）已终止")
                if log_cb:
                    log_cb(f"核算数据源生成超时（>{int(timeout_seconds)}s），已终止子进程", "WARN")
                return []
            try:
                msg = result_q.get(timeout=min(remaining, 2.0))
            except py_queue.Empty:
                if not proc.is_alive():
                    _emit_aborted_items("归档子进程意外退出")
                    if log_cb:
                        log_cb("核算数据源子进程意外退出（不影响工资表）", "WARN")
                    return []
                continue
            kind, data, extra = msg
            if kind == "log":
                if log_cb:
                    try:
                        log_cb(str(extra or ""), str(data or "INFO"))
                    except Exception:
                        pass
                continue
            if kind == "progress":
                last_items_snap = list(data or [])
                if progress_cb:
                    try:
                        progress_cb(last_items_snap, str(extra or ""))
                    except Exception:
                        pass
                continue
            for lvl, log_msg in (extra or []):
                if log_cb:
                    log_cb(log_msg, lvl)
            if kind == "ok":
                return list(data or [])
            if log_cb:
                log_cb(f"核算数据源生成异常（不影响工资表）：{data}", "WARN")
            return []
    finally:
        proc.join(timeout=10)
        if proc.is_alive():
            _terminate_tree()
            proc.join(timeout=5)
        try:
            result_q.close()
        except Exception:
            pass
