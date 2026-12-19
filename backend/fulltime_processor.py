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
# 需要转成整型数字的短 ID 列（确保与模板 SUMIFS/MATCH/XLOOKUP 类型一致）
_INT_ID_HEADERS = frozenset({
    "骑手id", "人员id", "站点id", "团队id", "骑手所属站点id", "邀请人id", "新人id",
    "邀请团队id", "入职团队id",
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


def _norm_header(value: Any) -> str:
    return re.sub(r"[\s\r\n]+", "", str(value or "")).strip().lower()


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


def _read_tabular_file(path: Path) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        try:
            if path.stat().st_size >= 256 * 1024:
                import polars as pl
                pl_df = pl.read_csv(
                    path,
                    encoding="utf8",
                    infer_schema_length=0,
                    truncate_ragged_lines=True,
                )
                return pl_df.to_pandas(use_pyarrow_extension_array=False)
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
                excel = fastexcel.read_excel(str(path))
                if excel.sheet_names:
                    return excel.load_sheet(0, dtypes="string").to_polars().to_pandas(use_pyarrow_extension_array=False)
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
                return excel.load_sheet(names[0], dtypes="string").to_polars().to_pandas(use_pyarrow_extension_array=False)
            for sname in names:
                sheet_label = str(sname).strip()
                if any(k in sheet_label for k in skip_kw):
                    continue
                df = excel.load_sheet(sname, dtypes="string").to_polars().to_pandas(use_pyarrow_extension_array=False)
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
    frames: dict[str, pd.DataFrame] = {}
    for key, paths in source_files.items():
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
        frames[key] = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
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


def _build_lanorange_status_map(frames: dict[str, pd.DataFrame]) -> dict[str, dict[str, str]]:
    """Build rider_id -> {employment_type, work_status, leave_info, change_info} from Lanorange data."""
    status_map: dict[str, dict[str, str]] = {}

    def _entry(rid: str) -> dict[str, str]:
        return status_map.setdefault(rid, {
            "employment_type": "",
            "work_status": "",
            "leave_info": "",
            "change_info": "",
        })

    # 1. 蓝橙骑手档案（新键 lcmdr_archive，兼容旧键 lcmdr_rider_archive）
    arc = frames.get("lcmdr_archive")
    if arc is None or arc.empty:
        arc = frames.get("lcmdr_rider_archive")
    if arc is not None and not arc.empty:
        cols = [str(c) for c in arc.columns]
        rid_col = _find_col(cols, ("骑手ID", "骑手id", "人员ID", "配送员ID"), ("骑手id",))
        type_col = _find_col(cols, ("用工类型", "工作性质", "骑手类型", "兼全职"), ("用工", "性质", "兼全职"))
        stat_col = _find_col(cols, ("在职状态", "人员状态", "状态"), ("在职", "状态"))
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

    # 3. 蓝橙兼全职变更（新键 lcmdr_type_change，兼容旧键 lcmdr_employment_change）
    ec = frames.get("lcmdr_type_change")
    if ec is None or ec.empty:
        ec = frames.get("lcmdr_employment_change")
    if ec is not None and not ec.empty:
        cols = [str(c) for c in ec.columns]
        rid_col = _find_col(cols, ("骑手ID", "骑手id", "人员ID"), ("骑手id",))
        chg_col = _find_col(cols, ("变更类型", "变更后类型", "变更说明", "调整类型"), ("变更", "兼全职"))
        if rid_col:
            for _, row in ec.iterrows():
                rid = _norm_rider_id(row.get(rid_col))
                if not rid:
                    continue
                item = _entry(rid)
                chg = _clean_text(row.get(chg_col)) if chg_col else "兼全职变更"
                if chg:
                    item["change_info"] = chg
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
                    "leave_info": lo.get("leave_info", ""),
                    "change_info": lo.get("change_info", ""),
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
        "attendance_by_team_rider": {},
        "valid_rows": 0,
        "late_rows": 0,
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

    # 提取问题单中的不准时运单号集合
    late_waybills: set[str] = set()
    if problem_df is not None and not problem_df.empty:
        p_cols = [str(c) for c in problem_df.columns]
        p_type = _find_col(p_cols, ("类型", "问题类型"), ("类型",))
        p_wb = _find_col(p_cols, ("运单号", "运单id", "订单号"), ("运单号", "运单id"))
        if p_type and p_wb:
            p_types = problem_df[p_type].tolist()
            p_wbs = problem_df[p_wb].tolist()
            for t_val, w_val in zip(p_types, p_wbs):
                if "不准时" in _clean_text(t_val):
                    clean_w = _clean_order_no(w_val)
                    if clean_w:
                        late_waybills.add(str(clean_w))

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

    seen_wbs: set[str] = set()
    orders_by_tr: dict[tuple[str, str], list[int]] = {}  # (team, rid) -> [valid_cnt, late_cnt]
    team_order_counts: dict[str, dict[str, int]] = {}
    rider_dates: dict[str, set[str]] = {}
    valid_total = 0
    late_total = 0
    fraud_excluded = 0

    for raw_team, raw_rid, raw_wb, raw_date in zip(teams, rids, wbs, dates):
        rid = _norm_rider_id(raw_rid)
        team = _clean_text(raw_team)
        if not rid or not team:
            continue
        wb_no = _clean_order_no(raw_wb) if raw_wb is not None else None
        if wb_no:
            wb_str = str(wb_no)
            if wb_str in seen_wbs:
                continue
            seen_wbs.add(wb_str)
        else:
            wb_str = ""

        # 出勤天数统计包含当日实际跑单日期，欺诈单仅从有效完成单中剔除
        if wb_str and wb_str in fraud_waybills:
            fraud_excluded += 1
            d_str = _clean_text(raw_date)[:10]
            if d_str:
                rider_dates.setdefault(rid, set()).add(d_str)
            continue

        is_late = bool(wb_str and wb_str in late_waybills)
        key = (team, rid)
        pair = orders_by_tr.get(key)
        if pair is None:
            pair = [0, 0]
            orders_by_tr[key] = pair
        if is_late:
            pair[1] += 1
            late_total += 1
        else:
            pair[0] += 1
            valid_total += 1

        st_map = team_order_counts.setdefault(rid, {})
        st_map[team] = st_map.get(team, 0) + 1

        if raw_date is not None:
            parsed_d = _parse_excel_date(raw_date, keep_time=False)
            if isinstance(parsed_d, dt.date):
                d_key = parsed_d.isoformat()
            else:
                d_txt = _clean_text(raw_date)[:10]
                d_key = d_txt if d_txt else ""
            if d_key:
                rider_dates.setdefault(rid, set()).add(d_key)

    attendance_by_tr: dict[tuple[str, str], int] = {}
    for rid, d_set in rider_dates.items():
        st_map = team_order_counts.get(rid)
        if not st_map:
            continue
        main_team = max(st_map.items(), key=lambda kv: (kv[1], kv[0]))[0]
        attendance_by_tr[(main_team, rid)] = len(d_set)

    return {
        "has_data": bool(orders_by_tr),
        "orders_by_team_rider": {k: (v[0], v[1]) for k, v in orders_by_tr.items()},
        "attendance_by_team_rider": attendance_by_tr,
        "valid_rows": valid_total,
        "late_rows": late_total,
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


def _write_dataframe_to_sheet(ws, sheet_spec: SheetSpec, df: pd.DataFrame) -> int:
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


def _write_summary_roster_to_sheet(
    ws,
    sheet_spec: SheetSpec,
    roster: list[dict[str, str]],
    *,
    city: str = "",
    team_id_map: dict[str, Any] | None = None,
    delivery_metrics: dict[str, Any] | None = None,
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
    status_col_idx = _find_idx(lambda h, nh: any(k in h for k in ("离职", "在职状态", "兼全职", "人员状态")))

    # 配送单聚合列（仅针对模板中的非公式空白列自动回填；已有公式列如韶关基本提成 G/H/I 保持不动）
    has_deliv = bool(delivery_metrics and delivery_metrics.get("has_data"))
    orders_map: dict[tuple[str, str], tuple[int, int]] = delivery_metrics.get("orders_by_team_rider", {}) if has_deliv else {}
    att_days_map: dict[tuple[str, str], int] = delivery_metrics.get("attendance_by_team_rider", {}) if has_deliv else {}

    valid_done_col_idx: int | None = None
    late_done_col_idx: int | None = None
    total_done_col_idx: int | None = None
    att_days_col_idx: int | None = None

    if has_deliv and sheet_spec.role == "basic_commission":
        valid_done_col_idx = _find_idx(lambda h, nh: "有效完成单" in nh and "不准时" not in nh)
        late_done_col_idx = _find_idx(lambda h, nh: "完成单" in nh and ("不准时" in nh or "超时" in nh))
        total_done_col_idx = _find_idx(
            lambda h, nh: "总单量" in nh and not any(x in nh for x in ("账单", "线上", "麻豆人", "紫椴"))
        )
    elif has_deliv and sheet_spec.role == "safety_fund":
        att_days_col_idx = _find_idx(lambda h, nh: "出勤天" in nh and "已发" not in nh)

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
        if valid_done_col_idx or late_done_col_idx or total_done_col_idx:
            v_cnt, l_cnt = orders_map.get(tr_key, (0, 0))
            if valid_done_col_idx:
                ws_cell(row=r_idx, column=valid_done_col_idx, value=v_cnt)
            if late_done_col_idx:
                ws_cell(row=r_idx, column=late_done_col_idx, value=l_cnt)
            if total_done_col_idx:
                ws_cell(row=r_idx, column=total_done_col_idx, value=v_cnt + l_cnt)
        if att_days_col_idx:
            ws_cell(row=r_idx, column=att_days_col_idx, value=att_days_map.get(tr_key, 0))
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
    target_start = dt.date(year, mon, 1)
    target_end = dt.date(year, mon, last_day)
    excel_epoch = dt.date(1899, 12, 30)
    updated = 0

    for sn in wb.sheetnames:
        ws = wb[sn]
        is_analysis = "分析" in sn
        max_c = min(ws.max_column, 90)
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
            elif is_analysis and isinstance(val, int) and 43831 <= val <= 49674:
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
            elif is_analysis and c_idx == 1 and isinstance(val, str) and not val.startswith("="):
                new_title = re.sub(r"202\d年\d{1,2}月", f"{year}年{mon}月", val)
                if new_title != val:
                    cell.value = new_title
                    updated += 1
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
    """Non-destructively unify font/size/border anchored on row 1 / header row (preserving original fills,
    tab colors, and number formats), auto-fit column widths accurately (ignoring formula/ArrayFormula strings),
    normalize row heights & vertical alignment, and fix out-of-range freeze panes.
    """
    spec_by_name = {s.name: s for s in sheet_specs}
    thin_side = Side(style="thin", color="D0D7DE")
    default_grid_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    for sn in wb.sheetnames:
        ws = wb[sn]
        if ws.sheet_view:
            ws.sheet_view.topLeftCell = "A1"
        s_spec = spec_by_name.get(sn)
        if not s_spec or s_spec.kind in ("analysis", "rule"):
            # 对分析看板 / 阶梯规则等辅助表，仅温和统一等线字体为微软雅黑（保留大标题字号与全部原布局）
            for r_i in range(1, min(ws.max_row, 50) + 1):
                for c_i in range(1, min(ws.max_column, 60) + 1):
                    cell = ws.cell(r_i, c_i)
                    if isinstance(cell, MergedCell):
                        continue
                    if cell.font and cell.font.name != "微软雅黑":
                        cell.font = Font(
                            name="微软雅黑",
                            size=cell.font.size or 10,
                            bold=cell.font.bold,
                            italic=cell.font.italic,
                            underline=cell.font.underline,
                            strike=cell.font.strike,
                            color=cell.font.color,
                        )
            continue

        hr = s_spec.header_row
        dr = s_spec.data_start_row
        max_col = min(max(ws.max_column, len(s_spec.headers)), 120)
        sample_end = min(ws.max_row, dr + 199)

        # 以表头基准行（第 1 行或 hr 行首个非空单元格）作为本表字体/字号/边框基准
        base_cell = ws.cell(hr, 1)
        for c_i in range(1, min(max_col, 10) + 1):
            cand = ws.cell(hr, c_i)
            if not isinstance(cand, MergedCell) and cand.value is not None:
                base_cell = cand
                break
        base_size = (base_cell.font.size if base_cell.font and base_cell.font.size else 10.0)
        if base_size > 12 or base_size < 9:
            base_size = 10.0
        base_hdr_bold = bool(base_cell.font.bold) if base_cell.font else False
        # 若表头行本身有边框，则全表数据行也统一保持细边框；否则保留原无边框风格但统一字体字号
        hdr_bordered_cnt = sum(
            1 for c_i in range(1, min(max_col, 15) + 1)
            if _has_any_border(ws.cell(hr, c_i).border)
        )
        use_grid_border = hdr_bordered_cnt >= max(2, min(max_col, 15) // 3)
        base_border = base_cell.border if _has_any_border(base_cell.border) else default_grid_border

        # 1. 统一表头区域（1..hr）字体为微软雅黑 + 基准字号 + 垂直居中（保留原底色/文字色）
        first_txt = str(ws.cell(1, 1).value or "").strip()
        has_notice = first_txt.startswith("重要提示") or first_txt.startswith("提示：")
        for r_i in range(1, hr + 1):
            for c_i in range(1, max_col + 1):
                cell = ws.cell(r_i, c_i)
                if isinstance(cell, MergedCell):
                    continue
                is_notice_row = has_notice and r_i < hr
                f = cell.font
                target_bold = bool(f.bold) if f else (base_hdr_bold if r_i == hr else False)
                cell.font = Font(
                    name="微软雅黑",
                    size=(f.size if (is_notice_row and f and f.size) else base_size),
                    bold=target_bold,
                    italic=bool(f.italic) if f else False,
                    underline=f.underline if f else None,
                    strike=bool(f.strike) if f else False,
                    color=f.color if f else None,
                )
                al = cell.alignment
                cell.alignment = Alignment(
                    horizontal=al.horizontal if al else None,
                    vertical="center",
                    wrap_text=al.wrap_text if al else False,
                    shrink_to_fit=al.shrink_to_fit if al else False,
                )
                if use_grid_border and r_i == hr and not _has_any_border(cell.border):
                    cell.border = copy(base_border)

        # 2. 统一首条数据样本行（dr）字体/字号/边框/对齐；仅当样式有变更或后续行未同步时才批量同步
        if ws.max_row >= dr:
            dr_styles: list[Any] = []
            dr_changed = False
            for c_i in range(1, max_col + 1):
                cell = ws.cell(dr, c_i)
                if not isinstance(cell, MergedCell):
                    f = cell.font
                    if not f or f.name != "微软雅黑" or f.size != base_size:
                        cell.font = Font(
                            name="微软雅黑",
                            size=base_size,
                            bold=bool(f.bold) if f else False,
                            italic=bool(f.italic) if f else False,
                            underline=f.underline if f else None,
                            strike=bool(f.strike) if f else False,
                            color=f.color if f else None,
                        )
                        dr_changed = True
                    al = cell.alignment
                    if not al or al.vertical != "center":
                        cell.alignment = Alignment(
                            horizontal=al.horizontal if al else None,
                            vertical="center",
                            wrap_text=al.wrap_text if al else False,
                            shrink_to_fit=al.shrink_to_fit if al else False,
                        )
                        dr_changed = True
                    if use_grid_border and not _has_any_border(cell.border):
                        cell.border = copy(base_border)
                        dr_changed = True
                dr_styles.append(cell._style)

            need_sync = dr_changed or (ws.max_row > dr and ws.cell(dr + 1, 1)._style != dr_styles[0])
            if need_sync:
                ws_cell = ws.cell
                for r_i in range(dr + 1, ws.max_row + 1):
                    for c_i in range(1, max_col + 1):
                        dst = ws_cell(r_i, c_i)
                        if not isinstance(dst, MergedCell):
                            dst._style = copy(dr_styles[c_i - 1])

        # 3. 合理行高（不覆盖公告提示行，完整保留原表多行换行表头的高度，不压缩 33~65pt 的换行行高）
        has_wrapped_hdr = any(
            bool(ws.cell(hr, c_i).alignment and ws.cell(hr, c_i).alignment.wrap_text)
            for c_i in range(1, min(max_col, 40) + 1)
        )
        cur_hr_h = ws.row_dimensions[hr].height
        if not has_notice:
            if has_wrapped_hdr:
                if cur_hr_h is None or cur_hr_h < 30 or cur_hr_h > 75:
                    ws.row_dimensions[hr].height = 34
            elif cur_hr_h is None or cur_hr_h < 24 or cur_hr_h > 65:
                ws.row_dimensions[hr].height = 28
        if ws.max_row >= dr and (ws.row_dimensions[dr].height is None or ws.row_dimensions[dr].height < 18):
            ws.row_dimensions[dr].height = 21

        # 4. 精准自适应列宽（保留原表自动换行表头的紧凑双行宽度，不把换行表头撑成单行）
        long_text_kw = ("团队", "站点", "事件原因", "详情", "备注", "剔除原因", "门店", "方案", "在职时间", "违规原因", "地址")
        id_kw = ("运单", "订单", "账单id", "手机", "身份证", "银行卡")
        for c_i in range(1, max_col + 1):
            col_l = get_column_letter(c_i)
            hdr_cell = ws.cell(hr, c_i)
            hdr_text = str(hdr_cell.value or "").strip()
            hdr_wrapped = bool(hdr_cell.alignment and hdr_cell.alignment.wrap_text)
            raw_hdr_w = _display_width(hdr_text)
            # 若原表表头启用了自动换行且无手动换行符，按 2 行紧凑折行测宽，避免把窄列撑成单行
            if hdr_wrapped and "\n" not in hdr_text and raw_hdr_w > 10.0:
                hdr_w = max(raw_hdr_w / 2.0 + 2.5, 9.0)
            else:
                hdr_w = raw_hdr_w
            hdr_low = hdr_text.lower()
            is_long_col = any(k in hdr_text for k in long_text_kw)
            is_id_col = any(k in hdr_low for k in id_kw)

            sample_ws: list[float] = []
            is_formula_col = False
            for r_i in range(dr, sample_end + 1):
                v = ws.cell(r_i, c_i).value
                if v is None:
                    continue
                if isinstance(v, ArrayFormula) or (isinstance(v, str) and v.startswith("=")):
                    is_formula_col = True
                    break
                w = _display_width(v)
                if w > 0:
                    sample_ws.append(w)

            if is_formula_col:
                if hdr_wrapped:
                    best_w = min(max(hdr_w + 1.8, 9.5), 15.0)
                else:
                    best_w = min(max(hdr_w + 2.8, 11.5), 20.0)
            elif sample_ws:
                sample_ws.sort()
                if is_id_col:
                    data_w = sample_ws[-1]
                    max_cap = 24.0
                elif is_long_col:
                    data_w = sample_ws[min(len(sample_ws) - 1, int(len(sample_ws) * 0.9))]
                    max_cap = 30.0
                else:
                    data_w = sample_ws[min(len(sample_ws) - 1, int(len(sample_ws) * 0.95))]
                    max_cap = 22.0
                min_floor = 9.0 if hdr_wrapped else 10.5
                best_w = min(max(hdr_w + 2.2, data_w + 2.5, min_floor), max_cap)
            else:
                min_floor = 9.5 if hdr_wrapped else 11.5
                best_w = min(max(hdr_w + 2.5, min_floor), 18.0 if hdr_wrapped else 22.0)

            ws.column_dimensions[col_l].width = round(best_w, 1)

        # 修正错位冻结窗格（保持正常冻结不动）
        if s_spec.kind == "summary":
            if s_spec.role in ("bill_adjustment", "delivery_income"):
                ws.freeze_panes = "E3"
            elif s_spec.role == "all_deductions":
                ws.freeze_panes = "D3"
            else:
                ws.freeze_panes = "D2"
        else:
            ws.freeze_panes = f"A{dr}"


def run_fulltime_calculation(
    *,
    city: str,
    month: str,
    template_path: str | Path,
    source_files: dict[str, list[Path]],
    output_dir: str | Path,
    exclude_separation: bool = True,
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
    progress(0.25, "数据源加载完成，正在构建全员名单与蓝橙状态索引...")

    bill_df = frames.get("rider_monthly", pd.DataFrame())
    if bill_df.empty:
        raise ValueError("核心「风神账单」未获取到有效数据（0 行），已中止生成（不会输出空表）")
    raw_delivery_df = frames.get("delivery_fee", pd.DataFrame())
    waybill_df = frames.get("delivery_waybill", pd.DataFrame())
    lanorange_status = _build_lanorange_status_map(frames)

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

    # 4. 类型规整并填充模板工作簿（ID 整型化、时长小数小时化、日期 Excel Date 化、金额数值化）
    wb = openpyxl.load_workbook(template_path)
    updated_anchors = _update_month_anchor_cells(wb, month)
    if updated_anchors > 0:
        log(f"已自动更新跨月日期锚点/分析标题：{updated_anchors} 处（目标月份 {month}）")
    needed_source_roles = {s.role for s in spec.source_sheets if s.name in wb.sheetnames}
    raw_role_map: dict[str, pd.DataFrame] = {
        "rider_monthly": bill_df,
        "delivery_fee": raw_delivery_df,
        "all_city_send_orders": all_city_df,
        "penalty": frames.get("penalty", pd.DataFrame()),
        "problem": problem_df,
        "rider_detail_curr": merged_detail_curr,
        "rider_detail_next": frames.get("rider_detail_next", pd.DataFrame()),
        "attendance_detail": filtered_att_detail,
        "payment_binding": frames.get("payment_binding", pd.DataFrame()),
        "invitation_records": _normalize_invitation_dataframe(frames.get("invitation_records", pd.DataFrame())),
        "material_rental": frames.get("material_rental", pd.DataFrame()),
    }
    role_data: dict[str, pd.DataFrame] = {}
    for role_key in needed_source_roles:
        if role_key == "rider_detail_curr":
            role_data[role_key] = merged_detail_curr
        else:
            role_data[role_key] = _coerce_source_dataframe_types(role_key, raw_role_map.get(role_key, pd.DataFrame()))

    written_counts: dict[str, int] = {}
    for s_spec in spec.source_sheets:
        if s_spec.name not in wb.sheetnames:
            continue
        df_to_write = role_data.get(s_spec.role, pd.DataFrame())
        cnt = _write_dataframe_to_sheet(wb[s_spec.name], s_spec, df_to_write)
        written_counts[s_spec.name] = cnt
        log(f"已填充底表「{s_spec.name}」：{cnt} 行（公式列完整保留）")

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
        )
        written_counts[s_spec.name] = cnt

    # 无损排版收尾：统一微软雅黑/基准字号/边框、按实际写入数据自适应列宽、修正冻结窗格（不动原配色与数字格式）
    manual_sheet_specs = [
        SheetSpec(name=sn, kind="manual", role="", header_row=1, data_start_row=2, headers=[])
        for sn in spec.manual_sheets
        if sn in wb.sheetnames and not any(k in sn for k in ("阶梯", "分析", "签字"))
    ]
    _apply_nondestructive_layout_hygiene(wb, [*spec.source_sheets, *spec.summary_sheets, *manual_sheet_specs])

    out_folder = Path(output_dir)
    out_folder.mkdir(parents=True, exist_ok=True)
    month_short = month.split("-")[-1].lstrip("0") if "-" in month else month
    stamp = dt.datetime.now().strftime("%m%d")
    out_name = f"{month_short}月{city}全职骑手配送所得表{stamp}.xlsx"
    out_path = out_folder / out_name
    wb.save(out_path)
    wb.close()

    progress(1.0, f"全职工资表已生成：{out_name}")
    log(f"全职核算完成，已输出：{out_name}", "SUCCESS")

    return {
        "out_file": str(out_path),
        "filename": out_name,
        "stats": {
            "riders": roster_stats["unique_riders"],
            "roster_rows": roster_stats["roster_rows"],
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
            "written_sheets": written_counts,
        },
        "spec": spec.to_dict(),
    }
