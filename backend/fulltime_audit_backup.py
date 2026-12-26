"""Cleaned monthly audit backup exports saved in `{output_dir}/查账底表/` alongside full-time payroll workbooks.

Produces 5 cleaned monthly audit backup files (named `{YYYY-MM}_{city}_...`):
1. `{YYYY-MM}_{city}_整月配送账单.csv`      — UTF-8-BOM CSV (split at 900k rows), preserves all original columns
                                             and original `详情`, appends `配送单分类` (`完成单` / `完成单-不准时`),
                                             retains completed orders only, excludes fraud & deduplicates by `运单号`,
                                             cleans `运单号`/`订单号` text IDs, numeric columns, and date/datetime columns.
2. `{YYYY-MM}_{city}_整月骑手考勤.csv`      — UTF-8-BOM CSV (split at 900k rows), full-month cleaned attendance
                                             (no 全天+排班+达成 truncation), cleans text numbers and text dates.
3. `{YYYY-MM}_{city}_整月运单详情.csv`      — UTF-8-BOM CSV (split at 900k rows), full-month cleaned waybills
                                             (reusing OrderCache or delivery_waybill), fraud & separation excluded.
4. `{YYYY-MM}_{city}_问题单明细.xlsx`       — Multi-sheet styled Excel workbook (剔除看板 + per-type sub-sheets with
                                             是否剔除/剔除原因 columns) for auditing and problem-order exclusion.
5. `{YYYY-MM}_{city}_问题单(汇总).xlsx`     — Single-sheet summary Excel workbook (工作表「问题单汇总」) for quick formulas.
"""
from __future__ import annotations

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
        for old in base_path.parent.glob(f"{stem}_第*部分{suf}"):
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


def _write_xlsx_split_df(
    df: pd.DataFrame,
    out_xlsx: Path,
    sheet_name: str,
    max_rows: int = EXCEL_SAFE_SPLIT_ROWS,
) -> list[Path]:
    import xlsxwriter

    out_xlsx.parent.mkdir(parents=True, exist_ok=True)
    _cleanup_split_variants(out_xlsx)
    total = len(df)
    if total == 0:
        return []
    parts = max(1, math.ceil(total / max_rows))
    headers = [str(c) for c in df.columns]
    written: list[Path] = []
    for p_idx in range(parts):
        chunk = df if parts == 1 else df.iloc[p_idx * max_rows : (p_idx + 1) * max_rows]
        target_p = out_xlsx if parts == 1 else out_xlsx.with_name(f"{out_xlsx.stem}_第{p_idx + 1}部分{out_xlsx.suffix}")
        tmp_path = target_p.with_name(f".{target_p.name}.{os.getpid()}.part")
        try:
            wb = xlsxwriter.Workbook(str(tmp_path), _xlsx_workbook_options())
            try:
                ws = wb.add_worksheet(sheet_name[:31])
                hdr_fmt = wb.add_format({
                    "font_name": "微软雅黑",
                    "font_size": 10,
                    "bold": True,
                    "bg_color": "#FCE4D3",
                    "align": "center",
                    "valign": "vcenter",
                })
                ws.write_row(0, 0, headers, hdr_fmt)
                ws.freeze_panes(1, 0)
                for col_idx, h in enumerate(headers):
                    w = 24 if any(k in h for k in ("站点", "团队", "时间", "日期", "运单")) else 14
                    ws.set_column(col_idx, col_idx, w)
                _write_df_rows_batched(ws, chunk)
            finally:
                wb.close()
            os.replace(tmp_path, target_p)
            written.append(target_p)
        finally:
            _safe_unlink(tmp_path)
    return written


def _write_xlsx_split_polars(
    pl_df,
    out_xlsx: Path,
    sheet_name: str,
    max_rows: int = EXCEL_SAFE_SPLIT_ROWS,
) -> list[Path]:
    import xlsxwriter

    out_xlsx.parent.mkdir(parents=True, exist_ok=True)
    _cleanup_split_variants(out_xlsx)
    total = pl_df.height
    if total == 0:
        return []
    parts = max(1, math.ceil(total / max_rows))
    headers = [str(c) for c in pl_df.columns]
    written: list[Path] = []
    for p_idx in range(parts):
        chunk = pl_df if parts == 1 else pl_df.slice(p_idx * max_rows, max_rows)
        target_p = out_xlsx if parts == 1 else out_xlsx.with_name(f"{out_xlsx.stem}_第{p_idx + 1}部分{out_xlsx.suffix}")
        tmp_path = target_p.with_name(f".{target_p.name}.{os.getpid()}.part")
        try:
            wb = xlsxwriter.Workbook(str(tmp_path), _xlsx_workbook_options())
            try:
                ws = wb.add_worksheet(sheet_name[:31])
                hdr_fmt = wb.add_format({
                    "font_name": "微软雅黑",
                    "font_size": 10,
                    "bold": True,
                    "bg_color": "#FCE4D3",
                    "align": "center",
                    "valign": "vcenter",
                })
                ws.write_row(0, 0, headers, hdr_fmt)
                ws.freeze_panes(1, 0)
                for col_idx, h in enumerate(headers):
                    w = 24 if any(k in h for k in ("站点", "团队", "时间", "日期", "运单")) else 14
                    ws.set_column(col_idx, col_idx, w)
                for r_idx, row_vals in enumerate(chunk.iter_rows(), 1):
                    ws.write_row(r_idx, 0, row_vals)
            finally:
                wb.close()
            os.replace(tmp_path, target_p)
            written.append(target_p)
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
    written: list[Path] = []
    for idx in range(parts):
        chunk = df.iloc[idx * max_rows : (idx + 1) * max_rows]
        part_path = out_csv.with_name(f"{out_csv.stem}_第{idx + 1}部分{out_csv.suffix}")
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
    written: list[Path] = []
    for idx in range(parts):
        chunk = pl_df.slice(idx * max_rows, max_rows)
        part_path = out_csv.with_name(f"{out_csv.stem}_第{idx + 1}部分{out_csv.suffix}")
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
        written_files = _write_xlsx_split_polars(cleaned_pl, out_csv, "整月配送账单")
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


def export_cleaned_attendance_xlsx(att_df: pd.DataFrame | None, out_path: Path) -> int:
    """Clean & export full-month attendance (retains all non-empty rows, cleans text numbers & text dates).
    Supports both `.csv` (UTF-8-BOM, split at 900k rows) and `.xlsx` depending on `out_path` suffix.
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

    _write_xlsx_split_df(df, out_path, "整月骑手考勤")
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
) -> int:
    """Export cleaned full-month waybill details to UTF-8-BOM CSV (split at 900k rows).
    Uses `waybill_df` if already loaded, otherwise reads cached daily parquet slices from
    `backend/.local_downloads/order_cache/{owner_hash}/sources.sqlite3` (zero duplicate download).
    """
    import polars as pl

    fraud_wbs = _extract_waybill_set(fraud_df)
    pl_df: pl.DataFrame | None = None

    if waybill_df is not None and not waybill_df.empty:
        cleaned_pd = _normalize_df_station_parens(_dedup_columns(waybill_df))
        pl_df = pl.DataFrame({
            str(c): ["" if pd.isna(v) else str(v) for v in cleaned_pd[c].tolist()]
            for c in cleaned_pd.columns
        })
    else:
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
    log_cb: Callable[[str, str], None] | None = None,
) -> list[dict[str, Any]]:
    """Generate the 5 cleaned monthly audit backup files in `{target_dir}/查账底表/`."""
    def log(msg: str, level: str = "INFO") -> None:
        if log_cb:
            log_cb(msg, level)

    file_prefix = f"{month}_{city}"
    target_dir.mkdir(parents=True, exist_ok=True)
    backup_dir = target_dir / "查账底表"
    backup_dir.mkdir(parents=True, exist_ok=True)

    # 先加载体积较小的 problem / fraud 供后续清洗与去重共用，大型文件按步骤逐项加载并释放，严格控制峰值内存
    small_frames = _load_source_frames({
        k: source_files.get(k, [])
        for k in ("problem", "fraud")
        if source_files.get(k)
    })
    problem_df = small_frames.get("problem")
    fraud_df = small_frames.get("fraud")

    backups: list[dict[str, Any]] = []

    # 1. {YYYY-MM}_{city}_整月配送账单.csv（UTF-8-BOM CSV，超 90 万行自动拆分为 _第1部分.csv / _第2部分.csv）
    deliv_path = backup_dir / f"{file_prefix}_整月配送账单.csv"
    deliv_sources = [Path(p) for p in (source_files.get("delivery_fee") or []) if Path(p).is_file()]
    if deliv_sources:
        try:
            if all(p.suffix.lower() == ".csv" for p in deliv_sources):
                d_stats = _export_cleaned_delivery_bill_from_csv_paths(
                    deliv_sources,
                    deliv_path,
                    problem_df=problem_df,
                    fraud_df=fraud_df,
                )
            else:
                deliv_df = _load_source_frames({"delivery_fee": deliv_sources}).get("delivery_fee")
                d_stats = export_cleaned_delivery_bill_csv(
                    deliv_df,
                    deliv_path,
                    problem_df=problem_df,
                    fraud_df=fraud_df,
                )
                del deliv_df
            gc.collect()
            if d_stats["total_rows"] > 0:
                part_count = len(d_stats.get("files") or [])
                backups.append({"key": "delivery_fee", "filename": deliv_path.name, "path": str(deliv_path), **d_stats})
                part_tip = f"（已按 90 万行拆分为 {part_count} 份）" if part_count > 1 else ""
                log(
                    f"已备份整月配送账单至「查账底表」{part_tip}：共 {d_stats['total_rows']} 条（完成单 {d_stats['valid_rows']} / "
                    f"完成单-不准时 {d_stats['late_rows']}，已剔除欺诈单 {d_stats['fraud_excluded']} 条）"
                )
        except Exception as exc:
            log(f"整月配送账单备份失败（不影响工资表）：{exc}", "WARN")

    # 2. {YYYY-MM}_{city}_整月骑手考勤.csv（UTF-8-BOM CSV，清洗文本数值与文本日期，超 90 万行自动拆分）
    att_path = backup_dir / f"{file_prefix}_整月骑手考勤.csv"
    if source_files.get("attendance_detail"):
        try:
            att_df = _load_source_frames({"attendance_detail": source_files["attendance_detail"]}).get("attendance_detail")
            att_rows = export_cleaned_attendance_xlsx(att_df, att_path)
            del att_df
            gc.collect()
            if att_rows > 0:
                backups.append({"key": "attendance_detail", "filename": att_path.name, "path": str(att_path), "total_rows": att_rows})
                log(f"已备份整月骑手考勤至「查账底表」：{att_path.name}（全量清洗 {att_rows} 条）")
        except Exception as exc:
            log(f"整月骑手考勤备份失败（不影响工资表）：{exc}", "WARN")

    # 3. {YYYY-MM}_{city}_整月运单详情.csv（UTF-8-BOM CSV，复用 OrderCache 或 delivery_waybill，超 90 万行自动拆分）
    wb_path = backup_dir / f"{file_prefix}_整月运单详情.csv"
    try:
        wb_df = (
            _load_source_frames({"delivery_waybill": source_files["delivery_waybill"]}).get("delivery_waybill")
            if source_files.get("delivery_waybill")
            else None
        )
        wb_rows = export_cleaned_waybills_csv(
            owner=owner,
            city=city,
            start=start,
            end=end,
            out_csv=wb_path,
            waybill_df=wb_df,
            fraud_df=fraud_df,
            exclude_separation=exclude_separation,
        )
        del wb_df
        gc.collect()
        if wb_rows > 0:
            backups.append({"key": "waybill_detail", "filename": wb_path.name, "path": str(wb_path), "total_rows": wb_rows})
            log(f"已备份整月运单详情至「查账底表」：{wb_path.name}（共 {wb_rows} 条）")
    except Exception as exc:
        log(f"整月运单详情备份失败（不影响工资表）：{exc}", "WARN")

    # 4. {YYYY-MM}_{city}_问题单明细.xlsx（多子表：剔除看板 + 各分类明细子表）
    # 5. {YYYY-MM}_{city}_问题单(汇总).xlsx（单表汇总：工作表「问题单汇总」）
    prob_sources = [Path(p) for p in (source_files.get("problem") or []) if Path(p).is_file()]
    prob_detail_sources, prob_summary_sources = _split_problem_xlsx_sources(prob_sources)

    # 若仅有旧版单表 CSV（无多子表明细工作簿），尝试从同次下载的 prepared 分片缓存离线重建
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
        try:
            copied_detail: list[str] = []
            for idx, src_p in enumerate(prob_detail_sources, 1):
                dst_name = (
                    f"{file_prefix}_问题单明细.xlsx"
                    if len(prob_detail_sources) == 1
                    else f"{file_prefix}_问题单明细_{idx}.xlsx"
                )
                dst_p = backup_dir / dst_name
                shutil.copy2(src_p, dst_p)
                copied_detail.append(str(dst_p))
            backups.append({
                "key": "problem_detail",
                "filename": Path(copied_detail[0]).name,
                "path": copied_detail[0],
                "files": copied_detail,
            })
            log(f"已备份问题单明细（含各分类子表）至「查账底表」：{', '.join(Path(p).name for p in copied_detail)}")
        except Exception as exc:
            log(f"问题单明细备份失败（不影响工资表）：{exc}", "WARN")

    if prob_summary_sources:
        try:
            copied_summary: list[str] = []
            for idx, src_p in enumerate(prob_summary_sources, 1):
                dst_name = (
                    f"{file_prefix}_问题单(汇总).xlsx"
                    if len(prob_summary_sources) == 1
                    else f"{file_prefix}_问题单(汇总)_{idx}.xlsx"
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
            if problem_df is not None and not problem_df.empty:
                summary_entry["total_rows"] = len(problem_df)
            backups.append(summary_entry)
            log(f"已备份问题单汇总至「查账底表」：{', '.join(Path(p).name for p in copied_summary)}")
        except Exception as exc:
            log(f"问题单汇总备份失败（不影响工资表）：{exc}", "WARN")
    elif problem_df is not None and not problem_df.empty:
        try:
            prob_sum_xlsx = backup_dir / f"{file_prefix}_问题单(汇总).xlsx"
            prob_written = _write_xlsx_split_df(problem_df, prob_sum_xlsx, "问题单汇总")
            backups.append({
                "key": "problem_summary",
                "filename": prob_sum_xlsx.name,
                "path": str(prob_sum_xlsx),
                "total_rows": len(problem_df),
                "files": [str(p) for p in prob_written],
            })
            log(f"已备份问题单汇总至「查账底表」：{prob_sum_xlsx.name}（共 {len(problem_df)} 条）")
        except Exception as exc:
            log(f"问题单汇总备份失败（不影响工资表）：{exc}", "WARN")

    return backups


def _audit_backup_subprocess_entry(result_q: Any, payload: dict[str, Any]) -> None:
    logs: list[tuple[str, str]] = []
    try:
        src_files = {
            k: [Path(p) for p in paths]
            for k, paths in (payload.get("source_files") or {}).items()
        }
        backups = generate_monthly_audit_backups(
            owner=str(payload.get("owner") or ""),
            city=str(payload.get("city") or ""),
            month=str(payload.get("month") or ""),
            start=str(payload.get("start") or ""),
            end=str(payload.get("end") or ""),
            source_files=src_files,
            target_dir=Path(payload["target_dir"]),
            exclude_separation=bool(payload.get("exclude_separation", True)),
            log_cb=lambda msg, lvl="INFO": logs.append((lvl, msg)),
        )
        result_q.put(("ok", backups, logs))
    except Exception as exc:
        result_q.put(("error", f"{type(exc).__name__}: {exc}", logs))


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
    log_cb: Callable[[str, str], None] | None = None,
    timeout_seconds: float = 300.0,
) -> list[dict[str, Any]]:
    """Run monthly audit backup generation in an isolated spawned subprocess so
    large DataFrames (e.g. 1.86M-order cities) are freed immediately on exit and
    never bloat the main FastAPI server process RSS.
    """
    import multiprocessing
    import queue as py_queue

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
    }
    proc = ctx.Process(
        target=_audit_backup_subprocess_entry,
        args=(result_q, payload),
        name=f"ft-audit-{city}",
        daemon=True,
    )
    proc.start()
    try:
        try:
            kind, data, logs = result_q.get(timeout=timeout_seconds)
        except py_queue.Empty:
            if proc.is_alive():
                proc.terminate()
            if log_cb:
                log_cb(f"查账底表生成超时（>{int(timeout_seconds)}s），已终止子进程", "WARN")
            return []
        for lvl, msg in logs:
            if log_cb:
                log_cb(msg, lvl)
        if kind == "ok":
            return list(data or [])
        if log_cb:
            log_cb(f"查账底表生成异常（不影响工资表）：{data}", "WARN")
        return []
    finally:
        proc.join(timeout=10)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=5)
        try:
            result_q.close()
        except Exception:
            pass
