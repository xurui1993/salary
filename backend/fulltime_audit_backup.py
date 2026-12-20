"""Cleaned single-file monthly audit backup exports saved alongside full-time payroll workbooks.

Produces 3 cleaned, single-file audit backups in the same directory as the payroll workbook:
1. `{M}月{city}整月骑手考勤.xlsx`  — full-month cleaned attendance (no 全天+排班+达成 truncation).
2. `{M}月{city}整月配送账单.csv`   — completed orders only (完成单 + 完成单-不准时), fraud excluded,
                                    explicitly distinguishing 完成单 vs 完成单-不准时.
3. `{M}月{city}整月运单详情.csv`   — full-month cleaned waybills (reusing OrderCache or delivery_waybill,
                                    zero duplicate remote download), fraud & separation excluded.
"""
from __future__ import annotations

import hashlib
import io
import math
import os
from pathlib import Path
import shutil
import sqlite3
from typing import Any, Callable

import pandas as pd

EXCEL_SAFE_SPLIT_ROWS = 900_000


def _cleanup_split_variants(base_path: Path) -> None:
    stem, suf = base_path.stem, base_path.suffix
    if base_path.exists():
        base_path.unlink(missing_ok=True)
    if base_path.parent.is_dir():
        for old in base_path.parent.glob(f"{stem}_第*部分{suf}"):
            old.unlink(missing_ok=True)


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
            wb = xlsxwriter.Workbook(
                str(tmp_path),
                {
                    "constant_memory": True,
                    "strings_to_numbers": False,
                    "strings_to_urls": False,
                    "strings_to_formulas": False,
                },
            )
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
                cols_list = [chunk[c].where(pd.notna(chunk[c]), None).tolist() for c in chunk.columns]
                for r_idx, row_vals in enumerate(zip(*cols_list), 1):
                    ws.write_row(r_idx, 0, row_vals)
            finally:
                wb.close()
            os.replace(tmp_path, target_p)
            written.append(target_p)
        finally:
            tmp_path.unlink(missing_ok=True)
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
            wb = xlsxwriter.Workbook(
                str(tmp_path),
                {
                    "constant_memory": True,
                    "strings_to_numbers": False,
                    "strings_to_urls": False,
                    "strings_to_formulas": False,
                },
            )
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
            tmp_path.unlink(missing_ok=True)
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
            tmp_path.unlink(missing_ok=True)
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
            tmp_path.unlink(missing_ok=True)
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
            tmp_path.unlink(missing_ok=True)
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
            tmp_path.unlink(missing_ok=True)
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


def export_cleaned_delivery_bill_csv(
    delivery_df: pd.DataFrame | None,
    out_csv: Path,
    *,
    problem_df: pd.DataFrame | None = None,
    fraud_df: pd.DataFrame | None = None,
) -> dict[str, int]:
    """Clean & export full-month delivery bill to a single UTF-8-BOM CSV:
    - Retains only completed orders (完成单 + 完成单-超时 / 完成单-不准时).
    - Excludes fraud orders (欺诈单) and deduplicates by 运单号.
    - Distinguishes 「完成单」 vs 「完成单-不准时」 via both `详情` and `配送单分类`.
    """
    stats = {"total_rows": 0, "valid_rows": 0, "late_rows": 0, "fraud_excluded": 0}
    if delivery_df is None or delivery_df.empty:
        return stats

    df = _normalize_df_station_parens(delivery_df)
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

    if detail_col:
        df[detail_col] = categories
    if "配送单分类" not in df.columns:
        insert_pos = (df.columns.get_loc(detail_col) + 1) if detail_col else len(df.columns)
        df.insert(insert_pos, "配送单分类", categories)
    else:
        df["配送单分类"] = categories

    if out_csv.suffix.lower() == ".xlsx":
        written_files = _write_xlsx_split_df(df, out_csv, "整月配送账单")
    else:
        written_files = _write_pandas_csv_split(df, out_csv)
    stats["total_rows"] = len(df)
    stats["files"] = [str(p) for p in written_files]
    return stats


def export_cleaned_attendance_xlsx(att_df: pd.DataFrame | None, out_xlsx: Path) -> int:
    """Clean & export full-month attendance to a single styled `.xlsx` (retains all non-empty rows)."""
    if att_df is None or att_df.empty:
        return 0
    df = _normalize_df_station_parens(att_df)
    # Drop completely empty rows
    df = df.dropna(how="all")
    if df.empty:
        return 0

    import xlsxwriter

    out_xlsx.parent.mkdir(parents=True, exist_ok=True)
    _cleanup_split_variants(out_xlsx)
    total = len(df)
    parts = max(1, math.ceil(total / EXCEL_SAFE_SPLIT_ROWS))
    headers = [str(c) for c in df.columns]
    for p_idx in range(parts):
        chunk = df if parts == 1 else df.iloc[p_idx * EXCEL_SAFE_SPLIT_ROWS : (p_idx + 1) * EXCEL_SAFE_SPLIT_ROWS]
        target_p = out_xlsx if parts == 1 else out_xlsx.with_name(f"{out_xlsx.stem}_第{p_idx + 1}部分{out_xlsx.suffix}")
        tmp_path = target_p.with_name(f".{target_p.name}.{os.getpid()}.part")
        try:
            wb = xlsxwriter.Workbook(
                str(tmp_path),
                {
                    "constant_memory": True,
                    "strings_to_numbers": False,
                    "strings_to_urls": False,
                    "strings_to_formulas": False,
                },
            )
            try:
                ws = wb.add_worksheet("整月骑手考勤")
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
                    w = 24 if any(k in h for k in ("站点", "团队", "时间", "日期")) else 14
                    ws.set_column(col_idx, col_idx, w)
                cols_list = [chunk[c].where(pd.notna(chunk[c]), None).tolist() for c in chunk.columns]
                for r_idx, row_vals in enumerate(zip(*cols_list), 1):
                    ws.write_row(r_idx, 0, row_vals)
            finally:
                wb.close()
            os.replace(tmp_path, target_p)
        finally:
            tmp_path.unlink(missing_ok=True)
    return total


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
    """Export cleaned full-month waybill details to a single UTF-8-BOM CSV.
    Uses `waybill_df` if already loaded, otherwise reads cached daily parquet slices from
    `backend/.local_downloads/order_cache/{owner_hash}/sources.sqlite3` (zero duplicate download).
    """
    import polars as pl

    fraud_wbs = _extract_waybill_set(fraud_df)
    pl_df: pl.DataFrame | None = None

    if waybill_df is not None and not waybill_df.empty:
        cleaned_pd = _normalize_df_station_parens(waybill_df)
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
            pl.col(wb_col).cast(pl.Utf8).str.strip_chars().str.replace(r"\.0+$", "").alias("__wb_norm")
        )
        if fraud_wbs:
            pl_df = pl_df.filter(~pl.col("__wb_norm").is_in(list(fraud_wbs)))
        pl_df = pl_df.unique(subset=["__wb_norm"], keep="first", maintain_order=True).drop("__wb_norm")

    if out_csv.suffix.lower() == ".xlsx":
        _write_xlsx_split_polars(pl_df, out_csv, "整月运单详情")
    else:
        _write_polars_csv_split(pl_df, out_csv)
    return pl_df.height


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
    """Generate the 3 cleaned monthly audit backup files in `target_dir` alongside the payroll workbook."""
    def log(msg: str, level: str = "INFO") -> None:
        if log_cb:
            log_cb(msg, level)

    month_short = month.split("-")[-1].lstrip("0") if "-" in month else month
    target_dir.mkdir(parents=True, exist_ok=True)
    backup_dir = target_dir / "查账底表"
    backup_dir.mkdir(parents=True, exist_ok=True)
    frames = _load_source_frames({
        k: source_files.get(k, [])
        for k in ("delivery_fee", "problem", "fraud", "attendance_detail", "delivery_waybill")
        if source_files.get(k)
    })

    backups: list[dict[str, Any]] = []

    # 1. 整月配送账单.xlsx（超 90 万行自动拆分为 _第1部分.xlsx / _第2部分.xlsx，存放于「查账底表/」）
    deliv_path = backup_dir / f"{month_short}月{city}整月配送账单.xlsx"
    try:
        d_stats = export_cleaned_delivery_bill_csv(
            frames.get("delivery_fee"),
            deliv_path,
            problem_df=frames.get("problem"),
            fraud_df=frames.get("fraud"),
        )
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

    # 2. 整月骑手考勤.xlsx（全量清洗，超 90 万行自动拆分，存放于「查账底表/」）
    att_path = backup_dir / f"{month_short}月{city}整月骑手考勤.xlsx"
    try:
        att_rows = export_cleaned_attendance_xlsx(frames.get("attendance_detail"), att_path)
        if att_rows > 0:
            backups.append({"key": "attendance_detail", "filename": att_path.name, "path": str(att_path), "total_rows": att_rows})
            log(f"已备份整月骑手考勤至「查账底表」：{att_path.name}（全量清洗 {att_rows} 条）")
    except Exception as exc:
        log(f"整月骑手考勤备份失败（不影响工资表）：{exc}", "WARN")

    # 3. 整月运单详情.xlsx（复用 OrderCache 或 delivery_waybill，超 90 万行自动拆分，存放于「查账底表/」）
    wb_path = backup_dir / f"{month_short}月{city}整月运单详情.xlsx"
    try:
        wb_rows = export_cleaned_waybills_csv(
            owner=owner,
            city=city,
            start=start,
            end=end,
            out_csv=wb_path,
            waybill_df=frames.get("delivery_waybill"),
            fraud_df=frames.get("fraud"),
            exclude_separation=exclude_separation,
        )
        if wb_rows > 0:
            backups.append({"key": "waybill_detail", "filename": wb_path.name, "path": str(wb_path), "total_rows": wb_rows})
            log(f"已备份整月运单详情至「查账底表」：{wb_path.name}（共 {wb_rows} 条）")
    except Exception as exc:
        log(f"整月运单详情备份失败（不影响工资表）：{exc}", "WARN")

    # 4. 问题单明细.xlsx（存放于「查账底表/」，与主工资表分开；若原文件为 CSV 则自动转为 XLSX 方便写公式）
    prob_sources = [Path(p) for p in (source_files.get("problem") or []) if Path(p).is_file()]
    prob_xlsx_sources = [p for p in prob_sources if p.suffix.lower() == ".xlsx"]
    if prob_xlsx_sources:
        try:
            copied_prob: list[str] = []
            for idx, src_p in enumerate(prob_xlsx_sources, 1):
                dst_name = (
                    f"{month_short}月{city}问题单明细.xlsx"
                    if len(prob_xlsx_sources) == 1
                    else f"{month_short}月{city}问题单明细_{idx}.xlsx"
                )
                dst_p = backup_dir / dst_name
                shutil.copy2(src_p, dst_p)
                copied_prob.append(str(dst_p))
            backups.append({
                "key": "problem_detail",
                "filename": Path(copied_prob[0]).name,
                "path": copied_prob[0],
                "files": copied_prob,
            })
            log(f"已备份问题单明细至「查账底表」：{', '.join(Path(p).name for p in copied_prob)}")
        except Exception as exc:
            log(f"问题单明细备份失败（不影响工资表）：{exc}", "WARN")
    elif frames.get("problem") is not None and not frames["problem"].empty:
        try:
            prob_xlsx = backup_dir / f"{month_short}月{city}问题单明细.xlsx"
            prob_written = _write_xlsx_split_df(frames["problem"], prob_xlsx, "问题单明细")
            backups.append({
                "key": "problem_detail",
                "filename": prob_xlsx.name,
                "path": str(prob_xlsx),
                "total_rows": len(frames["problem"]),
                "files": [str(p) for p in prob_written],
            })
            log(f"已备份问题单明细至「查账底表」：{prob_xlsx.name}（共 {len(frames['problem'])} 条）")
        except Exception as exc:
            log(f"问题单明细备份失败（不影响工资表）：{exc}", "WARN")

    return backups
