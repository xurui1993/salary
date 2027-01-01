"""Full-time payroll calculation engine (Taobao Shangou / Fengshen first phase).

Core business rules:
1. Full-staff roster: union of (team_name, rider_id) from monthly Fengshen bill
   and delivery fee records, excluding riders whose Fengshen bill total orders == 0.
2. Cross-station attendance merge: determine each rider's main station (the station
   with the highest total orders in the month); for cross-station riders, merge
   daily `有效在线时长` and `有效完成单` into the main station row per day.
3. Sanya `全城送订单`: keep only rows where 标品 == '全城送', and backfill
   `全城送距离(km)` from Fengshen `delivery_waybill` by 运单号.
4. Preserve all built-in Excel formulas in summary/deduction/source sheets (never
   overwrite with deduction config rules) and keep offline helper sheets intact.
"""
from __future__ import annotations

import calendar
from copy import copy
import datetime as dt
import math
from pathlib import Path
import re
from typing import Any, Callable
import warnings

import openpyxl
from openpyxl.cell.cell import MergedCell
from openpyxl.formula.translate import Translator
from openpyxl.styles import Alignment, Border, Font, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.formula import ArrayFormula
import pandas as pd

from fulltime_abnormal_exit import compute_abnormal_and_exit_remarks
from fulltime_analysis import build_or_sync_analysis_sheet, unify_fulltime_workbook_styles
from fulltime_fast_writer import FAST_SHEET_MIN_ROWS, FulltimeFastSheetWriter
from fulltime_template_spec import FulltimeTemplateSpec, SheetSpec, inspect_fulltime_template

warnings.filterwarnings("ignore", category=UserWarning, module="openpyxl")

_CELL_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?P<sheet>(?:'[^']+'|[A-Za-z0-9_\u4e00-\u9fff]+)!)?(?P<col>\$?[A-Z]{1,3})(?P<row>\$?\d+)(?![A-Za-z0-9_])"
)
_HMS_QUOTE_RE = re.compile(r"^(?:(\d+):)?(?:(\d+)')?(?:(\d+)'')?$")
_HMS_COLON_RE = re.compile(r"^(\d+):(\d{1,2}):(\d{1,2})$")
_HMS_CN_RE = re.compile(r"^(?:(\d+)\s*小时)?\s*(?:(\d+)\s*分(?:钟)?)?\s*(?:(\d+)\s*秒)?$")
_DATE_ONLY_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:\s+00:00:00)?$")
_DATETIME_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})\s+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?$")

# 始终保持文本格式的超长单号/证件号列名（避免 Excel 15 位以上精度丢失）
_KEEP_TEXT_HEADERS = frozenset({
    "运单号", "运单id", "订单号", "账单id", "商家订单流水号", "手机号", "骑手手机号",
    "收款人手机号码", "身份证", "骑手身份证", "收款人身份证号码", "违规编号",
    "新人礼活动id", "新人礼实例id", "活动id", "代理商id",
})
# 需要转成整型数字的短 ID 列（≤14位纯数字，确保与模板 SUMIFS/MATCH/XLOOKUP 类型一致且无文本绿三角）
_INT_ID_HEADERS = frozenset({
    "骑手id", "人员id", "站点id", "团队id", "骑手所属站点id", "邀请人id", "新人id",
    "邀请团队id", "入职团队id", "代理商id", "门店id", "商id", "商圈id", "平台商家id",
})
# 必须转成数值的金额/计数/时长小时列
_NUMERIC_HEADERS = frozenset({
    "金额", "有效完成单", "活跃天数", "入职时长", "目标出勤得分", "出勤得分",
    "目标完单量", "完单量", "被推荐人奖励", "有效在线时长.1",
})
# 需要转成 Excel 日期的列名
_DATE_HEADERS = frozenset({
    "日期", "账单日期", "数据日期", "考勤日期", "账单时间", "最新入职时间", "最新离职时间",
})


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    text = str(value).strip()
    if text.lower() in ("nan", "none", "null", "——", "--"):
        return ""
    return text


def _norm_rider_id(value: Any) -> str:
    text = _clean_text(value)
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def _to_float(value: Any) -> float:
    text = _clean_text(value).replace(",", "")
    if not text:
        return 0.0
    try:
        v = float(text)
        return 0.0 if math.isnan(v) else v
    except ValueError:
        return 0.0


def rewrite_formula_sheet_refs(formula: str, rename_map: dict[str, str]) -> str:
    """Safely rewrite sheet references in an Excel formula according to `rename_map`."""
    if not formula or not rename_map:
        return formula
    out = formula
    for old_name in sorted(rename_map.keys(), key=len, reverse=True):
        new_name = rename_map[old_name]
        if old_name == new_name:
            continue
        esc_old = re.escape(old_name)
        need_quote = bool(re.search(r"[\s\-\+\&\(\)（）\.]", new_name))
        new_ref = f"'{new_name}'!" if need_quote else f"{new_name}!"
        out = re.sub(rf"'{esc_old}'!", new_ref, out)
        out = re.sub(rf"(?<![\w\u4e00-\u9fff']){esc_old}!", new_ref, out)
    return out


def apply_live_sheet_date_suffix(wb, date_suffix: str, target_bases: tuple[str, ...] = ("风神骑手账单", "骑手支付绑定", "骑手详情")) -> dict[str, str]:
    """Rename live-updating sheets (`风神骑手账单`/`骑手支付绑定`/`骑手详情`) to `{base}{MMDD}`
    and rewrite all cross-sheet formula references across the workbook.
    """
    if not date_suffix or not re.fullmatch(r"\d{4}", date_suffix):
        return {}
    rename_map: dict[str, str] = {}
    for sn in list(wb.sheetnames):
        for base in target_bases:
            if sn == base or re.fullmatch(rf"{re.escape(base)}\d{{4}}", sn):
                new_name = f"{base}{date_suffix}"
                if sn != new_name and new_name not in wb.sheetnames:
                    rename_map[sn] = new_name
                break
    if not rename_map:
        return {}
    for old_name, new_name in rename_map.items():
        wb[old_name].title = new_name
    # 跳过纯数据底表（动辄数万行且无跨表公式），仅扫描汇总/规则/手工表以大幅提速
    _pure_data_prefixes = (
        "风神骑手账单", "骑手支付绑定", "骑手详情", "有效出勤天",
        "问题单", "违规索赔", "骑手考勤", "全城送订单", "配送单", "考核配送明细", "线上内推",
    )
    for sn in wb.sheetnames:
        if any(sn == p or sn.startswith(p) for p in _pure_data_prefixes):
            continue
        ws = wb[sn]
        for row in ws.iter_rows():
            for cell in row:
                val = cell.value
                if isinstance(val, ArrayFormula):
                    new_t = rewrite_formula_sheet_refs(val.text, rename_map)
                    if new_t != val.text:
                        cell.value = ArrayFormula(val.ref, new_t)
                elif isinstance(val, str) and val.startswith("="):
                    new_t = rewrite_formula_sheet_refs(val, rename_map)
                    if new_t != val:
                        cell.value = new_t
    return rename_map


def _norm_header(value: Any) -> str:
    return re.sub(r"[\s\r\n]+", "", str(value or "")).strip().lower()


def _norm_station_parens(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    if "（" in value or "）" in value:
        return value.replace("（", "(").replace("）", ")")
    return value


def _norm_station_key(name: str) -> str:
    """Normalized station key for fallback matching (unifies parentheses & strips -UB/_新专送)."""
    s = _clean_text(name).replace("（", "(").replace("）", ")").replace(" ", "")
    s = re.sub(r"(?:_新专送|-新专送|-UB|_UB)$", "", s, flags=re.IGNORECASE)
    return s.replace("-", "").replace("_", "").lower()


def _normalize_df_station_parens(df: pd.DataFrame | None) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame() if df is None else df
    out = df
    for col in df.columns:
        cn = _norm_header(col)
        if any(k in cn for k in ("团队名称", "站点名称", "所属站点", "站点", "团队")) and "id" not in cn:
            series = df[col]
            if (pd.api.types.is_string_dtype(series) or series.dtype == object) and series.astype(str).str.contains(r"[（）]", regex=True, na=False).any():
                if out is df:
                    out = df.copy()
                out[col] = series.map(_norm_station_parens)
    return out


def _backfill_delivery_distance_if_needed(
    delivery_df: pd.DataFrame,
    waybill_df: pd.DataFrame,
    spec: FulltimeTemplateSpec,
) -> tuple[pd.DataFrame, int]:
    """If template's delivery_fee sheet expects a distance column (e.g. 韶关 '订单距离(km)'),
    backfill it from waybill_df by 运单号 (converting meters -> km when values > 50).
    """
    if delivery_df is None or delivery_df.empty or waybill_df is None or waybill_df.empty:
        return delivery_df, 0
    dist_candidate_roles = ("delivery_fee", "dongguan_rtmart_reward", "tianjin_distance_subsidy")
    target_dist_hdr = None
    for role_c in dist_candidate_roles:
        s_match = next((s for s in spec.source_sheets if s.role == role_c), None)
        if s_match is not None:
            hdr = next((h for h in s_match.headers if "距离" in str(h) and "补贴" not in str(h) and "奖励" not in str(h)), None)
            if hdr:
                target_dist_hdr = hdr
                break
    if not target_dist_hdr:
        return delivery_df, 0
    d_cols = [str(c) for c in delivery_df.columns]
    if any("距离" in c for c in d_cols):
        return delivery_df, 0
    d_wb_col = _find_col(d_cols, ("运单号", "运单id", "配送单号"), ("运单号", "运单id"))
    w_cols = [str(c) for c in waybill_df.columns]
    w_wb_col = _find_col(w_cols, ("运单id", "运单ID", "运单号", "配送单号"), ("运单id", "运单号"))
    w_dist_col = _find_col(w_cols, ("订单距离(km)", "配送距离", "骑手配送距离", "导航距离", "距离"), ("距离",))
    if not (d_wb_col and w_wb_col and w_dist_col):
        return delivery_df, 0
    dist_map: dict[str, float] = {}
    for raw_w, raw_d in zip(waybill_df[w_wb_col].tolist(), waybill_df[w_dist_col].tolist()):
        w_no = _clean_order_no(raw_w)
        if not w_no:
            continue
        val = _to_float(raw_d)
        if val > 0:
            km = round(val / 1000.0, 3) if val > 50.0 else round(val, 3)
            dist_map[str(w_no)] = km
    if not dist_map:
        return delivery_df, 0
    out = delivery_df.copy()
    matched = 0
    vals: list[Any] = []
    for raw_w in out[d_wb_col].tolist():
        w_no = _clean_order_no(raw_w)
        km = dist_map.get(str(w_no)) if w_no else None
        if km is not None:
            matched += 1
        vals.append(km)
    out[target_dist_hdr] = vals
    return out, matched


def _parse_number_or_keep(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            return None
        return value
    text = _clean_text(value).replace(",", "")
    if not text:
        return None
    if re.fullmatch(r"-?\d+", text):
        try:
            return int(text)
        except ValueError:
            return text
    if re.fullmatch(r"-?\d+\.\d+", text):
        try:
            num = float(text)
            return int(num) if num.is_integer() and abs(num) < 1e15 else num
        except ValueError:
            return text
    return value


def _parse_duration_to_hours(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            return None
        return round(float(value), 3)
    text = _clean_text(value)
    if not text:
        return 0.0
    m = _HMS_QUOTE_RE.match(text)
    if m and any(g is not None for g in m.groups()):
        h = int(m.group(1) or 0)
        mi = int(m.group(2) or 0)
        sec = int(m.group(3) or 0)
        return round(h + mi / 60.0 + sec / 3600.0, 3)
    m = _HMS_COLON_RE.match(text)
    if m:
        h, mi, sec = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return round(h + mi / 60.0 + sec / 3600.0, 3)
    m = _HMS_CN_RE.match(text)
    if m and any(g is not None for g in m.groups()):
        h = int(m.group(1) or 0)
        mi = int(m.group(2) or 0)
        sec = int(m.group(3) or 0)
        return round(h + mi / 60.0 + sec / 3600.0, 3)
    try:
        return round(float(text), 3)
    except ValueError:
        return value


def _format_overtime_reason(value: Any) -> str:
    text = _clean_text(value)
    if not text:
        return ""
    m = _HMS_COLON_RE.match(text)
    if m:
        h, mi, sec = int(m.group(1)), int(m.group(2)), int(m.group(3))
        total_min = h * 60 + mi
        parts = []
        if total_min > 0:
            parts.append(f"{total_min}分钟")
        if sec > 0 or not parts:
            parts.append(f"{sec}秒")
        return "超平台T" + "".join(parts)
    return f"超平台T{text}" if not text.startswith("超平台T") else text


def _parse_excel_date(value: Any, keep_time: bool = False) -> Any:
    if value is None:
        return None
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        return value.to_pydatetime() if keep_time else value.date()
    if isinstance(value, dt.datetime):
        return value if keep_time else value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, float) and math.isnan(value):
        return None
    text = _clean_text(value)
    if not text:
        return None
    m = _DATE_ONLY_RE.match(text)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return text
    m = _DATETIME_RE.match(text)
    if m:
        try:
            parsed = dt.datetime(
                int(m.group(1)), int(m.group(2)), int(m.group(3)),
                int(m.group(4)), int(m.group(5)), int(m.group(6) or 0),
            )
            return parsed if keep_time else parsed.date()
        except ValueError:
            return text
    return text


def _clean_order_no(value: Any) -> Any:
    text = _clean_text(value)
    if not text:
        return None
    return text.lstrip("'").strip() or None


def _find_col(columns: list[str], candidates: tuple[str, ...], contains: tuple[str, ...] = ()) -> str | None:
    norm_map = {_norm_header(c): c for c in columns}
    for cand in candidates:
        key = _norm_header(cand)
        if key in norm_map:
            return norm_map[key]
    for sub in contains:
        sub_key = _norm_header(sub)
        for norm, orig in norm_map.items():
            if sub_key in norm:
                return orig
    return None


def _repair_ns0_workbook_xlsx_bytes(path: Path) -> bytes:
    """Fix legacy ElementTree `ns0:`/`ns1:` prefixes in xl/workbook.xml in-memory so fastexcel/calamine can read it."""
    import io
    import xml.etree.ElementTree as ET
    import zipfile

    ns_main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ET.register_namespace("", ns_main)
    ET.register_namespace("r", ns_rel)

    buf = io.BytesIO()
    with zipfile.ZipFile(path, "r") as src, zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == "xl/workbook.xml":
                root = ET.fromstring(data)
                data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            dst.writestr(info.filename, data)
    return buf.getvalue()


def _read_tabular_file(path: Path) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix == ".parquet":
        try:
            import polars as pl
            schema_names = pl.read_parquet_schema(path)
            want = [
                c for c in (
                    "运单id", "运单ID", "运单号", "配送单号", "配送标品", "标品",
                    "订单距离(km)", "配送距离(km)", "配送距离", "骑手配送距离", "骑手送单距离", "订单距离",
                    "欺诈是否成立", "站点名称", "团队名称", "运单状态", "详情",
                )
                if c in schema_names
            ]
            pl_df = pl.read_parquet(path, columns=want) if want else pl.read_parquet(path)
            return pd.DataFrame(pl_df.to_dict(as_series=False))
        except Exception:
            try:
                return pd.read_parquet(path)
            except Exception:
                return pd.DataFrame()
    if suffix == ".csv":
        try:
            if path.stat().st_size >= 256 * 1024:
                import polars as pl
                pl_df = pl.read_csv(
                    path,
                    encoding="utf8-lossy",
                    infer_schema_length=0,
                    truncate_ragged_lines=True,
                    ignore_errors=True,
                )
                pdf = pd.DataFrame(pl_df.to_dict(as_series=False))
                pdf.columns = [str(c).lstrip("\ufeff") for c in pdf.columns]
                return pdf
        except Exception:
            pass
        for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
            try:
                return pd.read_csv(path, dtype=object, encoding=enc)
            except Exception:
                continue
        return pd.DataFrame()
    if suffix in (".xlsx", ".xls"):
        if suffix == ".xlsx":
            try:
                import fastexcel
                try:
                    excel = fastexcel.read_excel(str(path))
                except Exception as fe_exc:
                    if "Unrecognized sheet:type" in str(fe_exc):
                        excel = fastexcel.read_excel(_repair_ns0_workbook_xlsx_bytes(path))
                    else:
                        raise
                if excel.sheet_names:
                    pl_df = excel.load_sheet(0, dtypes="string").to_polars()
                    return pd.DataFrame(pl_df.to_dict(as_series=False))
            except Exception:
                pass
        for engine in ("calamine", "openpyxl", None):
            try:
                if engine:
                    return pd.read_excel(path, dtype=object, engine=engine)
                return pd.read_excel(path, dtype=object)
            except Exception:
                continue
    return pd.DataFrame()


def _read_problem_workbook(path: Path) -> pd.DataFrame:
    """Read multi-sheet problem order workbook (差评/投诉/物流责/不准时单), skipping 剔除看板/汇总,
    and normalize each sheet's columns to the unified problem-order schema.
    Uses fastexcel (Rust) when available for 15x faster multi-sheet parsing.
    """
    skip_kw = ("看板", "汇总", "统计", "源头")
    sheet_dfs: list[tuple[str, pd.DataFrame]] = []
    loaded_via_fastexcel = False
    if path.suffix.lower() == ".xlsx":
        try:
            import fastexcel
            excel = fastexcel.read_excel(str(path))
            names = list(excel.sheet_names)
            if len(names) <= 1:
                if not names:
                    return pd.DataFrame()
                pl_df = excel.load_sheet(names[0], dtypes="string").to_polars()
                return pd.DataFrame(pl_df.to_dict(as_series=False))
            for sname in names:
                sheet_label = str(sname).strip()
                if any(k in sheet_label for k in skip_kw):
                    continue
                pl_df = excel.load_sheet(sname, dtypes="string").to_polars()
                df = pd.DataFrame(pl_df.to_dict(as_series=False))
                if not df.empty:
                    sheet_dfs.append((sheet_label, df))
            loaded_via_fastexcel = True
        except Exception:
            sheet_dfs = []
            loaded_via_fastexcel = False

    if not loaded_via_fastexcel:
        try:
            xls = pd.ExcelFile(path, engine="openpyxl")
        except Exception:
            return _read_tabular_file(path)
        try:
            names = list(xls.sheet_names)
            if len(names) <= 1:
                return xls.parse(names[0], dtype=object) if names else pd.DataFrame()
            for sname in names:
                sheet_label = str(sname).strip()
                if any(k in sheet_label for k in skip_kw):
                    continue
                df = xls.parse(sname, dtype=object)
                if not df.empty:
                    sheet_dfs.append((sheet_label, df))
        finally:
            xls.close()

    parts: list[pd.DataFrame] = []
    for sheet_label, df in sheet_dfs:
        col_map = {_norm_header(c): c for c in df.columns}

        def _pick(*cands: str) -> pd.Series:
            for cand in cands:
                orig = col_map.get(_norm_header(cand))
                if orig is not None:
                    return df[orig]
            return pd.Series([None] * len(df), index=df.index)

        type_series = _pick("类型", "问题类型")
        if type_series.isna().all():
            type_series = pd.Series([sheet_label] * len(df), index=df.index)

        date_series = _pick("日期", "运单完成时间", "骑手送达时间")
        waybill_series = _pick("运单号", "运单id", "订单号")
        rid_series = _pick("骑手id", "骑手ID")
        name_series = _pick("配送员姓名", "骑手名称", "骑手姓名")
        team_series = _pick("团队名称", "站点名称", "所属站点")

        if "事件原因" in col_map:
            reason_series = df[col_map["事件原因"]]
        elif "不准时" in sheet_label:
            reason_series = _pick("超平台期望送达时长").apply(_format_overtime_reason)
        elif "物流责" in sheet_label:
            reason_series = _pick("违规原因").where(_pick("违规原因").notna(), _pick("违规类型"))
        else:
            reason_series = _pick("违规类型").where(_pick("违规类型").notna(), _pick("违规原因"))

        excl_series = _pick("是否剔除")
        excl_reason_series = _pick("剔除原因")

        norm_df = pd.DataFrame({
            "类型": type_series,
            "日期": date_series,
            "运单号": waybill_series,
            "骑手id": rid_series,
            "配送员姓名": name_series,
            "团队名称": team_series,
            "事件原因": reason_series,
            "是否剔除": excl_series,
            "剔除原因": excl_reason_series,
        })
        used_norms = {
            _norm_header(k) for k in ("类型", "日期", "运单号", "骑手id", "配送员姓名", "团队名称", "事件原因", "是否剔除", "剔除原因")
        }
        for orig_c in df.columns:
            if _norm_header(orig_c) not in used_norms and orig_c not in norm_df.columns:
                norm_df[orig_c] = df[orig_c]
        parts.append(norm_df)
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


def _filter_attendance_detail(att_df: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    """Filter attendance detail to 全天 + 排班 + 达成 rows (matching payroll formulas & reference workbook)."""
    if att_df is None or att_df.empty:
        return (att_df if att_df is not None else pd.DataFrame()), 0
    raw_len = len(att_df)
    cols = [str(c) for c in att_df.columns]
    slot_col = _find_col(cols, ("时段",))
    sched_col = _find_col(cols, ("是否排班",))
    ach_col = _find_col(cols, ("是否达成",))
    if not (slot_col and sched_col and ach_col):
        return att_df, raw_len
    mask = (
        att_df[slot_col].apply(_clean_text).eq("全天")
        & att_df[sched_col].apply(_clean_text).eq("排班")
        & att_df[ach_col].apply(_clean_text).eq("达成")
    )
    filtered = att_df.loc[mask].reset_index(drop=True)
    return filtered, raw_len


def _coerce_source_dataframe_types(role: str, df: pd.DataFrame) -> pd.DataFrame:
    """Coerce IDs, decimal-hour durations, dates, and numeric/money strings for accurate Excel formula evaluation."""
    if df is None or df.empty:
        return df if df is not None else pd.DataFrame()
    out = df.copy()
    duration_cols = {"有效在线时长", "午高峰有效在线时长", "晚高峰有效在线时长"}
    for col in list(out.columns):
        col_str = str(col).strip()
        norm_c = _norm_header(col_str)
        if norm_c in _INT_ID_HEADERS:
            out[col] = out[col].apply(lambda v: int(_norm_rider_id(v)) if _norm_rider_id(v).isdigit() and len(_norm_rider_id(v)) <= 14 else (_clean_text(v) or None))
        elif norm_c in _KEEP_TEXT_HEADERS:
            out[col] = out[col].apply(_clean_order_no)
        elif role in ("rider_detail_curr", "rider_detail_next") and norm_c in duration_cols:
            out[col] = out[col].apply(_parse_duration_to_hours)
        elif norm_c in _DATE_HEADERS:
            out[col] = out[col].apply(lambda v: _parse_excel_date(v, keep_time=False))
        elif norm_c == "业务交易时间":
            out[col] = out[col].apply(lambda v: _parse_excel_date(v, keep_time=True))
        elif norm_c in _NUMERIC_HEADERS:
            out[col] = out[col].apply(_parse_number_or_keep)
        elif role == "rider_monthly" and norm_c not in {"账单周期", "在职时间", "账单状态", "骑手姓名", "骑手所属站点名称", "基础薪资方案名称id", "扣款方案名称id"}:
            # 仅对全列可数值化的非文本字段进行数值化转换
            sample = [v for v in out[col].dropna().tolist()[:20] if _clean_text(v)]
            if sample and all(isinstance(_parse_number_or_keep(v), (int, float)) for v in sample):
                out[col] = out[col].apply(_parse_number_or_keep)
    return out


def _load_source_frames(source_files: dict[str, list[Path]]) -> dict[str, pd.DataFrame]:
    from concurrent.futures import ThreadPoolExecutor

    def _load_one(item: tuple[str, list[Path]]) -> tuple[str, pd.DataFrame]:
        key, paths = item
        valid_paths = [p for p in paths if p.is_file()]
        if key == "problem" and len(valid_paths) > 1:
            non_summary = [p for p in valid_paths if "汇总" not in p.name]
            csv_detail = [p for p in non_summary if p.suffix.lower() == ".csv"]
            xlsx_detail = [p for p in non_summary if p.suffix.lower() == ".xlsx"]
            # 优先使用 8 列标准 CSV（0.1s 加载），无 CSV 时再回退多 Sheet XLSX（fastexcel 1.5s）
            valid_paths = csv_detail[:1] or xlsx_detail[:1] or non_summary[:1] or valid_paths[:1]
        parts = []
        for p in valid_paths:
            df = _read_problem_workbook(p) if (key == "problem" and p.suffix.lower() in (".xlsx", ".xls")) else _read_tabular_file(p)
            if not df.empty:
                parts.append(df)
        return key, (pd.concat(parts, ignore_index=True) if parts else pd.DataFrame())

    items = list(source_files.items())
    if len(items) <= 1:
        return dict(_load_one(it) for it in items)

    # Polars CSV 读取与 fastexcel XLSX 读取均在 Rust 层释放 GIL，4 并发显著缩短大城市加载耗时
    workers = min(4, len(items))
    frames: dict[str, pd.DataFrame] = {}
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ft-load") as pool:
        for key, df in pool.map(_load_one, items):
            frames[key] = df
    return frames


def _compute_fengshen_bill_orders(bill_df: pd.DataFrame) -> tuple[dict[str, float], dict[tuple[str, str], float]]:
    """Compute total orders per rider_id and per (team, rider_id) from Fengshen monthly UB bill."""
    if bill_df is None or bill_df.empty:
        return {}, {}
    cols = [str(c) for c in bill_df.columns]
    rid_col = _find_col(cols, ("骑手ID", "骑手id"), ("骑手id",))
    if not rid_col:
        return {}, {}
    team_col = _find_col(cols, ("骑手所属站点名称", "团队名称", "所属站点"), ("站点", "团队"))

    total_col = _find_col(cols, ("总单量", "账单总单量", "合计单量"), ("总单量",))
    in_sched_col = _find_col(cols, ("排班内单量", "排班内完单量", "排班内完成单量"), ("排班内单量",))
    out_sched_col = _find_col(cols, ("排班外单量", "排班外单单量", "排班外完单量"), ("排班外单量", "排班外单"))
    per_order_col = _find_col(cols, ("逐单单量",), ("逐单单量",))
    done_col = _find_col(cols, ("完成单量", "有效完成单"), ("完成单",))

    totals: dict[str, float] = {}
    team_totals: dict[tuple[str, str], float] = {}
    for _, row in bill_df.iterrows():
        rid = _norm_rider_id(row.get(rid_col))
        if not rid:
            continue
        team = _clean_text(row.get(team_col)) if team_col else ""
        if total_col:
            val = _to_float(row.get(total_col))
        elif in_sched_col or out_sched_col or per_order_col:
            val = (
                (_to_float(row.get(in_sched_col)) if in_sched_col else 0.0)
                + (_to_float(row.get(out_sched_col)) if out_sched_col else 0.0)
                + (_to_float(row.get(per_order_col)) if per_order_col else 0.0)
            )
        elif done_col:
            val = _to_float(row.get(done_col))
        else:
            val = 1.0
        totals[rid] = totals.get(rid, 0.0) + val
        if team:
            tk = (team, rid)
            team_totals[tk] = team_totals.get(tk, 0.0) + val
    return totals, team_totals


def _build_lanorange_status_map(
    frames: dict[str, pd.DataFrame],
    *,
    month: str = "",
) -> dict[str, dict[str, str]]:
    """Build rider_id -> {employment_type, work_status, leave_info, change_info} from Lanorange data.
    When `month` (YYYY-MM) is provided, `lcmdr_type_change` (兼全职变更) is strictly filtered to changes
    occurring within that settlement month.
    """
    status_map: dict[str, dict[str, str]] = {}

    def _entry(rid: str) -> dict[str, str]:
        return status_map.setdefault(rid, {
            "employment_type": "",
            "work_status": "",
            "recruit_source": "",
            "vacation_worker": "",
            "leave_info": "",
            "change_info": "",
            "change_date": "",
        })

    # 1. 蓝橙骑手档案（新键 lcmdr_archive，兼容旧键 lcmdr_rider_archive）
    arc = frames.get("lcmdr_archive")
    if arc is None or arc.empty:
        arc = frames.get("lcmdr_rider_archive")
    if arc is not None and not arc.empty:
        cols = [str(c) for c in arc.columns]
        rid_col = _find_col(cols, ("骑手ID", "骑手id", "人员ID", "配送员ID"), ("骑手id",))
        type_col = _find_col(cols, ("骑手类型", "用工类型", "工作性质", "兼全职"), ("骑手类型", "用工", "性质", "兼全职"))
        stat_col = _find_col(cols, ("在职状态", "人员状态", "状态"), ("在职", "状态"))
        recruit_col = _find_col(cols, ("招聘来源",), ("招聘来源", "来源"))
        vac_col = _find_col(cols, ("是否寒暑假工", "寒暑假工"), ("寒暑假",))
        if rid_col:
            for _, row in arc.iterrows():
                rid = _norm_rider_id(row.get(rid_col))
                if not rid:
                    continue
                item = _entry(rid)
                if type_col and _clean_text(row.get(type_col)):
                    item["employment_type"] = _clean_text(row.get(type_col))
                if stat_col and _clean_text(row.get(stat_col)):
                    item["work_status"] = _clean_text(row.get(stat_col))
                if recruit_col and _clean_text(row.get(recruit_col)):
                    item["recruit_source"] = _clean_text(row.get(recruit_col))
                if vac_col and _clean_text(row.get(vac_col)):
                    item["vacation_worker"] = _clean_text(row.get(vac_col))

    # 2. 蓝橙骑手离职 / 骑手请假（新键 lcmdr_exit + lcmdr_leave，兼容旧键 lcmdr_resign_leave）
    for rl_key, default_tag in (("lcmdr_exit", "离职"), ("lcmdr_leave", "请假"), ("lcmdr_resign_leave", "离职/请假")):
        rl = frames.get(rl_key)
        if rl is not None and not rl.empty:
            cols = [str(c) for c in rl.columns]
            rid_col = _find_col(cols, ("骑手ID", "骑手id", "人员ID", "配送员ID"), ("骑手id",))
            kind_col = _find_col(cols, ("类型", "申请类型", "异动类型", "请假类型", "离职类型"), ("类型", "原因"))
            if rid_col:
                for _, row in rl.iterrows():
                    rid = _norm_rider_id(row.get(rid_col))
                    if not rid:
                        continue
                    item = _entry(rid)
                    kind = _clean_text(row.get(kind_col)) if kind_col else default_tag
                    kind = kind or default_tag
                    if kind and kind not in item["leave_info"].split("/"):
                        item["leave_info"] = kind if not item["leave_info"] else f"{item['leave_info']}/{kind}"

    # 3. 蓝橙兼全职变更（新键 lcmdr_type_change，兼容旧键 lcmdr_employment_change；按结算当月判定）
    ec = frames.get("lcmdr_type_change")
    if ec is None or ec.empty:
        ec = frames.get("lcmdr_employment_change")
    if ec is not None and not ec.empty:
        cols = [str(c) for c in ec.columns]
        rid_col = _find_col(cols, ("骑手ID", "骑手id", "人员ID"), ("骑手id",))
        chg_col = _find_col(cols, ("变更类型", "变更后类型", "变更说明", "调整类型"), ("变更", "兼全职"))
        date_col = _find_col(
            cols,
            ("生效日期", "变更日期", "变更时间", "调整日期", "申请日期", "审批时间", "创建时间", "日期"),
            ("生效", "变更日期", "变更时间", "日期", "时间"),
        )
        target_ym = str(month or "").strip()[:7]
        if rid_col:
            for _, row in ec.iterrows():
                rid = _norm_rider_id(row.get(rid_col))
                if not rid:
                    continue
                raw_dt = row.get(date_col) if date_col else None
                parsed_d = _parse_excel_date(raw_dt, keep_time=False) if raw_dt is not None else None
                if target_ym and date_col:
                    if isinstance(parsed_d, dt.date):
                        row_ym = parsed_d.strftime("%Y-%m")
                    else:
                        txt_d = _clean_text(raw_dt).replace("/", "-")
                        m_ym = re.search(r"(\d{4}-\d{2})", txt_d)
                        row_ym = m_ym.group(1) if m_ym else ""
                    if row_ym and row_ym != target_ym:
                        continue
                item = _entry(rid)
                chg = _clean_text(row.get(chg_col)) if chg_col else "兼全职变更"
                if chg:
                    item["change_info"] = chg
                if date_col and raw_dt is not None:
                    d_str = parsed_d.isoformat() if isinstance(parsed_d, dt.date) else _clean_text(raw_dt)
                    if d_str and (not item["change_date"] or "全职" in chg or "兼转全" in chg):
                        item["change_date"] = d_str
    return status_map


def build_full_staff_roster(
    bill_df: pd.DataFrame,
    delivery_df: pd.DataFrame,
    lanorange_status: dict[str, dict[str, str]],
    exclude_separation: bool = True,
) -> tuple[list[dict[str, str]], dict[str, int]]:
    """Build full-staff roster: union of (team_name, rider_id) from Fengshen bill + delivery,
    excluding riders whose Fengshen bill total orders == 0.
    """
    bill_orders, team_bill_orders = _compute_fengshen_bill_orders(bill_df)
    excluded_zero_riders = {rid for rid, total in bill_orders.items() if total <= 0}
    excluded_zero_station_rows = 0

    roster_map: dict[tuple[str, str], dict[str, str]] = {}

    def _ingest(
        df: pd.DataFrame,
        team_cands: tuple[str, ...],
        name_cands: tuple[str, ...],
        *,
        from_delivery: bool = False,
    ):
        nonlocal excluded_zero_station_rows
        if df is None or df.empty:
            return
        cols = [str(c) for c in df.columns]
        rid_col = _find_col(cols, ("骑手ID", "骑手id"), ("骑手id",))
        team_col = _find_col(cols, team_cands, ("站点", "团队"))
        name_col = _find_col(cols, name_cands, ("骑手姓名", "骑手名称", "姓名"))
        if not rid_col:
            return
        detail_col = _find_col(cols, ("详情", "订单详情"), ("详情",)) if from_delivery else None
        if from_delivery and detail_col:
            df = df.loc[df[detail_col].astype(str).str.contains("完成单", na=False)]
            if df.empty:
                return
        # 按 (站点, 骑手ID) 预去重，53万行配送费瞬间降至 <1000 行，避免逐行 iterrows 耗时 80s
        keep_cols = [c for c in (team_col, rid_col, name_col) if c]
        dedup_subset = [c for c in (team_col, rid_col) if c]
        sub = df[keep_cols].drop_duplicates(subset=dedup_subset) if dedup_subset else df[keep_cols]
        rids = sub[rid_col].tolist()
        teams = sub[team_col].tolist() if team_col else [""] * len(sub)
        names = sub[name_col].tolist() if name_col else [""] * len(sub)
        for raw_rid, raw_team, raw_name in zip(rids, teams, names):
            rid = _norm_rider_id(raw_rid)
            if not rid:
                continue
            # 风神账单侧排除总单量为 0 的骑手；配送单侧有完成单时必须保留工资条（不受风神账单 0 单限制）
            if not from_delivery and rid in excluded_zero_riders:
                continue
            if not from_delivery and bill_orders and rid not in bill_orders:
                continue
            team = _clean_text(raw_team) if team_col else ""
            if exclude_separation and "取分离" in team:
                continue
            # 排除风神账单中某骑手在特定站点总单量为 0 的空记录（如跨站挂名但该站 0 单）
            if not from_delivery and team and (team, rid) in team_bill_orders and team_bill_orders[(team, rid)] <= 0:
                excluded_zero_station_rows += 1
                continue
            name = _clean_text(raw_name) if name_col else ""
            key = (team, rid)
            if key not in roster_map:
                lo = lanorange_status.get(rid, {})
                roster_map[key] = {
                    "team": team,
                    "rider_id": rid,
                    "rider_name": name,
                    "employment_type": lo.get("employment_type", ""),
                    "work_status": lo.get("work_status", ""),
                    "recruit_source": lo.get("recruit_source", ""),
                    "vacation_worker": lo.get("vacation_worker", ""),
                    "leave_info": lo.get("leave_info", ""),
                    "change_info": lo.get("change_info", ""),
                    "change_date": lo.get("change_date", ""),
                }
            elif name and not roster_map[key]["rider_name"]:
                roster_map[key]["rider_name"] = name

    _ingest(bill_df, ("骑手所属站点名称", "团队名称", "所属站点"), ("骑手姓名", "骑手名称"), from_delivery=False)
    _ingest(delivery_df, ("团队名称", "所属站点", "骑手所属站点名称"), ("骑手名称", "骑手姓名"), from_delivery=True)

    roster = sorted(roster_map.values(), key=lambda r: (r["team"], r["rider_id"]))
    kept_rids = {r["rider_id"] for r in roster}
    truly_excluded_zero = len(excluded_zero_riders - kept_rids)
    stats = {
        "roster_rows": len(roster),
        "unique_riders": len(kept_rids),
        "excluded_zero_bill_riders": truly_excluded_zero,
        "excluded_zero_station_rows": excluded_zero_station_rows,
    }
    return roster, stats


def merge_cross_station_attendance(
    detail_df: pd.DataFrame,
    bill_df: pd.DataFrame | None = None,
    delivery_df: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """For cross-station riders, merge daily `有效在线时长` and `有效完成单` into the rider's
    main station (the station with the highest total orders in the month).
    """
    if detail_df is None or detail_df.empty:
        return (detail_df if detail_df is not None else pd.DataFrame()), {"merged_cross_days": 0, "cross_riders": 0}

    df = detail_df.copy()
    cols = [str(c) for c in df.columns]
    date_col = _find_col(cols, ("日期", "账单日期", "数据日期"), ("日期",))
    rid_col = _find_col(cols, ("骑手ID", "骑手id"), ("骑手id",))
    team_col = _find_col(cols, ("团队名称", "所属站点", "站点名称"), ("团队名称", "站点"))
    online_col = _find_col(cols, ("有效在线时长",), ("有效在线时长",))
    orders_col = _find_col(cols, ("有效完成单", "完成单量", "配送完成单量", "有效完成单量"), ("有效完成单", "完成单"))
    lunch_col = _find_col(cols, ("午高峰有效在线时长",), ("午高峰",))
    dinner_col = _find_col(cols, ("晚高峰有效在线时长",), ("晚高峰",))

    if not (date_col and rid_col and team_col):
        return df, {"merged_cross_days": 0, "cross_riders": 0}

    # 1. 统计每位骑手在各站点的当月总单量，确定主站点
    station_orders: dict[str, dict[str, float]] = {}
    rid_vals = df[rid_col].tolist()
    team_vals = df[team_col].tolist()
    ord_vals = df[orders_col].tolist() if orders_col else [1.0] * len(df)
    for raw_rid, raw_team, raw_ord in zip(rid_vals, team_vals, ord_vals):
        rid = _norm_rider_id(raw_rid)
        team = _clean_text(raw_team)
        if not rid or not team:
            continue
        cnt = _to_float(raw_ord) if orders_col else 1.0
        st_map = station_orders.get(rid)
        if st_map is None:
            station_orders[rid] = {team: cnt}
        else:
            st_map[team] = st_map.get(team, 0.0) + cnt

    # 若详情无单量列则回退风神账单/配送单统计主站点
    if not orders_col and bill_df is not None and not bill_df.empty:
        b_cols = [str(c) for c in bill_df.columns]
        b_rid = _find_col(b_cols, ("骑手ID", "骑手id"), ("骑手id",))
        b_team = _find_col(b_cols, ("骑手所属站点名称", "团队名称"), ("站点", "团队"))
        b_tot = _find_col(b_cols, ("总单量", "账单总单量"), ("总单量",))
        if b_rid and b_team:
            b_tots = bill_df[b_tot].tolist() if b_tot else [1.0] * len(bill_df)
            for raw_rid, raw_team, raw_tot in zip(bill_df[b_rid].tolist(), bill_df[b_team].tolist(), b_tots):
                rid = _norm_rider_id(raw_rid)
                team = _clean_text(raw_team)
                if rid and team:
                    st_map = station_orders.setdefault(rid, {})
                    st_map[team] = st_map.get(team, 0.0) + (_to_float(raw_tot) if b_tot else 1.0)

    main_station: dict[str, str] = {}
    cross_riders = 0
    for rid, counts in station_orders.items():
        if len(counts) > 1:
            cross_riders += 1
        main_station[rid] = max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]

    # 2. 按 (骑手ID, 日期) 合并跨站记录到主站点
    sum_cols = [c for c in (online_col, orders_col, lunch_col, dinner_col) if c]
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    order_keys: list[tuple[str, str]] = []
    date_vals = df[date_col].tolist()
    records = df.to_dict("records")
    for raw_rid, raw_date, rec in zip(rid_vals, date_vals, records):
        rid = _norm_rider_id(raw_rid)
        d_val = _clean_text(raw_date)
        k = (rid, d_val)
        bucket = grouped.get(k)
        if bucket is None:
            grouped[k] = [rec]
            order_keys.append(k)
        else:
            bucket.append(rec)

    merged_rows: list[dict[str, Any]] = []
    merged_cross_days = 0
    for k in order_keys:
        rid, _ = k
        rows = grouped[k]
        if len(rows) == 1:
            # 单日单条记录：若骑手属于跨站骑手且该行不是主站，归并到主站
            row = dict(rows[0])
            target_team = main_station.get(rid)
            if target_team and _clean_text(row.get(team_col)) != target_team and len(station_orders.get(rid, {})) > 1:
                row[team_col] = target_team
                merged_cross_days += 1
            merged_rows.append(row)
            continue

        # 同一骑手同日跨多站：合并累加有效在线时长、有效完成单至主站点
        target_team = main_station.get(rid) or _clean_text(rows[0].get(team_col))
        base = next((dict(r) for r in rows if _clean_text(r.get(team_col)) == target_team), dict(rows[0]))
        base[team_col] = target_team
        for sc in sum_cols:
            if sc in (online_col, lunch_col, dinner_col):
                total_val = sum(float(_parse_duration_to_hours(r.get(sc)) or 0.0) for r in rows)
                base[sc] = round(total_val, 3)
            else:
                total_val = sum(_to_float(r.get(sc)) for r in rows)
                base[sc] = int(total_val) if float(total_val).is_integer() else round(total_val, 2)
        merged_cross_days += 1
        merged_rows.append(base)

    result_df = pd.DataFrame(merged_rows, columns=df.columns)
    return result_df, {"merged_cross_days": merged_cross_days, "cross_riders": cross_riders}


def filter_all_city_send_with_distance(
    delivery_df: pd.DataFrame,
    waybill_df: pd.DataFrame | None = None,
    problem_df: pd.DataFrame | None = None,
    fraud_df: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """Sanya rule: keep only rows where 标品 == '全城送', and backfill:
    - `全城送距离(km)` from Fengshen `delivery_waybill` by 运单号 / 运单id
    - `运单状态` ('完成单-不准时' if matched in problem_df 不准时 else 详情)
    - `是否欺诈单` ('是' if matched in fraud_df or waybill_df 欺诈是否成立=='是' else '否')
    """
    if delivery_df is None or delivery_df.empty:
        return pd.DataFrame(columns=["运单状态", "是否欺诈单", "全城送距离(km)"]), {
            "total_delivery": 0,
            "all_city_send_rows": 0,
            "distance_matched": 0,
        }

    cols = [str(c) for c in delivery_df.columns]
    prod_col = _find_col(cols, ("标品", "配送标品", "产品类型", "业务标品"), ("标品",))
    wb_col = _find_col(cols, ("运单号", "配送单号"), ("运单号",))
    detail_col = _find_col(cols, ("详情", "订单详情"), ("详情",))

    if prod_col:
        mask = delivery_df[prod_col].apply(lambda v: "全城送" in _clean_text(v))
        filtered = delivery_df.loc[mask].copy()
    else:
        filtered = delivery_df.copy()

    # 1. 构建运单号 -> 距离(km) 与 欺诈标记 映射（兼容 运单号 / 运单id，自动剥离前导单引号）
    dist_map: dict[str, float] = {}
    wb_fraud_set: set[str] = set()
    if waybill_df is not None and not waybill_df.empty:
        w_cols = [str(c) for c in waybill_df.columns]
        w_wb = _find_col(w_cols, ("运单号", "运单id", "运单ID", "配送单号"), ("运单号", "运单id"))
        w_dist = _find_col(
            w_cols,
            ("全城送距离(km)", "订单距离(km)", "配送距离(km)", "配送距离", "骑手配送距离", "骑手送单距离", "订单距离", "距离(km)", "距离"),
            ("距离",),
        )
        w_fraud = _find_col(w_cols, ("欺诈是否成立", "是否欺诈单", "是否欺诈"), ("欺诈",))
        if w_wb and w_dist:
            is_meter = ("米" in w_dist or "(m)" in w_dist.lower() or "（m）" in w_dist.lower()) and "km" not in w_dist.lower() and "公里" not in w_dist
            for raw_wb, raw_d in zip(waybill_df[w_wb].tolist(), waybill_df[w_dist].tolist()):
                wb_no = _clean_order_no(raw_wb)
                if not wb_no:
                    continue
                val = _to_float(raw_d)
                if val > 0:
                    dist_map[str(wb_no)] = round(val / 1000.0, 3) if is_meter else round(val, 3)
        if w_wb and w_fraud:
            for raw_wb, raw_f in zip(waybill_df[w_wb].tolist(), waybill_df[w_fraud].tolist()):
                if _clean_text(raw_f) in ("是", "1", "true", "True", "成立"):
                    wb_no = _clean_order_no(raw_wb)
                    if wb_no:
                        wb_fraud_set.add(str(wb_no))

    # 2. 合并外部欺诈单集合 & 不准时单集合
    if fraud_df is not None and not fraud_df.empty:
        f_cols = [str(c) for c in fraud_df.columns]
        f_wb = _find_col(f_cols, ("运单号", "运单id", "运单ID", "订单号"), ("运单号", "运单id"))
        if f_wb:
            for raw_wb in fraud_df[f_wb].tolist():
                wb_no = _clean_order_no(raw_wb)
                if wb_no:
                    wb_fraud_set.add(str(wb_no))

    late_set: set[str] = set()
    if problem_df is not None and not problem_df.empty:
        p_cols = [str(c) for c in problem_df.columns]
        p_type = _find_col(p_cols, ("类型", "问题类型"), ("类型",))
        p_wb = _find_col(p_cols, ("运单号", "运单id", "订单号"), ("运单号", "运单id"))
        if p_type and p_wb:
            for t_val, w_val in zip(problem_df[p_type].tolist(), problem_df[p_wb].tolist()):
                if "不准时" in _clean_text(t_val):
                    wb_no = _clean_order_no(w_val)
                    if wb_no:
                        late_set.add(str(wb_no))

    dist_col_name = _find_col(list(filtered.columns), ("全城送距离(km)", "配送距离(km)", "订单距离(km)", "距离(km)")) or "全城送距离(km)"
    matched = 0
    distances: list[Any] = []
    fraud_flags: list[str] = []
    waybill_statuses: list[str] = []

    raw_wbs = filtered[wb_col].tolist() if wb_col else [None] * len(filtered)
    raw_details = filtered[detail_col].tolist() if detail_col else [""] * len(filtered)

    for raw_wb, raw_det in zip(raw_wbs, raw_details):
        wb_no = _clean_order_no(raw_wb) if raw_wb is not None else None
        wb_str = str(wb_no) if wb_no else ""
        d_val = dist_map.get(wb_str) if wb_str else None
        if d_val is not None:
            matched += 1
            distances.append(d_val)
        else:
            distances.append("")
        fraud_flags.append("是" if (wb_str and wb_str in wb_fraud_set) else "否")
        det_txt = _clean_text(raw_det)
        if det_txt and "完成单" in det_txt and wb_str and wb_str in late_set:
            waybill_statuses.append("完成单-不准时")
        else:
            waybill_statuses.append(det_txt or "完成单")

    filtered[dist_col_name] = distances
    filtered["是否欺诈单"] = fraud_flags
    filtered["运单状态"] = waybill_statuses

    return filtered.reset_index(drop=True), {
        "total_delivery": len(delivery_df),
        "all_city_send_rows": len(filtered),
        "distance_matched": matched,
    }


def filter_walmart_subsidy_orders(
    delivery_df: pd.DataFrame,
    fraud_df: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """Filter completed, non-fraud, deduplicated Walmart store orders from delivery_fee.

    Matches `门店名称` starting with `沃尔玛` (e.g. `沃尔玛(宝安沙井店)`), excluding
    nearby non-Walmart merchants whose names merely reference a Walmart mall.
    Retains all completed orders (`详情` containing `完成单`, i.e. both `完成单` and `完成单-超时`).
    """
    stats = {
        "total_delivery": len(delivery_df) if delivery_df is not None else 0,
        "walmart_rows": 0,
        "fraud_excluded": 0,
        "walmart_stores": 0,
        "walmart_riders": 0,
    }
    if delivery_df is None or delivery_df.empty:
        return pd.DataFrame(), stats

    cols = [str(c) for c in delivery_df.columns]
    detail_col = _find_col(cols, ("详情", "订单详情"), ("详情",))
    wb_col = _find_col(cols, ("运单号", "运单id", "配送单号"), ("运单号", "运单id"))
    store_col = _find_col(cols, ("门店名称",), ("门店名称", "门店"))
    if not store_col:
        return pd.DataFrame(), stats

    df = delivery_df
    if detail_col:
        df = df.loc[df[detail_col].astype(str).str.contains("完成单", na=False)]
    if df.empty:
        return pd.DataFrame(), stats

    # Filter to stores starting with 沃尔玛 before dedup/fraud check for speed
    store_mask = df[store_col].fillna("").astype(str).str.strip().str.startswith("沃尔玛")
    df = df.loc[store_mask].copy()
    if df.empty:
        return pd.DataFrame(), stats

    def _norm_wb(val: Any) -> str:
        clean_w = _clean_order_no(val)
        if not clean_w:
            return ""
        return re.sub(r"\.0+$", "", str(clean_w))

    fraud_wbs: set[str] = set()
    if fraud_df is not None and not fraud_df.empty:
        f_cols = [str(c) for c in fraud_df.columns]
        f_wb = _find_col(f_cols, ("运单id", "运单ID", "运单号", "配送单号"), ("运单id", "运单号"))
        if f_wb:
            for v in fraud_df[f_wb].dropna().tolist():
                k = _norm_wb(v)
                if k:
                    fraud_wbs.add(k)

    if wb_col:
        wb_norm = df[wb_col].map(_norm_wb)
        if fraud_wbs:
            is_fraud = wb_norm.isin(fraud_wbs)
            stats["fraud_excluded"] = int(is_fraud.sum())
            if stats["fraud_excluded"] > 0:
                df = df.loc[~is_fraud].copy()
                wb_norm = wb_norm.loc[~is_fraud]
        # Deduplicate by normalized waybill id (keep first)
        non_empty_wb = wb_norm.ne("")
        dup_mask = non_empty_wb & wb_norm.duplicated(keep="first")
        if dup_mask.any():
            df = df.loc[~dup_mask].copy()

    stats["walmart_rows"] = len(df)
    stats["walmart_stores"] = int(df[store_col].fillna("").astype(str).str.strip().nunique()) if not df.empty else 0
    rid_col = _find_col(cols, ("骑手ID", "骑手id"), ("骑手id",))
    if rid_col and not df.empty:
        stats["walmart_riders"] = int(df[rid_col].map(_norm_rider_id).loc[lambda s: s != ""].nunique())
    return df, stats


def filter_rtmart_attendance_rows(raw_detail_df: pd.DataFrame) -> pd.DataFrame:
    """Filter current-month rider_detail rows for 天津「大润发有效出勤」.

    Preserves the raw duration string in `有效在线时长` so the template's
    Col Q `=ROUND(IFERROR(SUBSTITUTE(...)*24,0),3)` formula evaluates cleanly in Excel.
    """
    if raw_detail_df is None or raw_detail_df.empty:
        return pd.DataFrame()
    cols = [str(c) for c in raw_detail_df.columns]
    team_col = _find_col(cols, ("团队名称", "站点名称", "所属站点"), ("团队名称", "站点"))
    if not team_col:
        return pd.DataFrame()
    mask = raw_detail_df[team_col].fillna("").astype(str).str.contains("大润发", na=False)
    return raw_detail_df.loc[mask].copy()


def build_separation_price_diff_table(delivery_df: pd.DataFrame) -> pd.DataFrame:
    """Build `(团队名称, 订单标签, 基础配送费)` reference table for 上海/广州「取送分离差价」.

    Aggregates completed orders in `delivery_fee` by `(团队名称, 订单标签)` and selects the
    modal (most frequent) positive `基础配送费` per pair so XLOOKUP formulas in `基本提成`
    compute exact 取分离差价 and 送分离差价.
    """
    out_cols = ["团队名称", "订单标签", "基础配送费"]
    if delivery_df is None or delivery_df.empty:
        return pd.DataFrame(columns=out_cols)
    cols = [str(c) for c in delivery_df.columns]
    team_col = _find_col(cols, ("团队名称", "所属站点", "站点名称"), ("团队名称", "站点"))
    tag_col = _find_col(cols, ("订单标签",), ("订单标签",))
    fee_col = _find_col(cols, ("基础配送费",), ("基础配送费",))
    detail_col = _find_col(cols, ("详情", "订单详情"), ("详情",))
    if not (team_col and tag_col and fee_col):
        return pd.DataFrame(columns=out_cols)

    df = delivery_df
    if detail_col:
        df = df.loc[df[detail_col].astype(str).str.contains("完成单", na=False)]
    if df.empty:
        return pd.DataFrame(columns=out_cols)

    work = pd.DataFrame({
        "团队名称": df[team_col].fillna("").astype(str).str.strip(),
        "订单标签": df[tag_col].fillna("").astype(str).str.strip(),
        "基础配送费": pd.to_numeric(df[fee_col], errors="coerce"),
    })
    work = work.loc[
        work["团队名称"].ne("")
        & work["订单标签"].ne("")
        & work["基础配送费"].notna()
    ]
    if work.empty:
        return pd.DataFrame(columns=out_cols)

    work["基础配送费"] = work["基础配送费"].round(4)
    # Count frequency of each (团队名称, 订单标签, 基础配送费) and pick the most frequent fee
    counts = (
        work.groupby(["团队名称", "订单标签", "基础配送费"], as_index=False)
        .size()
        .sort_values(["团队名称", "订单标签", "size", "基础配送费"], ascending=[True, True, False, True])
        .drop_duplicates(subset=["团队名称", "订单标签"], keep="first")
    )
    return counts[out_cols].reset_index(drop=True)


def _prepare_cleaned_completed_delivery(
    delivery_df: pd.DataFrame,
    fraud_df: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, int]:
    """Filter delivery_df to completed, fraud-excluded, waybill-deduplicated rows."""
    if delivery_df is None or delivery_df.empty:
        return pd.DataFrame(), 0
    cols = [str(c) for c in delivery_df.columns]
    detail_col = _find_col(cols, ("详情", "订单详情"), ("详情",))
    wb_col = _find_col(cols, ("运单号", "运单id", "配送单号"), ("运单号", "运单id"))

    df = delivery_df
    if detail_col:
        df = df.loc[df[detail_col].astype(str).str.contains("完成单", na=False)]
    if df.empty:
        return pd.DataFrame(), 0

    def _norm_wb(val: Any) -> str:
        clean_w = _clean_order_no(val)
        if not clean_w:
            return ""
        return re.sub(r"\.0+$", "", str(clean_w))

    fraud_wbs: set[str] = set()
    if fraud_df is not None and not fraud_df.empty:
        f_cols = [str(c) for c in fraud_df.columns]
        f_wb = _find_col(f_cols, ("运单id", "运单ID", "运单号", "配送单号"), ("运单id", "运单号"))
        if f_wb:
            for v in fraud_df[f_wb].dropna().tolist():
                k = _norm_wb(v)
                if k:
                    fraud_wbs.add(k)

    fraud_excluded = 0
    if wb_col:
        wb_norm = df[wb_col].map(_norm_wb)
        if fraud_wbs:
            is_fraud = wb_norm.isin(fraud_wbs)
            fraud_excluded = int(is_fraud.sum())
            if fraud_excluded > 0:
                df = df.loc[~is_fraud]
                wb_norm = wb_norm.loc[~is_fraud]
        non_empty_wb = wb_norm.ne("")
        dup_mask = non_empty_wb & wb_norm.duplicated(keep="first")
        if dup_mask.any():
            df = df.loc[~dup_mask]

    return df.copy(), fraud_excluded


def filter_dapeng_merchant_subsidy_orders(
    delivery_df: pd.DataFrame,
    fraud_df: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """Filter all completed, non-fraud, deduplicated orders for 深圳大鹏站 (for manual screening)."""
    stats = {
        "total_delivery": len(delivery_df) if delivery_df is not None else 0,
        "dapeng_rows": 0,
        "fraud_excluded": 0,
        "dapeng_riders": 0,
    }
    if delivery_df is None or delivery_df.empty:
        return pd.DataFrame(), stats
    cols = [str(c) for c in delivery_df.columns]
    team_col = _find_col(cols, ("团队名称", "所属站点", "站点名称"), ("团队名称", "站点"))
    if not team_col:
        return pd.DataFrame(), stats

    pre = delivery_df.loc[delivery_df[team_col].fillna("").astype(str).str.contains("大鹏", na=False)]
    if pre.empty:
        return pd.DataFrame(), stats
    df, fraud_excluded = _prepare_cleaned_completed_delivery(pre, fraud_df=fraud_df)
    stats["fraud_excluded"] = fraud_excluded
    stats["dapeng_rows"] = len(df)
    rid_col = _find_col(cols, ("骑手ID", "骑手id"), ("骑手id",))
    if rid_col and not df.empty:
        stats["dapeng_riders"] = int(df[rid_col].map(_norm_rider_id).loc[lambda s: s != ""].nunique())
    return df, stats


_NINGBO_OPEN_PLATFORM_BRANDS = frozenset({"星巴克", "麦当劳", "肯德基"})
_NINGBO_ALL_BRANDS = ("星巴克", "麦当劳", "肯德基", "沃尔玛", "喜茶", "必胜客", "炸鸡兄弟")


def compute_ningbo_brand_orders(
    delivery_df: pd.DataFrame,
    fraud_df: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Count Ningbo brand external orders per (team, rider_id) matching finance 26-11 rules:
    - 星巴克 / 麦当劳 / 肯德基: 门店名称 contains keyword AND 订单来源 == '开放平台'
    - 必胜客 / 沃尔玛 / 喜茶 / 炸鸡兄弟: 门店名称 contains keyword (any 订单来源)
    """
    empty: dict[str, Any] = {"by_team_rider": {}, "by_norm_team_rider": {}, "totals": {}}
    if delivery_df is None or delivery_df.empty:
        return empty
    cols = [str(c) for c in delivery_df.columns]
    team_col = _find_col(cols, ("团队名称", "所属站点", "站点名称"), ("团队名称", "站点"))
    rid_col = _find_col(cols, ("骑手ID", "骑手id"), ("骑手id",))
    store_col = _find_col(cols, ("门店名称",), ("门店名称", "门店"))
    src_col = _find_col(cols, ("订单来源",), ("订单来源",))
    if not (team_col and rid_col and store_col):
        return empty

    df, _ = _prepare_cleaned_completed_delivery(delivery_df, fraud_df=fraud_df)
    if df.empty:
        return empty

    stores = df[store_col].fillna("").astype(str)
    sources = df[src_col].fillna("").astype(str).str.strip() if src_col else pd.Series("", index=df.index)
    teams = df[team_col].fillna("").astype(str).str.strip()
    rids = df[rid_col].map(_norm_rider_id)

    by_tr: dict[str, dict[tuple[str, str], int]] = {}
    by_norm: dict[str, dict[tuple[str, str], int]] = {}
    totals: dict[str, int] = {}

    is_open = sources.eq("开放平台")
    for brand in _NINGBO_ALL_BRANDS:
        mask = stores.str.contains(brand, regex=False, na=False)
        if brand in _NINGBO_OPEN_PLATFORM_BRANDS and src_col:
            mask = mask & is_open
        cnt = int(mask.sum())
        totals[brand] = cnt
        if cnt == 0:
            by_tr[brand] = {}
            by_norm[brand] = {}
            continue
        b_tr: dict[tuple[str, str], int] = {}
        b_norm: dict[tuple[str, str], int] = {}
        norm_cache: dict[str, str] = {}
        for t_val, r_val in zip(teams.loc[mask].tolist(), rids.loc[mask].tolist()):
            if not t_val or not r_val:
                continue
            k = (t_val, r_val)
            b_tr[k] = b_tr.get(k, 0) + 1
            nt = norm_cache.get(t_val)
            if nt is None:
                nt = _norm_station_key(t_val)
                norm_cache[t_val] = nt
            nk = (nt, r_val)
            b_norm[nk] = b_norm.get(nk, 0) + 1
        by_tr[brand] = b_tr
        by_norm[brand] = b_norm

    return {"by_team_rider": by_tr, "by_norm_team_rider": by_norm, "totals": totals}


def filter_dongguan_rtmart_reward_orders(
    delivery_df: pd.DataFrame,
    fraud_df: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """Filter completed, non-fraud, deduplicated RT-Mart orders for 东莞「大润发奖励」."""
    stats = {
        "total_delivery": len(delivery_df) if delivery_df is not None else 0,
        "rtmart_rows": 0,
        "distance_ge4_rows": 0,
        "fraud_excluded": 0,
    }
    if delivery_df is None or delivery_df.empty:
        return pd.DataFrame(), stats
    cols = [str(c) for c in delivery_df.columns]
    team_col = _find_col(cols, ("团队名称", "所属站点", "站点名称"), ("团队名称", "站点"))
    if not team_col:
        return pd.DataFrame(), stats

    pre = delivery_df.loc[delivery_df[team_col].fillna("").astype(str).str.contains("大润发", na=False)]
    if pre.empty:
        return pd.DataFrame(), stats
    df, fraud_excluded = _prepare_cleaned_completed_delivery(pre, fraud_df=fraud_df)
    stats["fraud_excluded"] = fraud_excluded
    stats["rtmart_rows"] = len(df)
    dist_col = _find_col([str(c) for c in df.columns], ("订单距离(km)", "距离"), ("距离",))
    if dist_col and not df.empty:
        d_num = pd.to_numeric(df[dist_col], errors="coerce")
        stats["distance_ge4_rows"] = int((d_num >= 4.0).sum())
    return df, stats


def filter_tianjin_distance_subsidy_orders(
    delivery_df: pd.DataFrame,
    fraud_df: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Filter completed, non-fraud, deduplicated orders with 距离 >= 5km & non-大润发 for 天津「距离补贴（线下）」.

    Sets `距离补贴` = 2 (RMB/order) matching finance 26-11 exact rule.
    """
    stats: dict[str, Any] = {
        "total_delivery": len(delivery_df) if delivery_df is not None else 0,
        "subsidy_rows": 0,
        "fraud_excluded": 0,
        "subsidy_wb_set": set(),
    }
    if delivery_df is None or delivery_df.empty:
        return pd.DataFrame(), stats
    cols = [str(c) for c in delivery_df.columns]
    team_col = _find_col(cols, ("团队名称", "所属站点", "站点名称"), ("团队名称", "站点"))
    dist_col = _find_col(cols, ("距离", "订单距离(km)"), ("距离",))
    wb_col = _find_col(cols, ("运单号", "运单id", "配送单号"), ("运单号", "运单id"))
    if not (team_col and dist_col):
        return pd.DataFrame(), stats

    d_num = pd.to_numeric(delivery_df[dist_col], errors="coerce")
    pre_mask = (d_num >= 5.0) & (~delivery_df[team_col].fillna("").astype(str).str.contains("大润发", na=False))
    pre = delivery_df.loc[pre_mask]
    if pre.empty:
        return pd.DataFrame(), stats
    df, fraud_excluded = _prepare_cleaned_completed_delivery(pre, fraud_df=fraud_df)
    stats["fraud_excluded"] = fraud_excluded
    if df.empty:
        return pd.DataFrame(), stats

    df["距离补贴"] = 2
    stats["subsidy_rows"] = len(df)
    if wb_col:
        wb_set: set[str] = set()
        for v in df[wb_col].dropna().tolist():
            c_w = _clean_order_no(v)
            if c_w:
                wb_set.add(re.sub(r"\.0+$", "", str(c_w)))
        stats["subsidy_wb_set"] = wb_set
    return df, stats


def _format_cycle_period_label(start: str, end: str) -> str:
    """Format '2026-11-01', '2026-11-15' -> '11.1-11.15' matching finance 兼职已发 结算周期."""
    def _short_md(d: str) -> str:
        parts = str(d or "").strip().split("-")
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            return f"{int(parts[1])}.{int(parts[2])}"
        return str(d or "").strip()
    s_lbl, e_lbl = _short_md(start), _short_md(end)
    return f"{s_lbl}-{e_lbl}" if (s_lbl and e_lbl) else (s_lbl or e_lbl)


def _read_parttime_paid_workbook(
    xlsx_path: Path,
    *,
    city: str,
    period_label: str,
    cycle_type: str,
) -> list[dict[str, Any]]:
    """Extract paid part-time riders from a completed part-time payroll workbook's 配送所得表."""
    rows_out: list[dict[str, Any]] = []
    try:
        wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    except Exception:
        return rows_out
    try:
        target_sn = next((sn for sn in wb.sheetnames if "配送所得" in sn), None)
        if not target_sn:
            return rows_out
        ws = wb[target_sn]
        header_row_vals: list[str] | None = None
        col_idx_map: dict[str, int] = {}
        for row_vals in ws.iter_rows(values_only=True):
            if header_row_vals is None:
                norm_cells = [_norm_header(v) for v in row_vals]
                if any("骑手id" in c for c in norm_cells) and any(
                    ("团队名称" in c or "所属站点" in c or "站点" in c) for c in norm_cells
                ):
                    header_row_vals = [str(v or "").strip() for v in row_vals]
                    for idx, nh in enumerate(norm_cells):
                        if nh and nh not in col_idx_map:
                            col_idx_map[nh] = idx
                continue
            def _pick(*cands: str) -> Any:
                for cand in cands:
                    ci = col_idx_map.get(_norm_header(cand))
                    if ci is not None and ci < len(row_vals):
                        return row_vals[ci]
                return None

            rid = _norm_rider_id(_pick("骑手ID", "骑手id"))
            if not rid:
                continue
            team = _clean_text(_pick("团队名称", "所属站点", "站点名称", "站点"))
            if not team or "合计" in team or "总计" in team:
                continue
            name = _clean_text(_pick("骑手姓名", "骑手名称", "姓名"))
            total_orders = _to_float(_pick("总单量"))
            if total_orders <= 0:
                c_done = _to_float(_pick("完成单", "有效完成单"))
                c_late = _to_float(_pick("完成单-不准时", "不准时单"))
                total_orders = c_done + c_late
            if total_orders <= 0:
                continue
            plan_val = _clean_text(_pick("蓝橙单价", "薪资方案", "结算单价", "单价"))
            team_norm = team.replace("（", "(").replace("）", ")")
            rid_val: Any = int(rid) if rid.isdigit() and len(rid) <= 14 else rid
            ord_val: Any = int(round(total_orders)) if abs(total_orders - round(total_orders)) < 1e-6 else round(total_orders, 2)
            rows_out.append({
                "城市": city,
                "团队名称": team_norm,
                "所属站点": team_norm,
                "骑手ID": rid_val,
                "骑手姓名": name,
                "骑手名称": name,
                "总单量": ord_val,
                "薪资方案": plan_val,
                "结算单价": plan_val,
                "结算周期": period_label,
                "结算时间": period_label,
                "结算类型": cycle_type,
                "备注": "",
            })
    finally:
        wb.close()
    return rows_out


def load_parttime_paid_dataframe(
    root: Path,
    city: str,
    month: str,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """Auto-link completed part-time payroll batches for `(city, month)` into `兼职已发`."""
    stats = {"batches": 0, "rows": 0}
    db_path = Path(root) / "backend/.local_downloads/payroll_queue.sqlite3"
    if not db_path.is_file():
        return pd.DataFrame(), stats

    import json
    import sqlite3
    latest_by_scope: dict[tuple[str, str, str], dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(str(db_path), timeout=15)
        try:
            db_rows = conn.execute(
                "SELECT body FROM tasks WHERE status='completed' AND hidden=0 ORDER BY rowid ASC"
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return pd.DataFrame(), stats

    for (body_txt,) in db_rows:
        try:
            task = json.loads(body_txt)
        except Exception:
            continue
        plan = task.get("plan") or {}
        t_city = str(plan.get("city") or "").strip()
        if t_city != city:
            continue
        t_month = str(plan.get("month") or "").strip()
        t_start = str(plan.get("start") or "").strip()
        t_end = str(plan.get("end") or "").strip()
        if not (t_month == month or t_start.startswith(month) or t_end.startswith(month)):
            continue
        cycle = str(plan.get("cycle") or "兼职").strip()
        scope_key = (t_start, t_end, cycle)
        latest_by_scope[scope_key] = task

    if not latest_by_scope:
        return pd.DataFrame(), stats

    try:
        from delivery_store import project_store
        store = project_store()
    except Exception:
        store = None

    all_records: list[dict[str, Any]] = []
    matched_batches = 0
    for (t_start, t_end, cycle), task in sorted(latest_by_scope.items()):
        wid = str(task.get("wid") or "download_shared")
        batch_id = str(task.get("batch_id") or "")
        xlsx_cand: Path | None = None
        if store is not None and batch_id:
            try:
                loc = store.location(f"payroll:{wid}:{batch_id}", "result")
                if loc and Path(loc).is_file():
                    xlsx_cand = Path(loc)
            except Exception:
                pass
        if xlsx_cand is None and batch_id:
            for base_dir in (
                Path(root) / "outputs/payroll_batches" / wid / batch_id,
                Path(root) / "backend/.local_downloads/workspaces/payroll" / wid / batch_id,
            ):
                if base_dir.is_dir():
                    cands = sorted(
                        [p for p in base_dir.glob("*.xlsx") if not p.name.startswith(".") and "template" not in p.name.lower()],
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                    if cands:
                        xlsx_cand = cands[0]
                        break
        if xlsx_cand is None or not xlsx_cand.is_file():
            continue
        recs = _read_parttime_paid_workbook(
            xlsx_cand,
            city=city,
            period_label=_format_cycle_period_label(t_start, t_end),
            cycle_type=cycle,
        )
        if recs:
            matched_batches += 1
            all_records.extend(recs)

    stats["batches"] = matched_batches
    stats["rows"] = len(all_records)
    return (pd.DataFrame(all_records) if all_records else pd.DataFrame()), stats


def _format_duration_hms(total_hours: float) -> str:
    """Format decimal hours back to Fengshen summary style like `12:26'1''` or `15d0:0'55''`."""
    total_sec = int(round(max(0.0, total_hours) * 3600.0))
    days, rem = divmod(total_sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    if days > 0:
        return f"{days}d{hours}:{minutes}'{seconds}''"
    return f"{hours}:{minutes}'{seconds}''"


def build_dongguan_rider_stats_table(raw_detail_df: pd.DataFrame, month: str) -> pd.DataFrame:
    """Aggregate daily `rider_detail` into monthly summary matching 东莞「骑手详情统计」.

    Computes exact `好评数` (sum) and `好评率` = round(好评数 / 有效完成单, 4),
    matching finance 26-11 workbook to 4 decimal places.
    """
    out_cols = [
        "开始日期", "截止日期", "骑手ID", "骑手姓名", "骑手手机号",
        "团队ID", "团队名称", "所属管理分组", "骑手等级",
        "最新入职时间", "最新离职时间", "在职状态", "入职时长",
        "活跃天数", "有效在线时长", "午高峰有效在线时长", "晚高峰有效在线时长",
        "有效完成单", "好评数", "好评率",
    ]
    if raw_detail_df is None or raw_detail_df.empty:
        return pd.DataFrame(columns=out_cols)
    cols = [str(c) for c in raw_detail_df.columns]
    rid_col = _find_col(cols, ("骑手ID", "骑手id"), ("骑手id",))
    team_col = _find_col(cols, ("团队名称", "站点名称", "所属站点"), ("团队名称", "站点"))
    if not (rid_col and team_col):
        return pd.DataFrame(columns=out_cols)

    # Month start / end date
    m_parts = str(month or "").strip().split("-")
    if len(m_parts) == 2 and m_parts[0].isdigit() and m_parts[1].isdigit():
        import calendar as _cal
        y_i, m_i = int(m_parts[0]), int(m_parts[1])
        start_dt = dt.date(y_i, m_i, 1)
        end_dt = dt.date(y_i, m_i, _cal.monthrange(y_i, m_i)[1])
    else:
        start_dt, end_dt = "", ""

    date_col = _find_col(cols, ("日期", "统计日期"), ("日期",))
    name_col = _find_col(cols, ("骑手姓名", "姓名"), ("姓名",))
    phone_col = _find_col(cols, ("骑手手机号", "手机号"), ("手机",))
    tid_col = _find_col(cols, ("团队ID", "站点ID"), ("团队id", "站点id"))
    grp_col = _find_col(cols, ("所属管理分组",), ("管理分组",))
    lvl_col = _find_col(cols, ("骑手等级",), ("等级",))
    join_col = _find_col(cols, ("最新入职时间",), ("入职时间",))
    leave_col = _find_col(cols, ("最新离职时间",), ("离职时间",))
    status_col = _find_col(cols, ("在职状态",), ("在职状态",))
    tenure_col = _find_col(cols, ("入职时长",), ("入职时长",))
    act_col = _find_col(cols, ("活跃天数",), ("活跃天数",))
    on_col = _find_col(cols, ("有效在线时长",), ("有效在线时长",))
    lunch_col = _find_col(cols, ("午高峰有效在线时长",), ("午高峰",))
    dinner_col = _find_col(cols, ("晚高峰有效在线时长",), ("晚高峰",))
    done_col = _find_col(cols, ("有效完成单", "完成单"), ("有效完成单",))
    good_col = _find_col(cols, ("好评数",), ("好评数",))

    df = raw_detail_df.copy()
    if date_col:
        df["__sort_d"] = df[date_col].astype(str)
        df = df.sort_values("__sort_d", ascending=True)

    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for _, row in df.iterrows():
        rid = _norm_rider_id(row[rid_col])
        team = _clean_text(row[team_col])
        if not rid or not team:
            continue
        key = (rid, team)
        rec = groups.get(key)
        if rec is None:
            rec = {
                "开始日期": start_dt,
                "截止日期": end_dt,
                "骑手ID": int(rid) if rid.isdigit() and len(rid) <= 14 else rid,
                "骑手姓名": "",
                "骑手手机号": "",
                "团队ID": None,
                "团队名称": team,
                "所属管理分组": None,
                "骑手等级": "",
                "最新入职时间": "",
                "最新离职时间": "",
                "在职状态": "",
                "入职时长": "",
                "活跃天数": 0,
                "_on_h": 0.0,
                "_lunch_h": 0.0,
                "_dinner_h": 0.0,
                "有效完成单": 0,
                "好评数": 0,
            }
            groups[key] = rec
        # Update snapshot metadata from latest row
        if name_col and _clean_text(row[name_col]):
            rec["骑手姓名"] = _clean_text(row[name_col])
        if phone_col and _clean_text(row[phone_col]):
            rec["骑手手机号"] = _clean_text(row[phone_col])
        if tid_col and _norm_rider_id(row[tid_col]):
            tv = _norm_rider_id(row[tid_col])
            rec["团队ID"] = int(tv) if tv.isdigit() and len(tv) <= 14 else tv
        if grp_col and _clean_text(row[grp_col]):
            rec["所属管理分组"] = _clean_text(row[grp_col])
        if lvl_col and _clean_text(row[lvl_col]):
            rec["骑手等级"] = _clean_text(row[lvl_col])
        if join_col and _clean_text(row[join_col]):
            rec["最新入职时间"] = _clean_text(row[join_col])
        if leave_col and _clean_text(row[leave_col]):
            rec["最新离职时间"] = _clean_text(row[leave_col])
        if status_col and _clean_text(row[status_col]):
            rec["在职状态"] = _clean_text(row[status_col])
        if tenure_col and _clean_text(row[tenure_col]):
            rec["入职时长"] = _clean_text(row[tenure_col])
        # Accumulate metrics
        if act_col:
            rec["活跃天数"] += int(round(_to_float(row[act_col])))
        if on_col:
            rec["_on_h"] += _parse_duration_to_hours(row[on_col]) or 0.0
        if lunch_col:
            rec["_lunch_h"] += _parse_duration_to_hours(row[lunch_col]) or 0.0
        if dinner_col:
            rec["_dinner_h"] += _parse_duration_to_hours(row[dinner_col]) or 0.0
        if done_col:
            rec["有效完成单"] += int(round(_to_float(row[done_col])))
        if good_col:
            rec["好评数"] += int(round(_to_float(row[good_col])))

    final_rows: list[dict[str, Any]] = []
    for rec in groups.values():
        done_v = rec["有效完成单"]
        good_v = rec["好评数"]
        rate = round(good_v / done_v, 4) if done_v > 0 else 0.0
        final_rows.append({
            "开始日期": rec["开始日期"],
            "截止日期": rec["截止日期"],
            "骑手ID": rec["骑手ID"],
            "骑手姓名": rec["骑手姓名"],
            "骑手手机号": rec["骑手手机号"],
            "团队ID": rec["团队ID"],
            "团队名称": rec["团队名称"],
            "所属管理分组": rec["所属管理分组"],
            "骑手等级": rec["骑手等级"],
            "最新入职时间": rec["最新入职时间"],
            "最新离职时间": rec["最新离职时间"],
            "在职状态": rec["在职状态"],
            "入职时长": rec["入职时长"],
            "活跃天数": rec["活跃天数"],
            "有效在线时长": _format_duration_hms(rec["_on_h"]),
            "午高峰有效在线时长": _format_duration_hms(rec["_lunch_h"]),
            "晚高峰有效在线时长": _format_duration_hms(rec["_dinner_h"]),
            "有效完成单": done_v,
            "好评数": good_v,
            "好评率": rate,
        })
    return pd.DataFrame(final_rows, columns=out_cols)


def compute_delivery_metrics(
    delivery_df: pd.DataFrame | None,
    problem_df: pd.DataFrame | None = None,
    fraud_df: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Aggregate completed orders (valid vs late) and safety-fund attendance days from delivery_fee,
    following the part-time payroll logic in processor.py:
    1) Filter delivery_fee rows where 详情 contains '完成单' (deduplicated by 运单号) and exclude fraud orders.
    2) Match 运单号 against problem_df rows where 类型 contains '不准时' -> 完成单-不准时 vs 有效完成单.
    3) Count unique order dates per rider_id across all stations and assign total attendance days to
       the rider's main station (station with the most completed orders; auxiliary stations get 0).
    """
    empty_res: dict[str, Any] = {
        "has_data": False,
        "orders_by_team_rider": {},
        "orders_by_norm_team_rider": {},
        "split_by_team_rider": {},
        "split_by_norm_team_rider": {},
        "sep_orders_by_team_rider": {},
        "sep_orders_by_norm_team_rider": {},
        "deliver_sep_orders_by_team_rider": {},
        "deliver_sep_orders_by_norm_team_rider": {},
        "attendance_by_team_rider": {},
        "attendance_by_norm_team_rider": {},
        "base_unit_price_by_team": {},
        "base_unit_price_by_norm_team": {},
        "valid_rows": 0,
        "late_rows": 0,
        "timeout_rows": 0,
        "t10_rows": 0,
        "sep_order_rows": 0,
        "deliver_sep_order_rows": 0,
        "fraud_excluded": 0,
    }
    if delivery_df is None or delivery_df.empty:
        return empty_res

    cols = [str(c) for c in delivery_df.columns]
    detail_col = _find_col(cols, ("详情", "订单详情"), ("详情",))
    wb_col = _find_col(cols, ("运单号", "运单id", "配送单号"), ("运单号", "运单id"))
    team_col = _find_col(cols, ("团队名称", "所属站点", "站点名称", "骑手所属站点名称"), ("团队名称", "站点"))
    rid_col = _find_col(cols, ("骑手ID", "骑手id"), ("骑手id",))
    date_col = _find_col(cols, ("账单时间", "日期", "业务交易时间", "运单完成时间"), ("账单时间", "日期", "时间"))

    if not (team_col and rid_col):
        return empty_res

    df = delivery_df
    if detail_col:
        mask = df[detail_col].astype(str).str.contains("完成单", na=False)
        df = df.loc[mask]
    if df.empty:
        return empty_res

    # 提取问题单中的不准时 / 超时 / T10 运单号集合
    late_waybills: set[str] = set()
    timeout_waybills: set[str] = set()
    t10_waybills: set[str] = set()
    if problem_df is not None and not problem_df.empty:
        p_cols = [str(c) for c in problem_df.columns]
        p_type = _find_col(p_cols, ("类型", "问题类型"), ("类型",))
        p_wb = _find_col(p_cols, ("运单号", "运单id", "订单号"), ("运单号", "运单id"))
        if p_type and p_wb:
            p_types = problem_df[p_type].tolist()
            p_wbs = problem_df[p_wb].tolist()
            for t_val, w_val in zip(p_types, p_wbs):
                t_txt = _clean_text(t_val)
                clean_w = _clean_order_no(w_val)
                if not clean_w:
                    continue
                w_str = str(clean_w)
                if "不准时" in t_txt:
                    late_waybills.add(w_str)
                if "超时" in t_txt:
                    timeout_waybills.add(w_str)
                if "t10" in t_txt.lower():
                    t10_waybills.add(w_str)

    # 提取欺诈单运单号集合
    fraud_waybills: set[str] = set()
    if fraud_df is not None and not fraud_df.empty:
        f_cols = [str(c) for c in fraud_df.columns]
        f_wb = _find_col(f_cols, ("运单号", "运单id", "运单ID", "订单号"), ("运单号", "运单id"))
        if f_wb:
            for w_val in fraud_df[f_wb].tolist():
                clean_w = _clean_order_no(w_val)
                if clean_w:
                    fraud_waybills.add(str(clean_w))

    teams = df[team_col].tolist()
    rids = df[rid_col].tolist()
    wbs = df[wb_col].tolist() if wb_col else [None] * len(df)
    dates = df[date_col].tolist() if date_col else [None] * len(df)
    details = df[detail_col].tolist() if detail_col else [""] * len(df)
    tag_col = _find_col(cols, ("订单标签", "标品", "业务类型", "备注"), ("标签", "标品"))
    tags = df[tag_col].tolist() if tag_col else [""] * len(df)
    base_fee_col = _find_col(cols, ("基础配送费",), ("基础配送费",))
    amount_col = _find_col(cols, ("金额", "总金额"), ("金额",))
    if amount_col and base_fee_col and amount_col == base_fee_col:
        amount_col = None
    base_fees = df[base_fee_col].tolist() if base_fee_col else [None] * len(df)
    amounts = df[amount_col].tolist() if amount_col else [None] * len(df)

    seen_wbs: set[str] = set()
    orders_by_tr: dict[tuple[str, str], list[int]] = {}       # (team, rid) -> [valid_cnt, late_cnt]
    # split_by_tr: [pure_valid_cnt, timeout_cnt, t10_cnt, weekday_cnt, weekend_cnt] (供东莞基本提成拆分列)
    split_by_tr: dict[tuple[str, str], list[int]] = {}
    sep_by_tr: dict[tuple[str, str], int] = {}
    deliver_sep_by_tr: dict[tuple[str, str], int] = {}
    team_rider_dates: dict[tuple[str, str], set[str]] = {}
    team_fee_stats: dict[str, list[float]] = {}  # team -> [order_cnt, base_fee_sum, amount_sum]
    valid_total = 0
    late_total = 0
    timeout_total = 0
    t10_total = 0
    sep_order_total = 0
    deliver_sep_order_total = 0
    fraud_excluded = 0

    # 高基数 50 万+ 行循环热路径缓存（骑手 ~1k、站点 ~20、日期 ~31、详情/标签 <20）
    rid_cache: dict[Any, str] = {}
    team_cache: dict[Any, str] = {}
    date_cache: dict[Any, tuple[str, int]] = {}  # raw_prefix -> (d_key, day_kind: 0=none, 1=weekday, 2=weekend)
    detail_cache: dict[Any, tuple[bool, bool, bool]] = {}  # raw_detail -> (has_timeout_or_late, has_qu_sep, has_song_sep)
    tag_sep_cache: dict[Any, tuple[bool, bool]] = {}  # raw_tag -> (has_qu_sep, has_song_sep)

    for raw_team, raw_rid, raw_wb, raw_date, raw_detail, raw_tag, raw_bf, raw_amt in zip(
        teams, rids, wbs, dates, details, tags, base_fees, amounts
    ):
        rid = rid_cache.get(raw_rid)
        if rid is None:
            rid = _norm_rider_id(raw_rid)
            rid_cache[raw_rid] = rid
        team = team_cache.get(raw_team)
        if team is None:
            team = _clean_text(raw_team)
            team_cache[raw_team] = team
        if not rid or not team:
            continue
        if raw_wb is not None:
            if isinstance(raw_wb, str):
                wb_str = raw_wb.strip().lstrip("'").strip()
            else:
                wb_no = _clean_order_no(raw_wb)
                wb_str = str(wb_no) if wb_no else ""
            if wb_str:
                if wb_str in seen_wbs:
                    continue
                seen_wbs.add(wb_str)
        else:
            wb_str = ""

        if raw_date is not None:
            d_cache_key = raw_date[:10] if isinstance(raw_date, str) and len(raw_date) >= 10 else raw_date
            cached_d = date_cache.get(d_cache_key)
            if cached_d is None:
                parsed_d = _parse_excel_date(d_cache_key, keep_time=False)
                if isinstance(parsed_d, dt.date):
                    cached_d = (parsed_d.isoformat(), 2 if parsed_d.weekday() >= 5 else 1)
                else:
                    d_txt = _clean_text(raw_date)[:10]
                    cached_d = (d_txt, 0)
                date_cache[d_cache_key] = cached_d
            d_key, day_kind = cached_d
        else:
            d_key, day_kind = "", 0

        key = (team, rid)

        # 出勤天数按「骑手 + 实际跑单站点」统计，欺诈单仅从有效完成单中剔除
        if wb_str and wb_str in fraud_waybills:
            fraud_excluded += 1
            if d_key:
                d_set = team_rider_dates.get(key)
                if d_set is None:
                    team_rider_dates[key] = {d_key}
                else:
                    d_set.add(d_key)
            continue

        is_late = bool(wb_str and wb_str in late_waybills)
        pair = orders_by_tr.get(key)
        if pair is None:
            orders_by_tr[key] = [0, 1] if is_late else [1, 0]
        elif is_late:
            pair[1] += 1
        else:
            pair[0] += 1
        if is_late:
            late_total += 1
        else:
            valid_total += 1

        # 按站点聚合非欺诈完成单的基础配送费与金额（供「分析」U 列基础单价使用）
        if base_fee_col or amount_col:
            fs_item = team_fee_stats.get(team)
            bf_val = _to_float(raw_bf) if base_fee_col else 0.0
            amt_val = _to_float(raw_amt) if amount_col else 0.0
            if fs_item is None:
                team_fee_stats[team] = [1.0, bf_val, amt_val]
            else:
                fs_item[0] += 1.0
                fs_item[1] += bf_val
                fs_item[2] += amt_val

        # 东莞拆分口径：T10 / 超时 / 纯完成单 + 工作日 / 周末
        det_flags = detail_cache.get(raw_detail)
        if det_flags is None:
            detail_txt = _clean_text(raw_detail)
            det_flags = (
                ("超时" in detail_txt) or ("不准时" in detail_txt),
                ("取分离" in detail_txt) or ("取送分离" in detail_txt),
                ("送分离" in detail_txt),
            )
            detail_cache[raw_detail] = det_flags
        det_late, det_sep, det_deliver_sep = det_flags

        is_t10 = bool(wb_str and wb_str in t10_waybills)
        is_timeout = (not is_t10) and (det_late or bool(wb_str and wb_str in timeout_waybills))
        sp = split_by_tr.get(key)
        if sp is None:
            sp = [0, 0, 0, 0, 0]
            split_by_tr[key] = sp
        if is_t10:
            sp[2] += 1
            t10_total += 1
        elif is_timeout:
            sp[1] += 1
            timeout_total += 1
        else:
            sp[0] += 1
        if day_kind == 2:
            sp[4] += 1
        elif day_kind == 1:
            sp[3] += 1

        # A-6: 识别「取分离单」与「送分离单」（基于订单标签/标品/详情，与排除分离站点解耦）
        tag_flags = tag_sep_cache.get(raw_tag)
        if tag_flags is None:
            tag_txt = _clean_text(raw_tag)
            tag_flags = (
                ("取分离" in tag_txt) or ("取送分离" in tag_txt),
                ("送分离" in tag_txt),
            )
            tag_sep_cache[raw_tag] = tag_flags
        tag_sep, tag_deliver_sep = tag_flags
        if tag_sep or det_sep:
            sep_by_tr[key] = sep_by_tr.get(key, 0) + 1
            sep_order_total += 1
        if tag_deliver_sep or det_deliver_sep:
            deliver_sep_by_tr[key] = deliver_sep_by_tr.get(key, 0) + 1
            deliver_sep_order_total += 1

        if d_key:
            d_set = team_rider_dates.get(key)
            if d_set is None:
                team_rider_dates[key] = {d_key}
            else:
                d_set.add(d_key)

    # 在去重后的 ~800 个 (team, rid) 键上汇总 norm_key，避免 50 万行重复正则与双份字典写入
    norm_station_cache: dict[str, str] = {}
    orders_by_norm_tr: dict[tuple[str, str], list[int]] = {}
    for (team, rid), pair in orders_by_tr.items():
        nt = norm_station_cache.get(team)
        if nt is None:
            nt = _norm_station_key(team)
            norm_station_cache[team] = nt
        nk = (nt, rid)
        np = orders_by_norm_tr.get(nk)
        if np is None:
            orders_by_norm_tr[nk] = [pair[0], pair[1]]
        else:
            np[0] += pair[0]
            np[1] += pair[1]

    split_by_norm_tr: dict[tuple[str, str], list[int]] = {}
    for (team, rid), sp in split_by_tr.items():
        nt = norm_station_cache.setdefault(team, _norm_station_key(team))
        nk = (nt, rid)
        nsp = split_by_norm_tr.get(nk)
        if nsp is None:
            split_by_norm_tr[nk] = list(sp)
        else:
            for idx_i in range(5):
                nsp[idx_i] += sp[idx_i]

    sep_by_norm_tr: dict[tuple[str, str], int] = {}
    for (team, rid), cnt in sep_by_tr.items():
        nt = norm_station_cache.setdefault(team, _norm_station_key(team))
        nk = (nt, rid)
        sep_by_norm_tr[nk] = sep_by_norm_tr.get(nk, 0) + cnt

    deliver_sep_by_norm_tr: dict[tuple[str, str], int] = {}
    for (team, rid), cnt in deliver_sep_by_tr.items():
        nt = norm_station_cache.setdefault(team, _norm_station_key(team))
        nk = (nt, rid)
        deliver_sep_by_norm_tr[nk] = deliver_sep_by_norm_tr.get(nk, 0) + cnt

    norm_team_rider_dates: dict[tuple[str, str], set[str]] = {}
    for (team, rid), dset in team_rider_dates.items():
        nt = norm_station_cache.setdefault(team, _norm_station_key(team))
        nk = (nt, rid)
        existing = norm_team_rider_dates.get(nk)
        if existing is None:
            norm_team_rider_dates[nk] = set(dset)
        else:
            existing.update(dset)

    attendance_by_tr = {k: len(v) for k, v in team_rider_dates.items()}
    attendance_by_norm_tr = {k: len(v) for k, v in norm_team_rider_dates.items()}

    base_unit_price_by_team: dict[str, float] = {}
    base_unit_price_by_norm_team: dict[str, float] = {}
    for team, (cnt_f, bf_sum, amt_sum) in team_fee_stats.items():
        if cnt_f <= 0:
            continue
        is_rtmart = "大润发" in team
        if is_rtmart:
            if not amount_col and not base_fee_col:
                continue
            fee_sum = amt_sum if amount_col else bf_sum
        else:
            if not base_fee_col and not amount_col:
                continue
            fee_sum = bf_sum if base_fee_col else amt_sum
        unit_p = round(fee_sum / cnt_f, 2)
        base_unit_price_by_team[team] = unit_p
        nt = norm_station_cache.setdefault(team, _norm_station_key(team))
        base_unit_price_by_norm_team[nt] = unit_p

    return {
        "has_data": bool(orders_by_tr),
        "orders_by_team_rider": {k: (v[0], v[1]) for k, v in orders_by_tr.items()},
        "orders_by_norm_team_rider": {k: (v[0], v[1]) for k, v in orders_by_norm_tr.items()},
        "split_by_team_rider": {k: tuple(v) for k, v in split_by_tr.items()},
        "split_by_norm_team_rider": {k: tuple(v) for k, v in split_by_norm_tr.items()},
        "sep_orders_by_team_rider": sep_by_tr,
        "sep_orders_by_norm_team_rider": sep_by_norm_tr,
        "deliver_sep_orders_by_team_rider": deliver_sep_by_tr,
        "deliver_sep_orders_by_norm_team_rider": deliver_sep_by_norm_tr,
        "attendance_by_team_rider": attendance_by_tr,
        "attendance_by_norm_team_rider": attendance_by_norm_tr,
        "base_unit_price_by_team": base_unit_price_by_team,
        "base_unit_price_by_norm_team": base_unit_price_by_norm_team,
        "valid_rows": valid_total,
        "late_rows": late_total,
        "timeout_rows": timeout_total,
        "t10_rows": t10_total,
        "sep_order_rows": sep_order_total,
        "deliver_sep_order_rows": deliver_sep_order_total,
        "fraud_excluded": fraud_excluded,
    }


def _normalize_invitation_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """Add canonical column aliases for Fengshen invitation_records so both
    「邀请人ID/新人ID」 and 「推荐人ID/被推荐人ID」 template headers match cleanly.
    """
    if df is None or df.empty:
        return df
    out = df.copy()
    alias_pairs = (
        ("邀请时间", "推荐时间"),
        ("邀请人ID", "推荐人ID"),
        ("邀请人", "推荐人姓名"),
        ("新人ID", "被推荐人ID"),
        ("新人姓名", "被推荐人姓名"),
        ("邀请状态", "推荐状态"),
        ("新人入职状态", "入职状态"),
        ("邀请站点", "推荐站点"),
        ("第1期活动时间", "活动时间1-开始时间"),
        ("第1期达成状态", "活动时间1-状态"),
        ("新人礼活动时间", "活动时间1-开始时间"),
        ("新人礼达成状态", "活动时间1-状态"),
    )
    existing = {_norm_header(c): c for c in out.columns}
    for src_name, dst_name in alias_pairs:
        src_col = existing.get(_norm_header(src_name))
        if src_col is not None and _norm_header(dst_name) not in existing:
            out[dst_name] = out[src_col]
            existing[_norm_header(dst_name)] = dst_name
    return out


def _compile_formula_template(formula: str, src_row: int) -> list[str]:
    """Split formula once at unanchored src_row tokens so translating to dst_row is a single str.join."""
    parts: list[str] = []
    last_end = 0
    for m in _CELL_REF_RE.finditer(formula):
        row_str = m.group("row")
        if row_str.startswith("$"):
            continue
        if int(row_str) == src_row:
            parts.append(formula[last_end:m.start()] + f"{m.group('sheet') or ''}{m.group('col')}")
            last_end = m.end()
    parts.append(formula[last_end:])
    return parts


def _translate_formula_fast(formula: str, src_row: int, dst_row: int, col_letter: str) -> str:
    """High-speed relative-row formula translation from src_row to dst_row (30x faster than Translator)."""
    if src_row == dst_row:
        return formula
    delta = dst_row - src_row
    # 仅平移未加 $ 锁定且恰好等于 src_row 的行引用，完整保护 $A$1、全列 A:A 及 _xlfn.XLOOKUP
    def _shift(match: re.Match) -> str:
        row_str = match.group("row")
        if row_str.startswith("$"):
            return match.group(0)
        r_num = int(row_str)
        if r_num == src_row:
            return f"{match.group('sheet') or ''}{match.group('col')}{r_num + delta}"
        return match.group(0)
    return _CELL_REF_RE.sub(_shift, formula)


def _copy_row_style(ws, src_row: int, dst_row: int, max_col: int) -> None:
    """Share openpyxl internal _style index directly (50x faster than deep-copying 5 style objects)."""
    if src_row == dst_row:
        return
    for col_idx in range(1, max_col + 1):
        src_cell = ws.cell(row=src_row, column=col_idx)
        if src_cell.has_style:
            ws.cell(row=dst_row, column=col_idx)._style = copy(src_cell._style)


def _extract_formula(val: Any) -> tuple[str, bool] | None:
    """Return (formula_text, is_array_formula) for plain formula strings and openpyxl ArrayFormula objects."""
    if isinstance(val, ArrayFormula) and val.text and val.text.startswith("="):
        return val.text, True
    if isinstance(val, str) and val.startswith("="):
        return val, False
    return None


def _build_formula_cell_value(formula_text: str, is_array: bool, src_row: int, dst_row: int, col_letter: str) -> Any:
    translated = _translate_formula_fast(formula_text, src_row, dst_row, col_letter)
    if is_array:
        return ArrayFormula(ref=f"{col_letter}{dst_row}", text=translated)
    return translated


def _write_dataframe_to_sheet(
    ws,
    sheet_spec: SheetSpec,
    df: pd.DataFrame,
    *,
    fast_writer: FulltimeFastSheetWriter | None = None,
) -> int:
    """Write DataFrame rows into ws starting at data_start_row, preserving formula & array-formula columns."""
    start_row = sheet_spec.data_start_row
    max_col = max(ws.max_column, len(sheet_spec.headers))

    # 采集样本公式（同时支持普通公式与 Excel 365 ArrayFormula）
    sample_formulas: dict[int, tuple[str, bool]] = {}
    for col_idx in range(1, max_col + 1):
        val = ws.cell(row=start_row, column=col_idx).value
        parsed = _extract_formula(val)
        if parsed is not None:
            sample_formulas[col_idx] = parsed

    # 清理旧数据行（保留样本行用于复制样式）
    if ws.max_row > start_row:
        ws.delete_rows(start_row + 1, ws.max_row - start_row)

    if df is None or df.empty:
        # 清空样本行非公式值
        for col_idx in range(1, max_col + 1):
            if col_idx not in sample_formulas:
                ws.cell(row=start_row, column=col_idx, value=None)
        return 0

    # 按表头精确匹配列映射（兼容表头顺序差异与 pandas 同名重复列 .1/.2 后缀）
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
            # 优先匹配 pandas 去重命名列（如 有效在线时长.1）
            dup_key = _norm_header(f"{header}.{occ}")
            if dup_key in df_exact_map:
                matched_col = df_exact_map[dup_key]
            elif norm_h in df_norm_cols and len(df_norm_cols[norm_h]) > occ:
                matched_col = df_norm_cols[norm_h][occ]
        if matched_col is not None:
            col_mapping.append((idx, matched_col))

    # 若模板完全未匹配到列名，按位置兜底映射到非公式列
    if not col_mapping:
        non_formula_cols = [i for i in range(1, max_col + 1) if i not in sample_formulas]
        for col_idx, src_col in zip(non_formula_cols, df.columns):
            col_mapping.append((col_idx, str(src_col)))

    # 超过阈值的大底表走流式 XML 写入（保留样本行样式与公式列），避免 openpyxl 百万级 Cell 内存与序列化瓶颈
    if fast_writer is not None and len(df) > FAST_SHEET_MIN_ROWS:
        return fast_writer.stage_source_sheet(
            ws,
            sheet_name=sheet_spec.name,
            start_row=start_row,
            max_col=max_col,
            col_mapping=col_mapping,
            sample_formulas=sample_formulas,
            df=df,
            compile_formula_fn=_compile_formula_template,
        )

    # 统一纯日期列格式为 yyyy/m/d（防 0:00:00），短整型 ID 列格式为 General
    for col_idx, src_col in col_mapping:
        sc = ws.cell(row=start_row, column=col_idx)
        hdr_txt = str(ws.cell(row=max(1, start_row - 1), column=col_idx).value or "").strip()
        sample_vals = [
            v for v in df[src_col].iloc[:100].tolist()
            if v is not None and not (isinstance(v, float) and math.isnan(v))
        ]
        dt_vals = [v for v in sample_vals if isinstance(v, (dt.date, dt.datetime, pd.Timestamp))]
        if dt_vals:
            has_time = any(
                isinstance(v, (dt.datetime, pd.Timestamp)) and (v.hour or v.minute or v.second)
                for v in dt_vals
            )
            if hdr_txt == "日期" or not has_time:
                sc.number_format = "yyyy/m/d"
            elif sc.number_format in (None, "", "General"):
                sc.number_format = "yyyy-mm-dd hh:mm:ss"
        elif sample_vals and all(isinstance(v, int) and not isinstance(v, bool) for v in sample_vals[:50]):
            hdr_low = hdr_txt.lower()
            if hdr_low.endswith("id") or any(abs(v) >= 10**11 for v in sample_vals[:50]):
                sc.number_format = "0"
            elif sc.number_format == "@":
                sc.number_format = "General"

    sample_styles = [ws.cell(row=start_row, column=c)._style for c in range(1, max_col + 1)]
    col_letters = {c_idx: get_column_letter(c_idx) for c_idx in sample_formulas}
    ws_cell = ws.cell
    mapped_indices = [col_idx for col_idx, _ in col_mapping]
    mapped_lists = [df[src_col].tolist() for _, src_col in col_mapping]
    n_rows = len(df)
    formula_items = [(col_idx, formula, is_arr, col_letters[col_idx]) for col_idx, (formula, is_arr) in sample_formulas.items()]

    for row_offset in range(n_rows):
        r_idx = start_row + row_offset
        if row_offset > 0:
            for c_idx in range(1, max_col + 1):
                ws_cell(row=r_idx, column=c_idx)._style = copy(sample_styles[c_idx - 1])
        for col_idx, col_vals in zip(mapped_indices, mapped_lists):
            raw = col_vals[row_offset]
            if raw is not None:
                if isinstance(raw, float) and math.isnan(raw):
                    raw = None
                elif not isinstance(raw, (str, int, float, bool, dt.date, dt.datetime, list, dict)) and pd.isna(raw):
                    raw = None
            ws_cell(row=r_idx, column=col_idx, value=raw)
        for col_idx, formula, is_arr, col_l in formula_items:
            ws_cell(
                row=r_idx,
                column=col_idx,
                value=_build_formula_cell_value(formula, is_arr, start_row, r_idx, col_l),
            )

    return len(df)


def build_payment_binding_map(payment_binding_df: pd.DataFrame | None) -> dict[str, dict[str, str]]:
    """Build rider_id -> payment binding lookup for auto-filling non-formula binding columns in 配送所得表."""
    out: dict[str, dict[str, str]] = {}
    if payment_binding_df is None or payment_binding_df.empty:
        return out
    cols = [str(c) for c in payment_binding_df.columns]
    rid_col = _find_col(cols, ("骑手ID", "骑手id"), ("骑手id",))
    if not rid_col:
        return out
    fs_col = _find_col(cols, ("风神绑定",), ("风神绑定",))
    pf_col = _find_col(cols, ("发薪平台绑定", "云优绑定", "商翼绑定"), ("平台绑定", "云优绑定", "商翼绑定"))
    st_col = _find_col(cols, ("绑定情况",), ("绑定情况",))
    id_col = _find_col(cols, ("收款人身份证号码", "收款人身份证"), ("收款人身份证",))
    ph_col = _find_col(cols, ("收款人手机号码", "收款人手机号"), ("收款人手机",))

    for _, row in payment_binding_df.iterrows():
        rid = _norm_rider_id(row[rid_col])
        if not rid or rid in out:
            continue
        out[rid] = {
            "fengshen_bind": _clean_text(row[fs_col]) if fs_col else "",
            "platform_bind": _clean_text(row[pf_col]) if pf_col else "",
            "bind_status": _clean_text(row[st_col]) if st_col else "",
            "payee_idcard": _clean_order_no(row[id_col]) or "" if id_col else "",
            "payee_phone": _clean_order_no(row[ph_col]) or "" if ph_col else "",
        }
    return out


def _write_summary_roster_to_sheet(
    ws,
    sheet_spec: SheetSpec,
    roster: list[dict[str, str]],
    *,
    city: str = "",
    team_id_map: dict[str, Any] | None = None,
    delivery_metrics: dict[str, Any] | None = None,
    salary_plan_map: dict[str, dict[str, Any]] | None = None,
    abnormal_exit_map: dict[str, dict[str, Any]] | None = None,
    brand_orders_map: dict[str, Any] | None = None,
    payment_binding_map: dict[str, dict[str, str]] | None = None,
) -> int:
    """Populate full-staff skeleton columns, delivery-derived order/attendance metrics, and translate built-in formulas."""
    start_row = sheet_spec.data_start_row
    max_col = max(ws.max_column, len(sheet_spec.headers))

    sample_formulas: dict[int, tuple[str, bool]] = {}
    for col_idx in range(1, max_col + 1):
        val = ws.cell(row=start_row, column=col_idx).value
        parsed = _extract_formula(val)
        if parsed is not None:
            sample_formulas[col_idx] = parsed

    if ws.max_row > start_row:
        ws.delete_rows(start_row + 1, ws.max_row - start_row)

    if not roster:
        for col_idx in range(1, max_col + 1):
            if col_idx not in sample_formulas:
                ws.cell(row=start_row, column=col_idx, value=None)
        return 0

    # 定位基础信息列（城市、团队ID、团队/站点名称、骑手ID、骑手姓名、在职/离职状态列）
    header_row_vals = [str(ws.cell(row=sheet_spec.header_row, column=c).value or "").strip() for c in range(1, max_col + 1)]
    norm_headers = [_norm_header(h) for h in header_row_vals]

    def _find_idx(pred) -> int | None:
        return next((i for i, (h, nh) in enumerate(zip(header_row_vals, norm_headers), 1) if i not in sample_formulas and pred(h, nh)), None)

    city_col_idx = _find_idx(lambda h, nh: nh == "城市" or "城市" in nh)
    team_id_col_idx = _find_idx(lambda h, nh: nh in ("团队id", "站点id", "所属站点id"))
    team_col_idx = (
        _find_idx(lambda h, nh: any(k in nh for k in ("团队名称", "站点名称", "所属站点")) and "id" not in nh)
        or _find_idx(lambda h, nh: nh in ("站点", "团队") or ("站点" in nh and "id" not in nh))
    )
    rid_col_idx = (
        _find_idx(lambda h, nh: ("骑手" in nh or "人员" in nh) and "id" in nh)
        or _find_idx(lambda h, nh: nh == "id")
    )
    name_col_idx = (
        _find_idx(lambda h, nh: any(k in nh for k in ("骑手姓名", "骑手名称", "姓名")))
        or _find_idx(lambda h, nh: nh == "骑手")
    )
    status_col_idx = (
        None
        if sheet_spec.role == "delivery_income"
        else _find_idx(lambda h, nh: any(k in h for k in ("离职", "在职状态", "兼全职", "人员状态")))
    )

    # 配送单聚合列（仅针对模板中的非公式空白列自动回填；已有公式列如韶关基本提成 G/H/I 保持不动）
    has_deliv = bool(delivery_metrics and delivery_metrics.get("has_data"))
    orders_map: dict[tuple[str, str], tuple[int, int]] = delivery_metrics.get("orders_by_team_rider", {}) if has_deliv else {}
    orders_norm_map: dict[tuple[str, str], tuple[int, int]] = delivery_metrics.get("orders_by_norm_team_rider", {}) if has_deliv else {}
    split_map: dict[tuple[str, str], tuple[int, int, int, int, int]] = delivery_metrics.get("split_by_team_rider", {}) if has_deliv else {}
    split_norm_map: dict[tuple[str, str], tuple[int, int, int, int, int]] = delivery_metrics.get("split_by_norm_team_rider", {}) if has_deliv else {}
    att_days_map: dict[tuple[str, str], int] = delivery_metrics.get("attendance_by_team_rider", {}) if has_deliv else {}
    att_days_norm_map: dict[tuple[str, str], int] = delivery_metrics.get("attendance_by_norm_team_rider", {}) if has_deliv else {}
    sep_orders_map: dict[tuple[str, str], int] = delivery_metrics.get("sep_orders_by_team_rider", {}) if has_deliv else {}
    sep_orders_norm_map: dict[tuple[str, str], int] = delivery_metrics.get("sep_orders_by_norm_team_rider", {}) if has_deliv else {}
    deliver_sep_orders_map: dict[tuple[str, str], int] = delivery_metrics.get("deliver_sep_orders_by_team_rider", {}) if has_deliv else {}
    deliver_sep_orders_norm_map: dict[tuple[str, str], int] = delivery_metrics.get("deliver_sep_orders_by_norm_team_rider", {}) if has_deliv else {}

    valid_done_col_idx: int | None = None
    late_done_col_idx: int | None = None
    timeout_done_col_idx: int | None = None
    t10_done_col_idx: int | None = None
    weekday_col_idx: int | None = None
    weekend_col_idx: int | None = None
    sep_order_col_idx: int | None = None
    deliver_sep_order_col_idx: int | None = None
    total_done_col_idx: int | None = None
    att_days_col_idx: int | None = None

    if has_deliv and sheet_spec.role == "basic_commission":
        valid_done_col_idx = _find_idx(lambda h, nh: "有效完成单" in nh and "不准时" not in nh)
        timeout_done_col_idx = _find_idx(lambda h, nh: "完成单" in nh and "超时" in nh)
        t10_done_col_idx = _find_idx(lambda h, nh: "完成单" in nh and "t10" in nh)
        late_done_col_idx = _find_idx(lambda h, nh: "完成单" in nh and "不准时" in nh)
        weekday_col_idx = _find_idx(lambda h, nh: nh == "工作日")
        weekend_col_idx = _find_idx(lambda h, nh: nh == "周末")
        sep_order_col_idx = _find_idx(
            lambda h, nh: nh == "取分离单" or ("取分离" in nh and not any(x in nh for x in ("提成", "差价", "已结")))
        )
        deliver_sep_order_col_idx = _find_idx(
            lambda h, nh: nh == "送分离单" or ("送分离" in nh and not any(x in nh for x in ("提成", "差价", "已结")))
        )
        total_done_col_idx = _find_idx(
            lambda h, nh: "总单量" in nh and not any(x in nh for x in ("账单", "线上", "麻豆人", "紫椴"))
        )
    elif has_deliv and sheet_spec.role == "safety_fund":
        att_days_col_idx = _find_idx(lambda h, nh: "出勤天" in nh and "已发" not in nh)

    brand_col_indices: list[tuple[int, str]] = []
    if brand_orders_map and sheet_spec.role == "basic_commission":
        by_tr_brands = brand_orders_map.get("by_team_rider") or {}
        for brand_name in by_tr_brands:
            b_idx = _find_idx(lambda h, nh, bn=_norm_header(brand_name): nh == bn)
            if b_idx:
                brand_col_indices.append((b_idx, brand_name))

    # 导入薪资方案 / 首跑日期 / 方案备注列（仅回填非公式列）
    plan_col_idx: int | None = None
    first_run_col_idx: int | None = None
    plan_note_col_idx: int | None = None
    if salary_plan_map:
        plan_col_idx = _find_idx(
            lambda h, nh: "薪资方案" in nh and not any(x in nh for x in ("线上", "名称id", "备注", "绑定"))
        )
        first_run_col_idx = _find_idx(lambda h, nh: "首跑" in nh)
        plan_note_col_idx = _find_idx(lambda h, nh: "薪资方案备注" in nh or "方案备注" in nh)

    # A-4: 三亚「所有补贴」非公式默认判断列（自离前 / 是否兼职转全职）
    pre_resign_col_idx: int | None = None
    part_to_full_col_idx: int | None = None
    part_to_full_date_col_idx: int | None = None
    if sheet_spec.role == "all_subsidies":
        pre_resign_col_idx = _find_idx(lambda h, nh: nh == "自离前")
        part_to_full_col_idx = _find_idx(lambda h, nh: nh in ("是否兼职转全职", "兼职转全职"))
    elif sheet_spec.role == "basic_commission":
        part_to_full_date_col_idx = _find_idx(lambda h, nh: "兼转全日期" in nh or "全职日期" in nh)

    # 配送所得表「是否异常」与「蓝橙离职流程备注」列 + 蓝橙4列档案 + 蓝橙流程 + 5 个支付绑定非公式列
    abnormal_col_idx: int | None = None
    exit_remark_col_idx: int | None = None
    lo_work_status_col_idx: int | None = None
    lo_recruit_col_idx: int | None = None
    lo_vacation_col_idx: int | None = None
    lo_rider_type_col_idx: int | None = None
    lo_flow_col_idx: int | None = None
    if sheet_spec.role == "delivery_income":
        if abnormal_exit_map:
            abnormal_col_idx = _find_idx(lambda h, nh: nh == "是否异常")
            exit_remark_col_idx = _find_idx(lambda h, nh: nh == "蓝橙离职流程备注")
        lo_work_status_col_idx = _find_idx(lambda h, nh: nh == "在职状态")
        lo_recruit_col_idx = _find_idx(lambda h, nh: nh == "招聘来源")
        lo_vacation_col_idx = _find_idx(lambda h, nh: nh == "是否寒暑假工")
        lo_rider_type_col_idx = _find_idx(lambda h, nh: nh == "骑手类型")
        lo_flow_col_idx = _find_idx(lambda h, nh: nh == "蓝橙流程")

    pb_fs_col_idx: int | None = None
    pb_pf_col_idx: int | None = None
    pb_st_col_idx: int | None = None
    pb_id_col_idx: int | None = None
    pb_ph_col_idx: int | None = None
    if payment_binding_map and sheet_spec.role == "delivery_income":
        pb_fs_col_idx = _find_idx(lambda h, nh: nh == "风神绑定")
        pb_pf_col_idx = _find_idx(lambda h, nh: nh in ("发薪平台绑定", "云优绑定", "商翼绑定"))
        pb_st_col_idx = _find_idx(lambda h, nh: nh == "绑定情况")
        pb_id_col_idx = _find_idx(lambda h, nh: nh in ("收款人身份证号码", "收款人身份证"))
        pb_ph_col_idx = _find_idx(lambda h, nh: nh in ("收款人手机号码", "收款人手机号", "手机号码"))

    use_split_mode = bool(timeout_done_col_idx or t10_done_col_idx)

    sample_styles = [ws.cell(row=start_row, column=c)._style for c in range(1, max_col + 1)]
    compiled_formulas = [
        (col_idx, _compile_formula_template(formula, start_row), is_arr, get_column_letter(col_idx))
        for col_idx, (formula, is_arr) in sample_formulas.items()
    ]
    ws_cell = ws.cell
    for row_offset, person in enumerate(roster):
        r_idx = start_row + row_offset
        if row_offset > 0:
            for c_idx in range(1, max_col + 1):
                ws_cell(row=r_idx, column=c_idx)._style = copy(sample_styles[c_idx - 1])
        if city_col_idx and city:
            ws_cell(row=r_idx, column=city_col_idx, value=city)
        if team_id_col_idx and team_id_map:
            tid = team_id_map.get(person["team"])
            if tid is not None:
                ws_cell(row=r_idx, column=team_id_col_idx, value=tid)
        if team_col_idx:
            ws_cell(row=r_idx, column=team_col_idx, value=person["team"])
        if rid_col_idx:
            rid_val: Any = int(person["rider_id"]) if person["rider_id"].isdigit() else person["rider_id"]
            ws_cell(row=r_idx, column=rid_col_idx, value=rid_val)
        if name_col_idx:
            ws_cell(row=r_idx, column=name_col_idx, value=person["rider_name"])
        if status_col_idx:
            tags = [t for t in (person.get("leave_info"), person.get("work_status"), person.get("change_info"), person.get("employment_type")) if t]
            ws_cell(row=r_idx, column=status_col_idx, value=" / ".join(tags))
        tr_key = (person["team"], person["rider_id"])
        norm_tr_key = (_norm_station_key(person["team"]), person["rider_id"])
        if use_split_mode:
            sp_vals = split_map.get(tr_key)
            if sp_vals is None:
                sp_vals = split_norm_map.get(norm_tr_key, (0, 0, 0, 0, 0))
            pure_v, to_cnt, t10_cnt, wd_cnt, we_cnt = sp_vals
            if valid_done_col_idx:
                ws_cell(row=r_idx, column=valid_done_col_idx, value=pure_v)
            if timeout_done_col_idx:
                ws_cell(row=r_idx, column=timeout_done_col_idx, value=to_cnt)
            if t10_done_col_idx:
                ws_cell(row=r_idx, column=t10_done_col_idx, value=t10_cnt)
            if weekday_col_idx:
                ws_cell(row=r_idx, column=weekday_col_idx, value=wd_cnt)
            if weekend_col_idx:
                ws_cell(row=r_idx, column=weekend_col_idx, value=we_cnt)
            if total_done_col_idx:
                ws_cell(row=r_idx, column=total_done_col_idx, value=pure_v + to_cnt + t10_cnt)
        elif valid_done_col_idx or late_done_col_idx or total_done_col_idx or weekday_col_idx or weekend_col_idx:
            ord_pair = orders_map.get(tr_key)
            if ord_pair is None:
                ord_pair = orders_norm_map.get(norm_tr_key, (0, 0))
            v_cnt, l_cnt = ord_pair
            if valid_done_col_idx:
                ws_cell(row=r_idx, column=valid_done_col_idx, value=v_cnt)
            if late_done_col_idx:
                ws_cell(row=r_idx, column=late_done_col_idx, value=l_cnt)
            if total_done_col_idx:
                ws_cell(row=r_idx, column=total_done_col_idx, value=v_cnt + l_cnt)
            if weekday_col_idx or weekend_col_idx:
                sp_vals = split_map.get(tr_key) or split_norm_map.get(norm_tr_key, (0, 0, 0, 0, 0))
                if weekday_col_idx:
                    ws_cell(row=r_idx, column=weekday_col_idx, value=sp_vals[3])
                if weekend_col_idx:
                    ws_cell(row=r_idx, column=weekend_col_idx, value=sp_vals[4])
        if sep_order_col_idx:
            sep_v = sep_orders_map.get(tr_key)
            if sep_v is None:
                sep_v = sep_orders_norm_map.get(norm_tr_key, 0)
            ws_cell(row=r_idx, column=sep_order_col_idx, value=sep_v)
        if deliver_sep_order_col_idx:
            dsep_v = deliver_sep_orders_map.get(tr_key)
            if dsep_v is None:
                dsep_v = deliver_sep_orders_norm_map.get(norm_tr_key, 0)
            ws_cell(row=r_idx, column=deliver_sep_order_col_idx, value=dsep_v)
        if brand_col_indices and brand_orders_map:
            b_tr_all = brand_orders_map.get("by_team_rider") or {}
            b_norm_all = brand_orders_map.get("by_norm_team_rider") or {}
            for b_col_i, b_name in brand_col_indices:
                b_map = b_tr_all.get(b_name) or {}
                b_val = b_map.get(tr_key)
                if b_val is None:
                    b_val = (b_norm_all.get(b_name) or {}).get(norm_tr_key, 0)
                ws_cell(row=r_idx, column=b_col_i, value=b_val)
        if att_days_col_idx:
            att_d = att_days_map.get(tr_key)
            if att_d is None:
                att_d = att_days_norm_map.get(norm_tr_key, 0)
            ws_cell(row=r_idx, column=att_days_col_idx, value=att_d)
        if salary_plan_map and (plan_col_idx or first_run_col_idx or plan_note_col_idx):
            plan_rec = (
                salary_plan_map.get(f"{person['rider_id']}|{person['team']}")
                or salary_plan_map.get(f"{person['rider_id']}|{_norm_station_key(person['team'])}")
                or salary_plan_map.get(person["rider_id"])
            )
            if plan_rec:
                if plan_col_idx and plan_rec.get("salary_plan"):
                    ws_cell(row=r_idx, column=plan_col_idx, value=plan_rec["salary_plan"])
                if first_run_col_idx and plan_rec.get("first_run_date"):
                    fr_val = _parse_excel_date(plan_rec["first_run_date"], keep_time=False)
                    ws_cell(row=r_idx, column=first_run_col_idx, value=fr_val)
                if plan_note_col_idx and plan_rec.get("plan_note"):
                    ws_cell(row=r_idx, column=plan_note_col_idx, value=plan_rec["plan_note"])
        if pre_resign_col_idx:
            leave_txt = str(person.get("leave_info") or "")
            ws_cell(row=r_idx, column=pre_resign_col_idx, value="是" if "自离" in leave_txt else "否")
        if part_to_full_col_idx:
            chg_txt = str(person.get("change_info") or "")
            ws_cell(row=r_idx, column=part_to_full_col_idx, value="是" if ("兼职转全职" in chg_txt or "兼转全" in chg_txt) else "否")
        if part_to_full_date_col_idx and person.get("change_date"):
            ws_cell(
                row=r_idx,
                column=part_to_full_date_col_idx,
                value=_parse_excel_date(person["change_date"], keep_time=False),
            )
        if abnormal_exit_map and (abnormal_col_idx or exit_remark_col_idx):
            abn_rec = abnormal_exit_map.get(person["rider_id"])
            if abn_rec:
                if abnormal_col_idx:
                    ws_cell(row=r_idx, column=abnormal_col_idx, value=abn_rec.get("abnormal_status", ""))
                if exit_remark_col_idx:
                    ws_cell(row=r_idx, column=exit_remark_col_idx, value=abn_rec.get("exit_remark", ""))
        if lo_work_status_col_idx and person.get("work_status"):
            ws_cell(row=r_idx, column=lo_work_status_col_idx, value=person["work_status"])
        if lo_recruit_col_idx and person.get("recruit_source"):
            ws_cell(row=r_idx, column=lo_recruit_col_idx, value=person["recruit_source"])
        if lo_vacation_col_idx and person.get("vacation_worker"):
            ws_cell(row=r_idx, column=lo_vacation_col_idx, value=person["vacation_worker"])
        if lo_rider_type_col_idx and person.get("employment_type"):
            ws_cell(row=r_idx, column=lo_rider_type_col_idx, value=person["employment_type"])
        if lo_flow_col_idx:
            flow_tags = [t for t in (person.get("leave_info"), person.get("change_info")) if t]
            if flow_tags:
                ws_cell(row=r_idx, column=lo_flow_col_idx, value=" / ".join(flow_tags))
        if payment_binding_map and (pb_fs_col_idx or pb_pf_col_idx or pb_st_col_idx or pb_id_col_idx or pb_ph_col_idx):
            pb_rec = payment_binding_map.get(person["rider_id"])
            if pb_rec:
                if pb_fs_col_idx and pb_rec.get("fengshen_bind"):
                    ws_cell(row=r_idx, column=pb_fs_col_idx, value=pb_rec["fengshen_bind"])
                if pb_pf_col_idx and pb_rec.get("platform_bind"):
                    ws_cell(row=r_idx, column=pb_pf_col_idx, value=pb_rec["platform_bind"])
                if pb_st_col_idx and pb_rec.get("bind_status"):
                    ws_cell(row=r_idx, column=pb_st_col_idx, value=pb_rec["bind_status"])
                if pb_id_col_idx and pb_rec.get("payee_idcard"):
                    ws_cell(row=r_idx, column=pb_id_col_idx, value=pb_rec["payee_idcard"])
                if pb_ph_col_idx and pb_rec.get("payee_phone"):
                    ws_cell(row=r_idx, column=pb_ph_col_idx, value=pb_rec["payee_phone"])
        r_str = str(r_idx)
        for col_idx, f_parts, is_arr, col_l in compiled_formulas:
            translated = r_str.join(f_parts)
            ws_cell(
                row=r_idx,
                column=col_idx,
                value=ArrayFormula(ref=f"{col_l}{r_str}", text=translated) if is_arr else translated,
            )

    return len(roster)


def _update_month_anchor_cells(wb, month: str) -> int:
    """Update month-start / month-end date anchor cells in row 1 (and 分析!A1 title) to match target YYYY-MM.
    Never touches column header names so Excel MATCH(..., $1:$1, 0) lookups remain 100% intact.
    """
    m = re.match(r"^(\d{4})[-/](\d{1,2})$", str(month or "").strip())
    if not m:
        return 0
    year, mon = int(m.group(1)), int(m.group(2))
    if not (2020 <= year <= 2035 and 1 <= mon <= 12):
        return 0
    last_day = calendar.monthrange(year, mon)[1]
    prev_mon = 12 if mon == 1 else mon - 1
    next_mon = 1 if mon == 12 else mon + 1
    target_start = dt.date(year, mon, 1)
    target_end = dt.date(year, mon, last_day)
    excel_epoch = dt.date(1899, 12, 30)
    updated = 0

    for sn in wb.sheetnames:
        ws = wb[sn]
        is_analysis = "分析" in sn
        is_rule = any(k in sn for k in ("阶梯", "签字"))
        max_c = min(ws.max_column, 120)
        for c_idx in range(1, max_c + 1):
            cell = ws.cell(row=1, column=c_idx)
            val = cell.value
            if isinstance(val, dt.datetime) and 2020 <= val.year <= 2035:
                if val.day == 1:
                    new_v = dt.datetime(year, mon, 1)
                    if new_v != val:
                        cell.value = new_v
                        updated += 1
                elif val.day >= 28:
                    new_v = dt.datetime(year, mon, last_day)
                    if new_v != val:
                        cell.value = new_v
                        updated += 1
            elif isinstance(val, dt.date) and 2020 <= val.year <= 2035:
                if val.day == 1:
                    if target_start != val:
                        cell.value = target_start
                        updated += 1
                elif val.day >= 28:
                    if target_end != val:
                        cell.value = target_end
                        updated += 1
            elif isinstance(val, int) and not isinstance(val, bool) and 43831 <= val <= 49674:
                d = excel_epoch + dt.timedelta(days=val)
                if d.day == 1:
                    new_serial = (target_start - excel_epoch).days
                    if new_serial != val:
                        cell.value = new_serial
                        updated += 1
                elif d.day >= 28:
                    new_serial = (target_end - excel_epoch).days
                    if new_serial != val:
                        cell.value = new_serial
                        updated += 1
            elif isinstance(val, int) and not isinstance(val, bool) and val in (10, 11) and not is_rule and mon != 11:
                # 同步刷新被第 2 行动态表头公式引用的单格月份整数锚点（如台州 所有扣款!AJ1=11 -> 12）
                col_l = get_column_letter(c_idx)
                ref_pat = re.compile(rf"\$?{col_l}\$?1(?![0-9])")
                row2_uses_anchor = ws.max_row >= 2 and any(
                    isinstance(ws.cell(2, c2).value, str)
                    and ws.cell(2, c2).value.startswith("=")
                    and "月" in ws.cell(2, c2).value
                    and ref_pat.search(ws.cell(2, c2).value)
                    for c2 in range(1, max_c + 1)
                )
                if row2_uses_anchor:
                    new_m = mon if val == 11 else prev_mon
                    if new_m != val:
                        cell.value = new_m
                        updated += 1
            elif is_analysis and c_idx == 1 and isinstance(val, str) and not val.startswith("="):
                new_title = re.sub(r"202\d年\d{1,2}月", f"{year}年{mon}月", val)
                if new_title != val:
                    cell.value = new_title
                    updated += 1
            elif isinstance(val, str) and val.startswith("=") and "有效出勤天" in val and not is_rule:
                # 上海/东莞/宁波等缺底表时不再依赖 MAX/MIN(有效出勤天!A:A)，改为后台按目标月动态填入精确月初/月末日期
                compact_f = re.sub(r"\s+", "", val).upper()
                if compact_f in ("=MAX(有效出勤天!A:A)", "=MAX(有效出勤天!$A:$A)"):
                    cell.value = target_end
                    updated += 1
                elif compact_f in (
                    "=MIN(有效出勤天!A:A)",
                    "=MIN(有效出勤天!$A:$A)",
                    "=EDATE(MAX(有效出勤天!A:A)+1,-1)",
                    "=EDATE(MAX(有效出勤天!$A:$A)+1,-1)",
                ):
                    cell.value = target_start
                    updated += 1

        # 全工作簿 R1/R2 跨月表头同步刷新（单遍映射：10月 -> 上月、11月 -> 当月、12月 -> 次月），
        # 所有工作表同步替换，确保跨表 MATCH(..., $1:$1, 0) / MATCH(..., $2:$2, 0) 100% 保持精确匹配
        if not is_rule and mon != 11:
            for r_hdr in (1, 2):
                if r_hdr > ws.max_row:
                    continue
                for c_idx in range(1, max_c + 1):
                    cell = ws.cell(row=r_hdr, column=c_idx)
                    val = cell.value
                    if not isinstance(val, str) or not val or val.startswith("="):
                        continue
                    new_val = re.sub(r"202\d年\d{1,2}月", f"{year}年{mon}月", val)
                    new_val = re.sub(
                        r"(?<![\d年])(10|11|12)月",
                        lambda m_h: (
                            f"{mon}月"
                            if m_h.group(1) == "11"
                            else (f"{prev_mon}月" if m_h.group(1) == "10" else f"{next_mon}月")
                        ),
                        new_val,
                    )
                    if new_val != val:
                        cell.value = new_val
                        updated += 1

    # P1-5: 跨月自动重命名含 10月/11月 的子表名（如 11月内推奖励 -> 12月内推奖励、10月超发扣回 -> 11月超发扣回）
    # 并复用 rewrite_formula_sheet_refs 同步重写全工作簿跨表引用
    if mon != 11:
        month_rename_map: dict[str, str] = {}
        for sn in list(wb.sheetnames):
            if any(k in sn for k in ("阶梯", "签字")):
                continue
            new_sn = re.sub(
                r"(?<![\d年])(10|11)月",
                lambda m_h: f"{mon}月" if m_h.group(1) == "11" else f"{prev_mon}月",
                sn,
            )
            if new_sn != sn:
                month_rename_map[sn] = new_sn
        if month_rename_map:
            # 先过临时名防止 10月/11月 互撞（例如目标月为 10 月时）
            tmp_map: dict[str, str] = {}
            for idx_r, (old_sn, new_sn) in enumerate(month_rename_map.items()):
                tmp_sn = f"__mren_{idx_r}_{old_sn}"[:31]
                wb[old_sn].title = tmp_sn
                tmp_map[tmp_sn] = new_sn
            for tmp_sn, new_sn in tmp_map.items():
                if new_sn not in wb.sheetnames:
                    wb[tmp_sn].title = new_sn
                    updated += 1
            _pure_data_prefixes = (
                "风神骑手账单", "骑手支付绑定", "骑手详情", "有效出勤天",
                "问题单", "违规索赔", "骑手考勤", "全城送订单", "配送单", "考核配送明细", "线上内推",
            )
            for sn in wb.sheetnames:
                if any(sn == p or sn.startswith(p) for p in _pure_data_prefixes):
                    continue
                ws = wb[sn]
                for row in ws.iter_rows():
                    for cell in row:
                        val = cell.value
                        if isinstance(val, ArrayFormula):
                            new_t = rewrite_formula_sheet_refs(val.text, month_rename_map)
                            if new_t != val.text:
                                cell.value = ArrayFormula(val.ref, new_t)
                        elif isinstance(val, str) and val.startswith("="):
                            new_t = rewrite_formula_sheet_refs(val, month_rename_map)
                            if new_t != val:
                                cell.value = new_t
    return updated


def _display_width(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, ArrayFormula):
        return 12.0
    if isinstance(value, dt.datetime):
        return 18.5 if (value.hour or value.minute or value.second) else 11.5
    if isinstance(value, dt.date):
        return 11.5
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return 0.0
        txt = f"{value:,.2f}" if isinstance(value, float) else str(value)
        return max(len(txt) * 1.08, 8.0)
    text = str(value).strip()
    if not text:
        return 0.0
    if text.startswith("="):
        return 12.0
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return 0.0
    return max(sum(1.95 if ord(ch) > 127 else 1.05 for ch in ln) for ln in lines)


def _has_any_border(border: Border | None) -> bool:
    if border is None:
        return False
    return any(
        getattr(side, "style", None) is not None
        for side in (border.left, border.right, border.top, border.bottom)
    )


def _apply_nondestructive_layout_hygiene(wb, sheet_specs: list[SheetSpec]) -> None:
    """Delegate unified layout, font, header beautification, wrap-text audit, and freeze panes."""
    unify_fulltime_workbook_styles(wb, sheet_specs)


def run_fulltime_calculation(
    *,
    city: str,
    month: str,
    template_path: str | Path,
    source_files: dict[str, list[Path]],
    output_dir: str | Path,
    exclude_separation: bool = True,
    salary_plan_map: dict[str, dict[str, Any]] | None = None,
    date_suffix: str | None = None,
    roster_export_path: str | Path | None = None,
    log_cb: Callable[[str, str], None] | None = None,
    progress_cb: Callable[[float, str], None] | None = None,
) -> dict[str, Any]:
    """Execute full-time payroll workbook generation end-to-end."""
    def log(msg: str, level: str = "INFO") -> None:
        if log_cb:
            log_cb(msg, level)

    def progress(pct: float, msg: str) -> None:
        if progress_cb:
            progress_cb(pct, msg)

    spec: FulltimeTemplateSpec = inspect_fulltime_template(template_path, city=city)
    progress(0.1, f"已解析全职模板（{spec.sheet_count} 个工作表）")
    log(f"开始全职核算：{city} / {month}，模板={Path(template_path).name}")

    frames = _load_source_frames(source_files)
    # 统一站点名全角/半角括号（如韶关 麻豆人-大润发韶关店（淘鲜达店配）-> (淘鲜达店配)），确保跨表 XLOOKUP/SUMIFS 一致
    for k_norm in ("rider_monthly", "delivery_fee", "delivery_waybill", "penalty", "problem", "rider_detail", "rider_detail_next", "attendance_detail"):
        if k_norm in frames and not frames[k_norm].empty:
            frames[k_norm] = _normalize_df_station_parens(frames[k_norm])
    progress(0.25, "数据源加载完成，正在构建全员名单与蓝橙状态索引...")

    bill_df = frames.get("rider_monthly", pd.DataFrame())
    if bill_df.empty:
        raise ValueError("核心「风神账单」未获取到有效数据（0 行），已中止生成（不会输出空表）")
    raw_delivery_df = frames.get("delivery_fee", pd.DataFrame())
    waybill_df = frames.get("delivery_waybill", pd.DataFrame())
    lanorange_status = _build_lanorange_status_map(frames, month=month)

    # 若模板「配送单」底表含距离列（如韶关 订单距离(km)）且有运单数据，则自动按运单号回填距离
    raw_delivery_df, dist_filled = _backfill_delivery_distance_if_needed(raw_delivery_df, waybill_df, spec)
    if dist_filled > 0:
        log(f"配送单距离列已从运单数据回填：{dist_filled} 条")

    # 1. 三亚全城送订单过滤与距离/状态/欺诈单回填
    problem_df = frames.get("problem", pd.DataFrame())
    fraud_df = frames.get("fraud", pd.DataFrame())
    all_city_stats = {"total_delivery": len(raw_delivery_df), "all_city_send_rows": 0, "distance_matched": 0}
    if spec.uses_all_city_send:
        all_city_df, all_city_stats = filter_all_city_send_with_distance(
            raw_delivery_df, waybill_df, problem_df=problem_df, fraud_df=fraud_df
        )
        log(
            f"全城送订单筛选完成：原始配送费 {all_city_stats['total_delivery']} 条 -> "
            f"全城送 {all_city_stats['all_city_send_rows']} 条（运单距离匹配 {all_city_stats['distance_matched']} 条）"
        )
    else:
        all_city_df = pd.DataFrame()

    # 1.5 深圳独有「沃尔玛补贴」子表（从已完成、去重、剔除欺诈单的配送费中筛选门店名称以「沃尔玛」开头的订单）
    has_walmart_sheet = (city == "深圳") and any(s.role == "walmart_subsidy" for s in spec.source_sheets)
    walmart_stats = {
        "total_delivery": len(raw_delivery_df),
        "walmart_rows": 0,
        "fraud_excluded": 0,
        "walmart_stores": 0,
        "walmart_riders": 0,
    }
    if has_walmart_sheet:
        walmart_df, walmart_stats = filter_walmart_subsidy_orders(raw_delivery_df, fraud_df=fraud_df)
        fraud_tip = f"（已剔除欺诈单 {walmart_stats['fraud_excluded']} 条）" if walmart_stats.get("fraud_excluded") else ""
        log(
            f"沃尔玛补贴筛选完成：原始配送费 {walmart_stats['total_delivery']} 条 -> "
            f"沃尔玛完成单 {walmart_stats['walmart_rows']} 条"
            f"（覆盖 {walmart_stats['walmart_stores']} 家门店 / {walmart_stats['walmart_riders']} 名骑手）{fraud_tip}"
        )
    else:
        walmart_df = pd.DataFrame()

    # 1.55 深圳独有「大鹏较场尾南澳商家补贴」（大鹏站全量已完成单写入，供财务后续人工筛选剔除）
    has_dapeng_sheet = (city == "深圳") and any(s.role == "dapeng_merchant_subsidy" for s in spec.source_sheets)
    dapeng_stats = {
        "total_delivery": len(raw_delivery_df),
        "dapeng_rows": 0,
        "fraud_excluded": 0,
        "dapeng_riders": 0,
    }
    if has_dapeng_sheet:
        dapeng_df, dapeng_stats = filter_dapeng_merchant_subsidy_orders(raw_delivery_df, fraud_df=fraud_df)
        dp_fraud_tip = f"（已剔除欺诈单 {dapeng_stats['fraud_excluded']} 条）" if dapeng_stats.get("fraud_excluded") else ""
        log(
            f"大鹏较场尾南澳商家补贴筛选完成：大鹏站完成单 {dapeng_stats['dapeng_rows']} 条"
            f"（涉及 {dapeng_stats['dapeng_riders']} 名骑手，待人工筛选剔除）{dp_fraud_tip}"
        )
    else:
        dapeng_df = pd.DataFrame()

    # 1.56 东莞独有「大润发奖励」与天津独有「距离补贴（线下）」
    has_dg_rtmart = any(s.role == "dongguan_rtmart_reward" for s in spec.source_sheets)
    dg_rtmart_stats = {"total_delivery": len(raw_delivery_df), "rtmart_rows": 0, "distance_ge4_rows": 0, "fraud_excluded": 0}
    if has_dg_rtmart:
        dg_rtmart_df, dg_rtmart_stats = filter_dongguan_rtmart_reward_orders(raw_delivery_df, fraud_df=fraud_df)
        log(
            f"东莞大润发奖励筛选完成：大润发完成单 {dg_rtmart_stats['rtmart_rows']} 条"
            f"（其中距离≥4km {dg_rtmart_stats['distance_ge4_rows']} 条）"
        )
    else:
        dg_rtmart_df = pd.DataFrame()

    has_tj_dist_sub = any(s.role == "tianjin_distance_subsidy" for s in spec.source_sheets)
    tj_dist_stats: dict[str, Any] = {"subsidy_rows": 0, "subsidy_wb_set": set()}
    if has_tj_dist_sub:
        tj_dist_df, tj_dist_stats = filter_tianjin_distance_subsidy_orders(raw_delivery_df, fraud_df=fraud_df)
        log(f"天津距离补贴（线下）筛选完成：距离≥5km 非大润发订单 {tj_dist_stats['subsidy_rows']} 条（固定 2 元/单）")
    else:
        tj_dist_df = pd.DataFrame()

    # 1.57 宁波独有 7 品牌外单单量统计（写入「基本提成」对应品牌列，支撑「外单奖励明细」自动核算）
    ningbo_brand_orders: dict[str, Any] | None = None
    if city == "宁波" and not raw_delivery_df.empty:
        ningbo_brand_orders = compute_ningbo_brand_orders(raw_delivery_df, fraud_df=fraud_df)
        brand_summary = "、".join(
            f"{b} {c}" for b, c in (ningbo_brand_orders.get("totals") or {}).items() if c > 0
        )
        if brand_summary:
            log(f"宁波品牌外单聚合完成：{brand_summary}")

    # 1.6 天津「大润发有效出勤」与上海/广州「取送分离差价」
    has_rtmart_att = any(s.role == "rtmart_attendance" for s in spec.source_sheets)
    if has_rtmart_att:
        rtmart_att_df = filter_rtmart_attendance_rows(frames.get("rider_detail", pd.DataFrame()))
        log(f"大润发有效出勤筛选完成：共 {len(rtmart_att_df)} 条大润发日出勤记录")
    else:
        rtmart_att_df = pd.DataFrame()

    has_sep_diff = any(s.role == "separation_price_diff" for s in spec.source_sheets)
    if has_sep_diff:
        sep_diff_df = build_separation_price_diff_table(raw_delivery_df)
        log(f"取送分离差价基准表聚合完成：共 {len(sep_diff_df)} 条（团队×订单标签）")
    else:
        sep_diff_df = pd.DataFrame()

    # 1.65 东莞独有「骑手详情统计」（从当月骑手详情聚合好评数、好评率与区间汇总）
    has_dg_rider_stats = any(s.role == "dongguan_rider_stats" for s in spec.source_sheets)
    if has_dg_rider_stats:
        dg_rider_stats_df = build_dongguan_rider_stats_table(frames.get("rider_detail", pd.DataFrame()), month=month)
        log(f"东莞骑手详情统计聚合完成：共 {len(dg_rider_stats_df)} 条骑手区间汇总记录")
    else:
        dg_rider_stats_df = pd.DataFrame()

    # 1.66 全 11 城通用「兼职已发」自动联动本系统兼职成品表
    has_parttime_paid = any(s.role == "parttime_paid" for s in spec.source_sheets)
    parttime_paid_stats = {"batches": 0, "rows": 0}
    if has_parttime_paid:
        parttime_paid_df, parttime_paid_stats = load_parttime_paid_dataframe(
            Path(__file__).resolve().parent.parent, city=city, month=month
        )
        if parttime_paid_stats["rows"] > 0:
            log(
                f"兼职已发自动联动完成：已汇总 {parttime_paid_stats['batches']} 个兼职成品批次，"
                f"共 {parttime_paid_stats['rows']} 条兼职已发记录"
            )
        else:
            log("未发现本系统同城同月已完成的兼职成品批次，「兼职已发」子表暂留空")
    else:
        parttime_paid_df = pd.DataFrame()

    # 2. 全员名单（风神账单 + 全量配送费并集，排除风神账单总单量为 0 骑手）
    roster, roster_stats = build_full_staff_roster(
        bill_df, raw_delivery_df, lanorange_status, exclude_separation=exclude_separation
    )
    if not roster:
        raise ValueError("筛选后的全员花名册为 0 人（可能风神账单总单量均为 0 或未获取到数据），已中止生成")
    log(
        f"全员名单构建完成：{roster_stats['roster_rows']} 条（去重 {roster_stats['unique_riders']} 人，"
        f"已排除风神账单总单量为0的骑手 {roster_stats['excluded_zero_bill_riders']} 人"
        + (f"，跨站0单空记录 {roster_stats['excluded_zero_station_rows']} 条" if roster_stats.get("excluded_zero_station_rows") else "")
        + "）"
    )
    progress(0.45, f"全员名单就绪（{roster_stats['unique_riders']} 人），正在执行跨站出勤合并...")

    # 3. 跨站骑手每日有效在线时长、有效完成单合并至主站点，并筛选骑手出勤明细
    raw_detail_curr = _coerce_source_dataframe_types("rider_detail_curr", frames.get("rider_detail", pd.DataFrame()))
    merged_detail_curr, att_stats = merge_cross_station_attendance(raw_detail_curr, bill_df, raw_delivery_df)
    if att_stats["merged_cross_days"] > 0:
        log(
            f"跨站出勤合并完成：涉及 {att_stats['cross_riders']} 名跨站骑手，"
            f"共合并 {att_stats['merged_cross_days']} 条跨站日记录至主站点"
        )

    raw_att_detail = frames.get("attendance_detail", pd.DataFrame())
    filtered_att_detail, raw_att_rows = _filter_attendance_detail(raw_att_detail)
    if raw_att_rows > len(filtered_att_detail):
        log(f"骑手出勤已按「全天 + 排班 + 达成」筛选：{raw_att_rows} 行 -> {len(filtered_att_detail)} 行")

    # 构建团队名称 -> 团队ID 映射（供 韶关/其他城市 汇总表填充非公式 团队ID 列）
    team_id_map: dict[str, Any] = {}
    for df_src, t_cands, tid_cands in (
        (bill_df, ("骑手所属站点名称", "团队名称", "所属站点"), ("骑手所属站点ID", "团队ID", "站点ID")),
        (merged_detail_curr, ("团队名称", "站点名称", "所属站点"), ("团队ID", "站点ID")),
    ):
        if df_src is None or df_src.empty:
            continue
        c_list = [str(c) for c in df_src.columns]
        tc = _find_col(c_list, t_cands)
        idc = _find_col(c_list, tid_cands)
        if tc and idc:
            for _, r in df_src[[tc, idc]].dropna().drop_duplicates().iterrows():
                tn = _clean_text(r[tc])
                tv = _norm_rider_id(r[idc])
                if tn and tv and tn not in team_id_map:
                    team_id_map[tn] = int(tv) if tv.isdigit() and len(tv) <= 14 else tv

    # 3.5 从配送单聚合「有效完成单 / 完成单-不准时」与「安全基金出勤天」（兼职同口径，含欺诈单剔除）
    delivery_metrics = compute_delivery_metrics(raw_delivery_df, problem_df, fraud_df=fraud_df)
    if delivery_metrics["has_data"]:
        fraud_note = f"（已剔除欺诈单 {delivery_metrics['fraud_excluded']} 单）" if delivery_metrics.get("fraud_excluded") else ""
        log(
            f"配送单指标聚合完成：有效完成单 {delivery_metrics['valid_rows']} 单、"
            f"完成单-不准时 {delivery_metrics['late_rows']} 单{fraud_note}、"
            f"覆盖 {len(delivery_metrics['attendance_by_team_rider'])} 名骑手主站出勤天"
        )
    else:
        log(
            "未提供「配送费」数据，「基本提成」有效完成单/完成单-不准时 与「安全基金」出勤天列将留空（补齐配送费后自动回填）",
            "WARNING",
        )

    # 3.6 N-3 活跃异常三态判定与蓝橙离职流程备注（离职报备/骑手离职/批量离职）
    abnormal_info = compute_abnormal_and_exit_remarks(roster, frames, month=month)
    abn_counts = abnormal_info["counts"]
    log(
        f"活跃异常与蓝橙离职核验完成（最新有单日 N={abnormal_info['latest_date_n'] or '无'}）："
        f"正常 {abn_counts['normal']} 人、异常-有离职流程 {abn_counts['abnormal_with_exit']} 人、"
        f"异常-无离职流程(重点预警) {abn_counts['abnormal_no_exit']} 人、含离职备注 {abn_counts['with_remark']} 人"
    )

    # 3.7 考核配送明细轻量化子集（如韶关「考核配送明细」仅保留距离 >4km 或 <=1km 的考核订单）
    delivery_sheet_df = raw_delivery_df
    deliv_sheet_spec = next((s for s in spec.source_sheets if s.role == "delivery_fee"), None)
    if deliv_sheet_spec is not None and deliv_sheet_spec.name == "考核配送明细" and not raw_delivery_df.empty:
        dist_col = next((c for c in raw_delivery_df.columns if "距离" in str(c)), None)
        if dist_col:
            dist_num = pd.to_numeric(raw_delivery_df[dist_col], errors="coerce")
            sub_mask = (dist_num > 4.0) | ((dist_num > 0.0) & (dist_num <= 1.0))
            delivery_sheet_df = raw_delivery_df.loc[sub_mask].copy()
            log(f"「考核配送明细」按距离考核条件(>4km 或 <=1km)轻量化筛选：{len(raw_delivery_df)} -> {len(delivery_sheet_df)} 行")
    elif (
        deliv_sheet_spec is not None
        and any("是否申请距离补贴" in str(h) for h in deliv_sheet_spec.headers)
        and not raw_delivery_df.empty
    ):
        wb_col = _find_col([str(c) for c in raw_delivery_df.columns], ("运单号", "运单id", "配送单号"), ("运单号", "运单id"))
        sub_wbs = tj_dist_stats.get("subsidy_wb_set") or set()
        delivery_sheet_df = raw_delivery_df.copy()
        if wb_col and sub_wbs:
            delivery_sheet_df["是否申请距离补贴"] = [
                "是" if (c_w := _clean_order_no(v)) and re.sub(r"\.0+$", "", str(c_w)) in sub_wbs else "否"
                for v in delivery_sheet_df[wb_col].tolist()
            ]
        else:
            delivery_sheet_df["是否申请距离补贴"] = "否"

    # 4. 类型规整并填充模板工作簿（ID 整型化、时长小数小时化、日期 Excel Date 化、金额数值化）
    wb = openpyxl.load_workbook(template_path)
    updated_anchors = _update_month_anchor_cells(wb, month)
    if updated_anchors > 0:
        log(f"已自动更新跨月日期锚点/分析标题：{updated_anchors} 处（目标月份 {month}）")
    needed_source_roles = {s.role for s in spec.source_sheets if s.name in wb.sheetnames}
    raw_role_map: dict[str, pd.DataFrame] = {
        "rider_monthly": bill_df,
        "delivery_fee": delivery_sheet_df,
        "all_city_send_orders": all_city_df,
        "walmart_subsidy": walmart_df,
        "dapeng_merchant_subsidy": dapeng_df,
        "dongguan_rtmart_reward": dg_rtmart_df,
        "tianjin_distance_subsidy": tj_dist_df,
        "separation_price_diff": sep_diff_df,
        "penalty": frames.get("penalty", pd.DataFrame()),
        "problem": problem_df,
        "rider_detail_curr": merged_detail_curr,
        "rtmart_attendance": rtmart_att_df,
        "newcomer_rider_detail": frames.get("rider_detail", pd.DataFrame()),
        "dongguan_rider_stats": dg_rider_stats_df,
        "rider_detail_next": frames.get("rider_detail_next", pd.DataFrame()),
        "attendance_detail": filtered_att_detail,
        "payment_binding": frames.get("payment_binding", pd.DataFrame()),
        "invitation_records": _normalize_invitation_dataframe(frames.get("invitation_records", pd.DataFrame())),
        "parttime_paid": parttime_paid_df,
        "material_rental": frames.get("material_rental", pd.DataFrame()),
    }
    role_data: dict[str, pd.DataFrame] = {}
    for role_key in needed_source_roles:
        if role_key == "rider_detail_curr":
            role_data[role_key] = merged_detail_curr
        else:
            role_data[role_key] = _coerce_source_dataframe_types(role_key, raw_role_map.get(role_key, pd.DataFrame()))

    out_folder = Path(output_dir)
    out_folder.mkdir(parents=True, exist_ok=True)
    fast_writer = FulltimeFastSheetWriter(scratch_root=out_folder / ".fast_ws_tmp")
    written_counts: dict[str, int] = {}
    try:
        for s_spec in spec.source_sheets:
            if s_spec.name not in wb.sheetnames:
                continue
            df_to_write = role_data.get(s_spec.role, pd.DataFrame())
            cnt = _write_dataframe_to_sheet(wb[s_spec.name], s_spec, df_to_write, fast_writer=fast_writer)
            written_counts[s_spec.name] = cnt

        filled_non_zero = sum(1 for v in written_counts.values() if v > 0)
        total_src_rows = sum(written_counts.values())
        log(f"业务底表填充完成：共 {len(written_counts)} 张（有效数据 {filled_non_zero} 张，合计 {total_src_rows:,} 行，公式列完整保留）")

        payment_binding_map = build_payment_binding_map(frames.get("payment_binding", pd.DataFrame()))
        progress(0.75, "底表填充完成，正在填充汇总骨架并延展内置公式...")
        for s_spec in spec.summary_sheets:
            if s_spec.name not in wb.sheetnames:
                continue
            cnt = _write_summary_roster_to_sheet(
                wb[s_spec.name],
                s_spec,
                roster,
                city=city,
                team_id_map=team_id_map,
                delivery_metrics=delivery_metrics,
                salary_plan_map=salary_plan_map,
                abnormal_exit_map=abnormal_info["by_rid"],
                brand_orders_map=ningbo_brand_orders,
                payment_binding_map=payment_binding_map,
            )
            written_counts[s_spec.name] = cnt

        # 动态展开「分析」表站点明细与基础单价（U 列），并同步汇总区间
        analysis_teams = list(dict.fromkeys(p["team"] for p in roster if p.get("team")))
        if analysis_teams:
            an_info = build_or_sync_analysis_sheet(
                wb,
                city,
                month=month,
                teams=analysis_teams,
                base_unit_prices=delivery_metrics.get("base_unit_price_by_team") or {},
            )
            log(f"「分析」表已按当月站点动态展开：{an_info['teams']} 个站点（汇总行第 {an_info['total_row']} 行）")

        # 统一微软雅黑 10pt、居中对齐、非核心6表第1行 #F8CBAD 美化、排查自动换行、自适应列宽与冻结窗格
        manual_sheet_specs = [
            SheetSpec(name=sn, kind="manual", role="", header_row=1, data_start_row=2, headers=[])
            for sn in spec.manual_sheets
            if sn in wb.sheetnames and not any(k in sn for k in ("阶梯", "分析", "签字"))
        ]
        _apply_nondestructive_layout_hygiene(wb, [*spec.source_sheets, *spec.summary_sheets, *manual_sheet_specs])

        month_short = month.split("-")[-1].lstrip("0") if "-" in month else month
        stamp = date_suffix or dt.datetime.now().strftime("%m%d")
        # 3 张实时更新底表自动追加当日 MMDD 后缀并同步重写全工作簿公式引用
        renamed_live = apply_live_sheet_date_suffix(wb, stamp)
        if renamed_live:
            # 同步更新 fast_writer 中暂存的大表键名（若恰好命中）
            for old_n, new_n in renamed_live.items():
                if old_n in fast_writer._staged:
                    fast_writer._staged[new_n] = fast_writer._staged.pop(old_n)
            log(f"实时更新底表已同步追加日期后缀 {stamp}：{', '.join(f'{k}→{v}' for k, v in renamed_live.items())}")

        out_name = f"{month_short}月{city}全职骑手配送所得表{stamp}.xlsx"
        out_path = out_folder / out_name

        # 主工资表保存与 5 表发薪名单导出相互独立，双线程并行落盘压缩尾部等待
        roster_export_summary: dict[str, Any] | None = None
        roster_export_err: Exception | None = None
        roster_thread: Any = None
        if roster_export_path:
            import threading as _threading

            def _run_roster_export() -> None:
                nonlocal roster_export_summary, roster_export_err
                try:
                    from fulltime_roster_export import export_fulltime_roster_workbook
                    roster_export_summary = export_fulltime_roster_workbook(
                        city=city,
                        month=month,
                        roster=roster,
                        frames=frames,
                        abnormal_info=abnormal_info,
                        out_path=Path(roster_export_path),
                        existing_plan_map=salary_plan_map,
                    )
                except Exception as exc:
                    roster_export_err = exc

            roster_thread = _threading.Thread(target=_run_roster_export, name="ft-roster-export", daemon=True)
            roster_thread.start()

        try:
            fast_writer.save_workbook(wb, out_path, progress_cb=progress)
            wb.close()
        finally:
            if roster_thread is not None:
                roster_thread.join()
    finally:
        fast_writer.cleanup()

    if roster_export_path:
        if roster_export_err is not None:
            log(f"生成发薪名单失败（不影响主工资表）：{roster_export_err}", "WARN")
        elif roster_export_summary is not None:
            log(f"已同步生成 5 表发薪名单：{Path(roster_export_path).name}（{roster_export_summary.get('roster_rows', 0)} 行）")

    bill_orders_map, _ = _compute_fengshen_bill_orders(frames.get("rider_monthly", pd.DataFrame()))
    active_rids = {p["rider_id"] for p in roster if p.get("rider_id")}
    bill_total_orders = int(round(sum(bill_orders_map.get(rid, 0.0) for rid in active_rids))) if bill_orders_map else 0

    progress(1.0, f"全职工资表已生成：{out_name}")
    log(f"工资表已生成：{out_name}（正在等待核算数据源归档完成后统一释放）", "INFO")

    return {
        "out_file": str(out_path),
        "filename": out_name,
        "roster_export": roster_export_summary,
        "stats": {
            "riders": roster_stats["unique_riders"],
            "roster_rows": roster_stats["roster_rows"],
            "bill_total_orders": bill_total_orders,
            "excluded_zero_bill_riders": roster_stats["excluded_zero_bill_riders"],
            "excluded_zero_station_rows": roster_stats.get("excluded_zero_station_rows", 0),
            "raw_attendance_rows": raw_att_rows,
            "filtered_attendance_rows": len(filtered_att_detail),
            "cross_riders": att_stats["cross_riders"],
            "merged_cross_days": att_stats["merged_cross_days"],
            "orders": all_city_stats["all_city_send_rows"] if spec.uses_all_city_send else len(raw_delivery_df),
            "delivery_valid_orders": delivery_metrics["valid_rows"],
            "delivery_late_orders": delivery_metrics["late_rows"],
            "delivery_attendance_riders": len(delivery_metrics["attendance_by_team_rider"]),
            "updated_month_anchors": updated_anchors,
            "distance_matched": all_city_stats["distance_matched"],
            "abnormal_latest_date_n": abnormal_info["latest_date_n"],
            "abnormal_counts": abnormal_info["counts"],
            "written_sheets": written_counts,
            **(
                {
                    "walmart_subsidy_rows": walmart_stats["walmart_rows"],
                    "walmart_subsidy_fraud_excluded": walmart_stats["fraud_excluded"],
                    "walmart_subsidy_stores": walmart_stats["walmart_stores"],
                    "walmart_subsidy_riders": walmart_stats["walmart_riders"],
                }
                if has_walmart_sheet
                else {}
            ),
            **(
                {
                    "dapeng_subsidy_rows": dapeng_stats["dapeng_rows"],
                    "dapeng_subsidy_fraud_excluded": dapeng_stats["fraud_excluded"],
                    "dapeng_subsidy_riders": dapeng_stats["dapeng_riders"],
                }
                if has_dapeng_sheet
                else {}
            ),
            **(
                {
                    "ningbo_brand_totals": dict(ningbo_brand_orders.get("totals") or {}),
                }
                if ningbo_brand_orders is not None
                else {}
            ),
            **(
                {
                    "dongguan_rtmart_rows": dg_rtmart_stats["rtmart_rows"],
                    "dongguan_rtmart_ge4_rows": dg_rtmart_stats["distance_ge4_rows"],
                }
                if has_dg_rtmart
                else {}
            ),
            **(
                {
                    "dongguan_rider_stats_rows": len(dg_rider_stats_df),
                }
                if has_dg_rider_stats
                else {}
            ),
            **(
                {
                    "parttime_paid_rows": parttime_paid_stats["rows"],
                    "parttime_paid_batches": parttime_paid_stats["batches"],
                }
                if has_parttime_paid
                else {}
            ),
            **(
                {
                    "tianjin_distance_subsidy_rows": tj_dist_stats["subsidy_rows"],
                }
                if has_tj_dist_sub
                else {}
            ),
            **(
                {
                    "tianjin_rtmart_att_rows": len(rtmart_att_df),
                }
                if has_rtmart_att
                else {}
            ),
            **(
                {
                    "separation_price_diff_rows": len(sep_diff_df),
                }
                if has_sep_diff
                else {}
            ),
        },
        "spec": spec.to_dict(),
    }


def _fulltime_calc_subprocess_entry(event_q: Any, kwargs: dict[str, Any]) -> None:
    """Subprocess entry point for GIL-isolated full-time payroll calculation."""
    try:
        from payroll_fast_sheets import boost_worker_process_performance
        boost_worker_process_performance()
        src_files = {
            k: [Path(p) for p in paths]
            for k, paths in (kwargs.get("source_files") or {}).items()
        }
        res = run_fulltime_calculation(
            city=kwargs["city"],
            month=kwargs["month"],
            template_path=Path(kwargs["template_path"]),
            source_files=src_files,
            output_dir=Path(kwargs["output_dir"]),
            exclude_separation=bool(kwargs.get("exclude_separation", True)),
            salary_plan_map=kwargs.get("salary_plan_map"),
            roster_export_path=Path(kwargs["roster_export_path"]) if kwargs.get("roster_export_path") else None,
            date_suffix=kwargs.get("date_suffix"),
            log_cb=lambda msg, lvl="INFO": event_q.put(("log", str(msg), str(lvl))),
            progress_cb=lambda pct, msg: event_q.put(("progress", float(pct), str(msg))),
        )
        event_q.put(("result", res))
    except BaseException as exc:
        event_q.put(("error", type(exc).__name__, str(exc)))


def run_fulltime_calculation_isolated(
    *,
    city: str,
    month: str,
    template_path: Path,
    source_files: dict[str, list[Path]],
    output_dir: Path,
    exclude_separation: bool = True,
    salary_plan_map: dict[str, dict[str, Any]] | None = None,
    roster_export_path: Path | None = None,
    date_suffix: str | None = None,
    log_cb: Callable[[str, str], None] | None = None,
    progress_cb: Callable[[float, str], None] | None = None,
    stop_event: Any = None,
) -> dict[str, Any]:
    """Run full-time calculation in a dedicated spawned subprocess to avoid CPython GIL contention
    with the main FastAPI/download server process (measured ~3.3x faster under live server load).
    """
    import multiprocessing
    import queue as py_queue

    ctx = multiprocessing.get_context("spawn")
    event_q = ctx.Queue()
    payload = {
        "city": city,
        "month": month,
        "template_path": str(template_path),
        "source_files": {k: [str(p) for p in paths] for k, paths in source_files.items()},
        "output_dir": str(output_dir),
        "exclude_separation": bool(exclude_separation),
        "salary_plan_map": salary_plan_map,
        "roster_export_path": str(roster_export_path) if roster_export_path else None,
        "date_suffix": date_suffix,
    }
    proc = ctx.Process(
        target=_fulltime_calc_subprocess_entry,
        args=(event_q, payload),
        name=f"ft-calc-{city}",
        daemon=True,
    )
    proc.start()
    result_box: dict[str, Any] | None = None
    error_info: tuple[str, str] | None = None
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                proc.terminate()
                proc.join(timeout=5)
                raise RuntimeError("任务已手动暂停/停止")
            try:
                ev = event_q.get(timeout=0.5)
            except py_queue.Empty:
                if not proc.is_alive():
                    break
                continue
            kind = ev[0]
            if kind == "log":
                if log_cb:
                    log_cb(ev[1], ev[2])
            elif kind == "progress":
                if progress_cb:
                    progress_cb(ev[1], ev[2])
            elif kind == "result":
                result_box = ev[1]
                break
            elif kind == "error":
                error_info = (ev[1], ev[2])
                break
        # Drain any trailing log messages
        while True:
            try:
                ev = event_q.get_nowait()
            except py_queue.Empty:
                break
            if ev[0] == "log" and log_cb:
                log_cb(ev[1], ev[2])
            elif ev[0] == "result" and result_box is None:
                result_box = ev[1]
            elif ev[0] == "error" and error_info is None:
                error_info = (ev[1], ev[2])
        proc.join(timeout=30)
    finally:
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=5)
        try:
            event_q.close()
        except Exception:
            pass

    if error_info is not None:
        exc_type, exc_msg = error_info
        if exc_type == "ValueError":
            raise ValueError(exc_msg)
        raise RuntimeError(exc_msg)
    if result_box is None:
        raise RuntimeError(f"全职核算子进程异常退出（exitcode={proc.exitcode}）")
    return result_box
