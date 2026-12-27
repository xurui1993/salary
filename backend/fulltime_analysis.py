"""City-level Analysis sheet ('分析') builder & unified full-time workbook layout/styling engine.

Handles:
1. Ensuring `配送所得表` has a `骑手日薪` / `日均` column (adding a fallback formula column
   to the 8 cities that originally lacked it so full-time daily pay distribution AM..AV works uniformly).
2. Creating / normalizing the 51-column `分析` sheet (at index 0) for all 11 full-time city templates,
   with exact per-city column mapping and IFERROR-safe formulas.
3. Dynamically expanding `分析` team rows at runtime (including `U` column base unit price computed
   from non-fraud completed delivery orders) and recalculating the bottom `汇总` row.
4. Enforcing unified workbook layout & styling across all sheets (template-time & runtime):
   - Font: 微软雅黑 10pt everywhere (except `分析` R1 title 24pt red)
   - Alignment: horizontal & vertical center (except hidden policy sheet `泉州签字版2605执行`)
   - Header color preservation: protect `分析`, `配送所得表`, `基本提成`, `所有补贴`, `所有扣款`,
     `安全基金`, `骑手账单调整明细`, and rule sheets (`全职阶梯`, `泉州签字版2605执行`);
     beautify row 1 of all other visible sheets with standard light orange `#F8CBAD` + black text
   - Freeze panes: `B4` on `分析`, `A3` on 2-row summary sheets (`配送所得表`, `所有扣款`, `骑手账单调整明细`),
     `A2` on all other visible sheets
   - Wrap-text & row-height preservation: never modify row heights or `wrap_text` on any sheet
     (strictly preserve finance template row heights and `wrap_text` settings);
     lock wrapped columns to finance template width and apply precision compact auto-fit to non-wrapped columns.
"""
from __future__ import annotations

import calendar
from copy import copy
from dataclasses import dataclass
import datetime as dt
import math
import re
from typing import Any
import unicodedata

import openpyxl
from openpyxl.cell.cell import MergedCell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.formula import ArrayFormula

FONT_NAME = "微软雅黑"
FONT_SIZE = 10
STANDARD_HEADER_FILL_ARGB = "FFF8CBAD"  # RGB(248, 203, 173)
STANDARD_HEADER_FILL = PatternFill(
    fill_type="solid", start_color=STANDARD_HEADER_FILL_ARGB, end_color=STANDARD_HEADER_FILL_ARGB
)

PROTECTED_HEADER_SHEETS = frozenset({
    "分析",
    "分析表",
    "配送所得表",
    "基本提成",
    "所有补贴",
    "所有扣款",
    "安全基金",
    "骑手账单调整明细",
})
RULE_PROTECTED_SHEETS = frozenset({
    "全职阶梯",
    "泉州签字版2605执行",
})
TWO_ROW_SUMMARY_SHEETS = frozenset({
    "配送所得表",
    "所有扣款",
    "骑手账单调整明细",
})
ONE_ROW_SUMMARY_SHEETS = frozenset({
    "基本提成",
    "所有补贴",
    "安全基金",
})

_EXCEL_EPOCH = dt.date(1899, 12, 30)


def _set_freeze_panes(ws, cell_ref: str) -> None:
    """Safely set freeze_panes even if sheet_view.selection was previously cleared, then clear selection."""
    if ws.sheet_view is not None and not ws.sheet_view.selection:
        from openpyxl.worksheet.views import Selection
        ws.sheet_view.selection = [Selection()]
    ws.freeze_panes = cell_ref
    if ws.sheet_view is not None:
        ws.sheet_view.selection = []
_THIN_SIDE = Side(style="thin", color="D0D7DE")
_GRID_BORDER = Border(left=_THIN_SIDE, right=_THIN_SIDE, top=_THIN_SIDE, bottom=_THIN_SIDE)
_AN_BLACK_SIDE = Side(style="thin", color="808080")
_AN_BORDER = Border(left=_AN_BLACK_SIDE, right=_AN_BLACK_SIDE, top=_AN_BLACK_SIDE, bottom=_AN_BLACK_SIDE)


def _clean_str(val: Any) -> str:
    return re.sub(r"[\s\r\n]+", "", str(val or "")).strip()


def _header_match_text(val: Any) -> str:
    """Return normalized header text, handling formula headers like `=MONTH($AK$1)&"月薪资方案"`."""
    s = str(val or "").strip()
    if s.startswith("="):
        m = re.findall(r'"([^"]+)"', s)
        if m:
            return _clean_str("".join(m))
    return _clean_str(s)


def _find_col_letter(ws, header_row: int, predicates: tuple[Any, ...], max_col: int = 100) -> str | None:
    if ws is None or header_row > ws.max_row:
        return None
    row_vals = [ws.cell(header_row, c).value for c in range(1, min(ws.max_column, max_col) + 1)]
    norm_vals = [_header_match_text(v) for v in row_vals]
    for pred in predicates:
        for idx, (raw, nh) in enumerate(zip(row_vals, norm_vals), 1):
            if nh and pred(str(raw or "").strip(), nh):
                return get_column_letter(idx)
    return None


@dataclass
class CityAnalysisCols:
    ds_team: str
    ds_orders: str
    ds_plan: str
    ds_income: str
    ds_subsidies: list[str]
    ds_payable: str
    ds_tool_fee: str | None
    ds_adj: str | None
    ds_remark: str
    ds_paid_flag: str | None
    ds_daily_pay: str | None
    bt_team: str
    bt_plan: str
    bt_comm: str
    att_mode: str  # "effective" | "fengshen"
    att_sheet: str
    att_team: str
    att_val: str
    adj_sheet: str | None
    adj_team: str | None
    adj_before: str | None
    adj_after: str | None


def ensure_daily_pay_column_in_delivery_income(wb) -> str | None:
    """Ensure `配送所得表` has a `骑手日薪` / `日均` column; append one at the right end if missing."""
    if "配送所得表" not in wb.sheetnames:
        return None
    ws = wb["配送所得表"]
    existing = _find_col_letter(
        ws, 2, (lambda r, nh: "骑手日薪" in nh or nh == "日均",), max_col=100
    )
    if existing:
        return existing

    # Find last non-empty header column in row 2
    last_col = 0
    for c in range(1, min(ws.max_column + 5, 100)):
        if ws.cell(2, c).value is not None and str(ws.cell(2, c).value).strip() != "":
            last_col = c
    if last_col < 1:
        return None
    new_col = last_col + 1
    new_col_l = get_column_letter(new_col)

    payable_col = _find_col_letter(ws, 2, (lambda r, nh: nh == "应结费用",), max_col=last_col) or "S"
    team_col = _find_col_letter(ws, 2, (lambda r, nh: nh == "团队名称",), max_col=last_col) or "B"
    rid_col = _find_col_letter(ws, 2, (lambda r, nh: nh in ("骑手id", "人员id"),), max_col=last_col) or "C"

    # Determine attendance source formula for daily pay denominator: 安全基金出勤天 fallback 风神骑手账单有效出勤天
    att_expr_parts: list[str] = []
    if "安全基金" in wb.sheetnames:
        ws_sf = wb["安全基金"]
        sf_team = _find_col_letter(ws_sf, 1, (lambda r, nh: nh == "团队名称",))
        sf_rid = _find_col_letter(ws_sf, 1, (lambda r, nh: nh == "骑手id",))
        sf_att = _find_col_letter(ws_sf, 1, (lambda r, nh: "出勤天" in nh and "已发" not in nh,))
        if sf_team and sf_rid and sf_att:
            att_expr_parts.append(
                f"SUMIFS(安全基金!{sf_att}:{sf_att},安全基金!{sf_rid}:{sf_rid},{rid_col}3,安全基金!{sf_team}:{sf_team},{team_col}3)"
            )
    fs_sheet = next((s for s in wb.sheetnames if s == "风神骑手账单" or re.fullmatch(r"风神骑手账单\d{4}", s)), None)
    if fs_sheet:
        ws_fs = wb[fs_sheet]
        fs_team = _find_col_letter(ws_fs, 1, (lambda r, nh: "站点名称" in nh or nh == "团队名称",))
        fs_rid = _find_col_letter(ws_fs, 1, (lambda r, nh: nh == "骑手id",))
        fs_att = _find_col_letter(ws_fs, 1, (lambda r, nh: "骑手有效出勤天" in nh,))
        if fs_team and fs_rid and fs_att:
            att_expr_parts.append(
                f"SUMIFS({fs_sheet}!{fs_att}:{fs_att},{fs_sheet}!{fs_rid}:{fs_rid},{rid_col}3,{fs_sheet}!{fs_team}:{fs_team},{team_col}3)"
            )

    if len(att_expr_parts) == 2:
        denom = f"IF({att_expr_parts[0]}>0,{att_expr_parts[0]},{att_expr_parts[1]})"
    elif att_expr_parts:
        denom = att_expr_parts[0]
    else:
        denom = "1"

    # Style header & row 3 copying from a clean reference header cell (last_col)
    ref_hdr = ws.cell(2, last_col)
    hdr_cell = ws.cell(2, new_col, value="骑手日薪")
    hdr_cell._style = copy(ref_hdr._style)
    if hdr_cell.alignment:
        hdr_cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=False)

    ref_data = ws.cell(3, last_col) if ws.max_row >= 3 else ref_hdr
    data_cell = ws.cell(
        3,
        new_col,
        value=f"=IFERROR(MAX(0,ROUND({payable_col}3/{denom},2)),0)",
    )
    data_cell._style = copy(ref_data._style)
    data_cell.number_format = "0.00"
    if data_cell.alignment:
        data_cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=False)
    return new_col_l


def resolve_city_analysis_cols(wb) -> CityAnalysisCols:
    """Resolve exact column letters across all 11 cities for the `分析` sheet formulas."""
    ws_ds = wb["配送所得表"]
    ws_bt = wb["基本提成"]

    ds_team = _find_col_letter(ws_ds, 2, (lambda r, nh: nh == "团队名称",)) or "B"
    ds_orders = _find_col_letter(
        ws_ds,
        2,
        (
            lambda r, nh: bool(re.fullmatch(r"\d*月?总单量", nh)),
            lambda r, nh: "总单量" in nh and not any(k in nh for k in ("账单", "线上", "1210", "合计")),
        ),
    ) or "J"
    ds_plan = _find_col_letter(
        ws_ds,
        2,
        (
            lambda r, nh: nh == "薪资方案",
            lambda r, nh: nh.endswith("薪资方案") and "备注" not in nh and "线上" not in nh,
        ),
    ) or "AC"
    ds_income = _find_col_letter(
        ws_ds, 2, (lambda r, nh: nh.endswith("配送所得") and "自离" not in nh,)
    ) or "L"
    ds_payable = _find_col_letter(ws_ds, 2, (lambda r, nh: nh == "应结费用",)) or "S"

    # Subsidy columns strictly between 配送所得 and 应结费用 (excluding 扣款/使用费/非蜂卡/安全基金)
    inc_idx = openpyxl.utils.column_index_from_string(ds_income)
    pay_idx = openpyxl.utils.column_index_from_string(ds_payable)
    ds_subsidies: list[str] = []
    for c in range(inc_idx + 1, pay_idx):
        nh = _header_match_text(ws_ds.cell(2, c).value)
        if not nh:
            continue
        if any(k in nh for k in ("补贴", "出勤奖", "奖励")) or ("距离" in nh and "扣款" in nh):
            ds_subsidies.append(get_column_letter(c))
    if not ds_subsidies:
        ds_subsidies = [get_column_letter(pay_idx - 2), get_column_letter(pay_idx - 1)]

    ds_tool_fee = _find_col_letter(ws_ds, 2, (lambda r, nh: nh == "工具费",))
    ds_adj = _find_col_letter(ws_ds, 2, (lambda r, nh: nh == "调整账",))
    ds_remark = _find_col_letter(ws_ds, 2, (lambda r, nh: nh == "备注",)) or "AB"
    ds_paid_flag = _find_col_letter(ws_ds, 2, (lambda r, nh: nh == "是否发放",))
    ds_daily_pay = _find_col_letter(
        ws_ds, 2, (lambda r, nh: "骑手日薪" in nh or nh == "日均",)
    )

    bt_team = _find_col_letter(ws_bt, 1, (lambda r, nh: nh == "团队名称",)) or "A"
    bt_plan = _find_col_letter(
        ws_bt,
        1,
        (
            lambda r, nh: nh == "薪资方案" or nh.endswith("薪资方案"),
            lambda r, nh: "薪资方案" in nh and not any(k in nh for k in ("线上", "名称id", "备注", "配置")),
        ),
    ) or "G"
    bt_comm = _find_col_letter(
        ws_bt,
        1,
        (
            lambda r, nh: nh in ("跑单总提成", "配送所得") or nh.endswith("配送所得"),
            lambda r, nh: "总提成" in nh,
        ),
    ) or "R"

    if "有效出勤天" in wb.sheetnames:
        ws_att = wb["有效出勤天"]
        att_mode = "effective"
        att_sheet = "有效出勤天"
        att_team = _find_col_letter(ws_att, 1, (lambda r, nh: nh == "团队名称",)) or "F"
        att_val = _find_col_letter(ws_att, 1, (lambda r, nh: nh == "有效完成单",)) or "Q"
    else:
        fs_sheet = next((s for s in wb.sheetnames if s == "风神骑手账单" or re.fullmatch(r"风神骑手账单\d{4}", s)), "风神骑手账单")
        ws_fs = wb[fs_sheet]
        att_mode = "fengshen"
        att_sheet = fs_sheet
        att_team = _find_col_letter(ws_fs, 1, (lambda r, nh: "站点名称" in nh or nh == "团队名称",)) or "F"
        att_val = _find_col_letter(ws_fs, 1, (lambda r, nh: "骑手有效出勤天" in nh,)) or "N"

    adj_sheet = "骑手账单调整明细" if "骑手账单调整明细" in wb.sheetnames else None
    adj_team = None
    adj_before = None
    adj_after = None
    if adj_sheet:
        ws_adj = wb[adj_sheet]
        adj_team = _find_col_letter(ws_adj, 2, (lambda r, nh: nh == "团队名称",)) or "B"
        adj_before = _find_col_letter(
            ws_adj, 2, (lambda r, nh: "配送所得-自离前" in nh or "配送所得自离前" in nh,)
        ) or "AQ"
        adj_after = _find_col_letter(
            ws_adj,
            2,
            (
                lambda r, nh: nh.endswith("配送所得") and "自离" not in nh,
            ),
        ) or "AO"

    return CityAnalysisCols(
        ds_team=ds_team,
        ds_orders=ds_orders,
        ds_plan=ds_plan,
        ds_income=ds_income,
        ds_subsidies=ds_subsidies,
        ds_payable=ds_payable,
        ds_tool_fee=ds_tool_fee,
        ds_adj=ds_adj,
        ds_remark=ds_remark,
        ds_paid_flag=ds_paid_flag,
        ds_daily_pay=ds_daily_pay,
        bt_team=bt_team,
        bt_plan=bt_plan,
        bt_comm=bt_comm,
        att_mode=att_mode,
        att_sheet=att_sheet,
        att_team=att_team,
        att_val=att_val,
        adj_sheet=adj_sheet,
        adj_team=adj_team,
        adj_before=adj_before,
        adj_after=adj_after,
    )


def _sumifs_ds_subsidies(cols: CityAnalysisCols, row_num: int, plan_filter: str | None = None, team_cell: str | None = None) -> str:
    parts: list[str] = []
    for sc in cols.ds_subsidies:
        args = [f"配送所得表!{sc}:{sc}"]
        if team_cell:
            args.extend([f"配送所得表!{cols.ds_team}:{cols.ds_team}", team_cell])
        if plan_filter:
            args.extend([f"配送所得表!{cols.ds_plan}:{cols.ds_plan}", f'"{plan_filter}"'])
        parts.append(f"SUMIFS({','.join(args)})")
    return parts[0] if len(parts) == 1 else "+".join(parts)


def _sumifs_ds_payable(cols: CityAnalysisCols, plan_filter: str | None = None, team_cell: str | None = None) -> str:
    """应发 = 应结费用 + 工具费 (or 应结费用 [+ 调整账 when no 工具费, as in Sanya])."""
    target_cols = [cols.ds_payable]
    if cols.ds_tool_fee:
        target_cols.append(cols.ds_tool_fee)
    parts: list[str] = []
    for tc in target_cols:
        args = [f"配送所得表!{tc}:{tc}"]
        if team_cell:
            args.extend([f"配送所得表!{cols.ds_team}:{cols.ds_team}", team_cell])
        if plan_filter:
            args.extend([f"配送所得表!{cols.ds_plan}:{cols.ds_plan}", f'"{plan_filter}"'])
        parts.append(f"SUMIFS({','.join(args)})")
    return parts[0] if len(parts) == 1 else "+".join(parts)


def _sumifs_bt_comm(cols: CityAnalysisCols, plan_filter: str | None = None, team_cell: str | None = None) -> str:
    args = [f"基本提成!{cols.bt_comm}:{cols.bt_comm}"]
    if team_cell:
        args.extend([f"基本提成!{cols.bt_team}:{cols.bt_team}", team_cell])
    if plan_filter:
        args.extend([f"基本提成!{cols.bt_plan}:{cols.bt_plan}", f'"{plan_filter}"'])
    return f"SUMIFS({','.join(args)})"


def _build_team_row_formulas(
    cols: CityAnalysisCols,
    r: int,
    base_unit_price: float | None = None,
) -> dict[int, Any]:
    """Generate formulas (1-indexed col -> value) for team row `r` in `分析`."""
    a_ref = f"A{r}"
    ds_t = f"配送所得表!{cols.ds_team}:{cols.ds_team}"
    ds_o = f"配送所得表!{cols.ds_orders}:{cols.ds_orders}"
    ds_p = f"配送所得表!{cols.ds_plan}:{cols.ds_plan}"
    ds_rmk = f"配送所得表!{cols.ds_remark}:{cols.ds_remark}"

    j_comm = f"{_sumifs_bt_comm(cols, '*兼职*', a_ref)}+{_sumifs_ds_subsidies(cols, r, '*兼职*', a_ref)}"
    k_pay = _sumifs_ds_payable(cols, "*兼职*", a_ref)
    m_comm = f"{_sumifs_bt_comm(cols, '<>*兼职*', a_ref)}+{_sumifs_ds_subsidies(cols, r, '<>*兼职*', a_ref)}"
    n_pay = _sumifs_ds_payable(cols, "<>*兼职*", a_ref)
    p_comm = f"{_sumifs_bt_comm(cols, None, a_ref)}+{_sumifs_ds_subsidies(cols, r, None, a_ref)}"

    if cols.ds_tool_fee:
        r_pay = _sumifs_ds_payable(cols, None, a_ref)
    elif cols.ds_adj:
        r_pay = (
            f"SUMIFS(配送所得表!{cols.ds_payable}:{cols.ds_payable},{ds_t},{a_ref})"
            f"+SUMIFS(配送所得表!{cols.ds_adj}:{cols.ds_adj},{ds_t},{a_ref})"
        )
    else:
        r_pay = _sumifs_ds_payable(cols, None, a_ref)

    if cols.ds_paid_flag:
        ds_pf = f"配送所得表!{cols.ds_paid_flag}:{cols.ds_paid_flag}"
        ac_formula = f'=COUNTIFS({ds_pf},"是",{ds_t},{a_ref},{ds_p},"<>*兼职*")'
    else:
        ac_formula = (
            f'=COUNTIFS({ds_t},{a_ref},{ds_p},"<>*兼职*",{ds_rmk},"<>兼职已发",'
            f'{ds_rmk},"<>*不发*",{ds_rmk},"<>*下*",{ds_rmk},"<>*提前*")'
        )

    if cols.att_mode == "effective":
        ak_formula = (
            f'=IFERROR(ROUND(COUNTIFS({cols.att_sheet}!{cols.att_val}:{cols.att_val},">0",'
            f'{cols.att_sheet}!{cols.att_team}:{cols.att_team},{a_ref})/DAY($AW$1),1),0)'
        )
    else:
        ak_formula = (
            f'=IFERROR(ROUND(SUMIFS({cols.att_sheet}!{cols.att_val}:{cols.att_val},'
            f'{cols.att_sheet}!{cols.att_team}:{cols.att_team},{a_ref})/DAY($AW$1),1),0)'
        )

    if cols.ds_daily_pay:
        ds_dp = f"配送所得表!{cols.ds_daily_pay}:{cols.ds_daily_pay}"
        am_f = f'=COUNTIFS({ds_t},{a_ref},{ds_p},"<>*兼职*",{ds_dp},"<120")'
        ao_f = f'=COUNTIFS({ds_t},{a_ref},{ds_p},"<>*兼职*",{ds_dp},">=120",{ds_dp},"<=150")'
        aq_f = f'=COUNTIFS({ds_t},{a_ref},{ds_p},"<>*兼职*",{ds_dp},">150",{ds_dp},"<=200")'
        as_f = f'=COUNTIFS({ds_t},{a_ref},{ds_p},"<>*兼职*",{ds_dp},">200",{ds_dp},"<=300")'
        au_f = f'=COUNTIFS({ds_t},{a_ref},{ds_p},"<>*兼职*",{ds_dp},">300")'
    else:
        am_f = ao_f = aq_f = as_f = au_f = 0

    if cols.adj_sheet and cols.adj_team and cols.adj_before and cols.adj_after:
        aw_f = f"=SUMIFS({cols.adj_sheet}!{cols.adj_before}:{cols.adj_before},{cols.adj_sheet}!{cols.adj_team}:{cols.adj_team},{a_ref})"
        ax_f = f"=SUMIFS({cols.adj_sheet}!{cols.adj_after}:{cols.adj_after},{cols.adj_sheet}!{cols.adj_team}:{cols.adj_team},{a_ref})"
        ay_f = f"=MIN(0,AX{r}-AW{r})"
    else:
        aw_f = 0
        ax_f = 0
        ay_f = 0

    return {
        2: f"=COUNTIFS({ds_t},{a_ref})",
        3: f'=COUNTIFS({ds_t},{a_ref},{ds_p},"*兼职*")',
        4: f'=COUNTIFS({ds_t},{a_ref},{ds_p},"<>*兼职*")',
        5: f"=IFERROR(C{r}/B{r},0)",
        6: f"=SUMIFS({ds_o},{ds_t},{a_ref})",
        7: f'=SUMIFS({ds_o},{ds_t},{a_ref},{ds_p},"*兼职*")',
        8: f'=SUMIFS({ds_o},{ds_t},{a_ref},{ds_p},"<>*兼职*")',
        9: f"=IFERROR(G{r}/F{r},0)",
        10: f"={j_comm}",
        11: f"={k_pay}",
        12: f"=IFERROR(ROUND(K{r}/G{r},2),0)",
        13: f"={m_comm}",
        14: f"={n_pay}",
        15: f"=IFERROR(ROUND(N{r}/H{r},2),0)",
        16: f"={p_comm}",
        17: f"=IFERROR(ROUND(P{r}/F{r},2),0)",
        18: f"={r_pay}",
        19: f"=IFERROR(K{r}/R{r},0)",
        20: f"=IFERROR(ROUND(R{r}/F{r},2),0)",
        21: base_unit_price if base_unit_price is not None else None,
        22: f"=IFERROR(ROUND({_sumifs_bt_comm(cols, '*兼职*', a_ref)}/G{r},2),0)",
        23: f"=IF(U{r}=\"\",0,U{r}-V{r})",
        24: f"=IFERROR(ROUND({_sumifs_bt_comm(cols, '<>*兼职*', a_ref)}/H{r},2),0)",
        25: f"=X{r}-V{r}",
        26: f"={_sumifs_ds_subsidies(cols, r, None, a_ref)}",
        27: f"=IFERROR(ROUND(Z{r}/F{r},2),0)",
        28: f'=COUNTIFS({ds_rmk},"*兼职已发*",{ds_t},{a_ref})',
        29: ac_formula,
        30: f'=COUNTIFS({ds_rmk},"*离职到期*",{ds_t},{a_ref})',
        31: f'=COUNTIFS({ds_rmk},"*自离*",{ds_t},{a_ref})',
        32: f'=COUNTIFS({ds_rmk},"*优化*",{ds_t},{a_ref})',
        33: None,
        34: None,
        35: None,
        36: None,
        37: ak_formula,
        38: f"=IFERROR(ROUND(F{r}/AK{r}/DAY($AW$1),1),0)",
        39: am_f,
        40: f"=IFERROR(AM{r}/D{r},0)",
        41: ao_f,
        42: f"=IFERROR(AO{r}/D{r},0)",
        43: aq_f,
        44: f"=IFERROR(AQ{r}/D{r},0)",
        45: as_f,
        46: f"=IFERROR(AS{r}/D{r},0)",
        47: au_f,
        48: f"=IFERROR(AU{r}/D{r},0)",
        49: aw_f,
        50: ax_f,
        51: ay_f,
    }


def _build_total_row_formulas(cols: CityAnalysisCols, first_r: int, last_r: int, tot_r: int) -> dict[int, Any]:
    """Generate formulas for the bottom `汇总` row `tot_r`."""
    def _s(col_l: str) -> str:
        return f"=SUM({col_l}{first_r}:{col_l}{last_r})"

    return {
        1: "汇总",
        2: _s("B"),
        3: _s("C"),
        4: _s("D"),
        5: f"=IFERROR(C{tot_r}/B{tot_r},0)",
        6: _s("F"),
        7: _s("G"),
        8: _s("H"),
        9: f"=IFERROR(G{tot_r}/F{tot_r},0)",
        10: _s("J"),
        11: _s("K"),
        12: f"=IFERROR(ROUND(K{tot_r}/G{tot_r},2),0)",
        13: _s("M"),
        14: _s("N"),
        15: f"=IFERROR(ROUND(N{tot_r}/H{tot_r},2),0)",
        16: _s("P"),
        17: f"=IFERROR(ROUND(P{tot_r}/F{tot_r},2),0)",
        18: _s("R"),
        19: f"=IFERROR(K{tot_r}/R{tot_r},0)",
        20: f"=IFERROR(ROUND(R{tot_r}/F{tot_r},2),0)",
        21: f"=IFERROR(AVERAGE(U{first_r}:U{last_r}),0)",
        22: f"=IFERROR(ROUND({_sumifs_bt_comm(cols, '*兼职*', None)}/G{tot_r},2),0)",
        23: f"=IFERROR(ROUND(U{tot_r}-V{tot_r},2),0)",
        24: f"=IFERROR(ROUND({_sumifs_bt_comm(cols, '<>*兼职*', None)}/H{tot_r},2),0)",
        25: f"=X{tot_r}-V{tot_r}",
        26: _s("Z"),
        27: f"=IFERROR(ROUND(Z{tot_r}/F{tot_r},2),0)",
        28: _s("AB"),
        29: _s("AC"),
        30: _s("AD"),
        31: _s("AE"),
        32: _s("AF"),
        33: _s("AG"),
        34: _s("AH"),
        35: _s("AI"),
        36: _s("AJ"),
        37: _s("AK"),
        38: f"=IFERROR(ROUND(F{tot_r}/AK{tot_r}/DAY($AW$1),1),0)",
        39: _s("AM"),
        40: f"=IFERROR(AM{tot_r}/$D{tot_r},0)",
        41: _s("AO"),
        42: f"=IFERROR(AO{tot_r}/$D{tot_r},0)",
        43: _s("AQ"),
        44: f"=IFERROR(AQ{tot_r}/$D{tot_r},0)",
        45: _s("AS"),
        46: f"=IFERROR(AS{tot_r}/$D{tot_r},0)",
        47: _s("AU"),
        48: f"=IFERROR(AU{tot_r}/$D{tot_r},0)",
        49: _s("AW"),
        50: _s("AX"),
        51: f"=MIN(0,AX{tot_r}-AW{tot_r})",
    }


# Exact 51-column Sanya 分析 header spec
_ANALYSIS_SECTION_MERGES: list[tuple[int, int, str, str]] = [
    (1, 20, "{mon}月各团队骑手&单量&配送所得", "FFFBE4D5"),
    (21, 27, "单均&补贴分布【城市维度兼&全单均=A站点单均*单量+B站点+C站点）/城市兼&全完单量】", "FFDFEBF6"),
    (28, 32, "发薪人员分布", "FFE2EFD9"),
    (33, 36, "当月内推\n（按发放月统计）", "FFFFF2CB"),
    (37, 38, "人效", "FFDFEBF6"),
    (39, 48, "全职骑手日薪（元）-骑手人数", "FFE2EFD9"),
    (49, 51, "自离/请假调整", "FFFBE4D5"),
]

_ANALYSIS_COL_HEADERS: list[tuple[str, str, str, float]] = [
    # (title, r3_fill_hex, data_num_fmt, col_width)
    ("团队名称", "FFFBE4D5", "General", 30.5),
    ("跑单骑手", "FFFBE4D5", "General", 8.5),
    ("兼职骑手", "FFFBE4D5", "General", 8.5),
    ("全职骑手", "FFFBE4D5", "General", 8.5),
    ("兼职占比", "FFFBE4D5", "0.00%", 8.5),
    ("总单", "FFFBE4D5", "General", 8.5),
    ("兼职单量", "FFFBE4D5", "General", 8.5),
    ("全职单量", "FFFBE4D5", "General", 8.5),
    ("兼职完\n单占比", "FFFFFF00", "0.00%", 8.5),
    ("兼职提成\n提成+补贴奖励", "FFFBE4D5", "0.00", 12.0),
    ("兼职应发\n取应发-服务费", "FFFBE4D5", "0.00", 12.0),
    ("兼职应发单均\n取应发-服务费", "FFFBE4D5", "0.00", 12.0),
    ("全职提成\n提成+补贴奖励", "FFFBE4D5", "0.00", 12.0),
    ("全职应发\n取应发-服务费", "FFFBE4D5", "0.00", 12.0),
    ("全职应发单均\n取应发-服务费", "FFFBE4D5", "0.00", 12.0),
    ("骑手提成总额\n兼+全", "FFFBE4D5", "0.00", 12.0),
    ("骑手提成单均\n兼+全", "FFFBE4D5", "0.00", 10.5),
    ("骑手应发总额\n兼+全", "FFFBE4D5", "0.00", 12.0),
    ("兼职薪资占比\n取应发", "FFFBE4D5", "0.00%", 11.5),
    ("骑手应发单均\n兼+全", "FFFBE4D5", "0.00", 11.5),
    ("{mon}月基配\n基配不含强度补贴", "FFDFEBF6", "0.00", 13.5),
    ("兼职单均\n取提成单均", "FFDFEBF6", "0.00", 10.0),
    ("兼职溢价\n对比基配", "FFDFEBF6", "0.00", 10.0),
    ("全职单均\n取提成单均", "FFDFEBF6", "0.00", 10.0),
    ("兼职溢价\n对比全职", "FFFFFF00", "0.00", 10.0),
    ("补贴总额\n奖励+补贴+队长+特殊区域及商户", "FFFFFF00", "0.00", 14.0),
    ("补贴单均", "FFFFFF00", "0.00", 8.5),
    ("兼职已发骑手", "FFE2EFD9", "General", 10.0),
    ("全职实发骑手", "FFE2EFD9", "General", 10.0),
    ("离职到期", "FFE2EFD9", "General", 8.5),
    ("自离骑手", "FFE2EFD9", "General", 8.5),
    ("优化骑手", "FFE2EFD9", "General", 8.5),
    ("内推骑手", "FFFFF2CB", "General", 8.5),
    ("实发内推", "FFFFF2CB", "General", 8.5),
    ("线上内推", "FFFFF2CB", "General", 8.5),
    ("实发内推", "FFFFF2CB", "General", 8.5),
    ("跑单骑手-日均", "FFDFEBF6", "0.0", 10.5),
    ("人效-日均", "FFDFEBF6", "0.0", 9.5),
    ("120以内", "FFE2EFD9", "General", 8.5),
    ("120以内占比", "FFE2EFD9", "0.00%", 10.0),
    ("120-150", "FFE2EFD9", "General", 8.5),
    ("120-150占比", "FFE2EFD9", "0.00%", 10.0),
    ("150-200", "FFE2EFD9", "General", 8.5),
    ("150-200占比", "FFE2EFD9", "0.00%", 10.0),
    ("200-300", "FFE2EFD9", "General", 8.5),
    ("200-300占比", "FFE2EFD9", "0.00%", 10.0),
    ("300以上", "FFE2EFD9", "General", 8.5),
    ("300以上占比", "FFE2EFD9", "0.00%", 10.0),
    ("配送所得自离前", "FFFBE4D5", "0.00", 12.5),
    ("配送所得自离后", "FFFBE4D5", "0.00", 12.5),
    ("自离/请假扣除金额", "FFFBE4D5", "0.00", 13.5),
]


def build_or_sync_analysis_sheet(
    wb,
    city: str,
    *,
    month: str = "2026-11",
    teams: list[str] | None = None,
    base_unit_prices: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Create or normalize the 51-column `分析` sheet at index 0 with exact per-city formulas."""
    m = re.match(r"^(\d{4})[-/](\d{1,2})$", str(month or "2026-11").strip())
    year = int(m.group(1)) if m else 2026
    mon = int(m.group(2)) if m else 11
    last_day = calendar.monthrange(year, mon)[1]
    month_end_serial = (dt.date(year, mon, last_day) - _EXCEL_EPOCH).days

    # Rename `分析表` -> `分析` if needed
    existing_existing_u_prices: dict[str, float] = {}
    if "分析" in wb.sheetnames:
        ws = wb["分析"]
    elif "分析表" in wb.sheetnames:
        ws = wb["分析表"]
        ws.title = "分析"
    else:
        ws = wb.create_sheet("分析", 0)

    if wb.index(ws) != 0:
        wb.move_sheet(ws, offset=-wb.index(ws))

    # Collect existing team rows & U prices from template if teams not explicitly passed
    existing_teams: list[str] = []
    if ws.max_row >= 4:
        for r in range(3, ws.max_row + 1):
            val = ws.cell(r, 1).value
            if not isinstance(val, str):
                continue
            txt = val.strip()
            if not txt or txt in ("团队名称", "汇总", "合计", city):
                continue
            existing_teams.append(txt)
            u_val = ws.cell(r, 21).value
            if isinstance(u_val, (int, float)) and not isinstance(u_val, bool):
                existing_existing_u_prices[txt] = round(float(u_val), 2)

    final_teams = [t for t in (teams or existing_teams) if t]
    if not final_teams:
        final_teams = [f"{city}示例站点（生成时自动填充）"]

    # Ensure daily pay col exists in 配送所得表 before resolving columns
    ensure_daily_pay_column_in_delivery_income(wb)
    cols = resolve_city_analysis_cols(wb)

    # Snapshot existing finance template row heights & column widths before clearing rows
    tpl_r1_h = ws.row_dimensions[1].height
    tpl_r2_h = ws.row_dimensions[2].height
    tpl_r3_h = ws.row_dimensions[3].height
    tpl_data_h = ws.row_dimensions[4].height if ws.max_row >= 4 else None
    tpl_col_widths: dict[int, float] = {}
    for c_i in range(1, 52):
        w = ws.column_dimensions[get_column_letter(c_i)].width
        if w is not None and w > 0:
            tpl_col_widths[c_i] = float(w)

    # Clear existing merges and rows cleanly
    for rng in list(ws.merged_cells.ranges):
        ws.unmerge_cells(str(rng))
    if ws.max_row >= 1:
        ws.delete_rows(1, ws.max_row)

    # Row 1: Title A1:AV1 + month-end serial anchor AW1
    ws.cell(1, 1, value=f"{year}年{mon}月麻豆人专送骑手配送所得分析表")
    r1_fill = PatternFill(fill_type="solid", start_color="FFECECEC", end_color="FFECECEC")
    r1_font = Font(name=FONT_NAME, size=24, bold=False, color="FFFF0000")
    r1_align = Alignment(horizontal="center", vertical="center")
    for c in range(1, 49):
        cell = ws.cell(1, c)
        cell.font = r1_font
        cell.fill = r1_fill
        cell.alignment = r1_align
        cell.border = _AN_BORDER
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=48)

    aw1 = ws.cell(1, 49, value=month_end_serial)
    aw1.font = Font(name=FONT_NAME, size=10, bold=False, color="FF808080")
    aw1.fill = r1_fill
    aw1.alignment = r1_align
    aw1.number_format = "General"
    for c in (50, 51):
        cell = ws.cell(1, c)
        cell.fill = r1_fill
        cell.font = Font(name=FONT_NAME, size=10, color="FF808080")

    ws.row_dimensions[1].height = tpl_r1_h if tpl_r1_h is not None else 32.25

    # Row 2: Section banners
    r2_font = Font(name=FONT_NAME, size=10, bold=True, color="FF000000")
    r2_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for c_start, c_end, raw_title, fill_hex in _ANALYSIS_SECTION_MERGES:
        title = raw_title.format(mon=mon)
        fill = PatternFill(fill_type="solid", start_color=fill_hex, end_color=fill_hex)
        ws.cell(2, c_start, value=title)
        for c in range(c_start, c_end + 1):
            cell = ws.cell(2, c)
            cell.font = r2_font
            cell.fill = fill
            cell.alignment = r2_align
            cell.border = _AN_BORDER
        if c_end > c_start:
            ws.merge_cells(start_row=2, start_column=c_start, end_row=2, end_column=c_end)
    ws.row_dimensions[2].height = tpl_r2_h if tpl_r2_h is not None else 36.75

    # Row 3: Column headers
    r3_font = Font(name=FONT_NAME, size=10, bold=True, color="FF000000")
    r3_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for c_idx, (raw_title, fill_hex, _, width) in enumerate(_ANALYSIS_COL_HEADERS, 1):
        title = raw_title.format(mon=mon)
        fill = PatternFill(fill_type="solid", start_color=fill_hex, end_color=fill_hex)
        cell = ws.cell(3, c_idx, value=title)
        cell.font = r3_font
        cell.fill = fill
        cell.alignment = r3_align
        cell.border = _AN_BORDER
        ws.column_dimensions[get_column_letter(c_idx)].width = tpl_col_widths.get(c_idx, width)
    ws.row_dimensions[3].height = tpl_r3_h if tpl_r3_h is not None else 49.5

    # Rows 4..4+N-1: Team rows
    data_font = Font(name=FONT_NAME, size=10, bold=False, color="FF000000")
    data_align = Alignment(horizontal="center", vertical="center", wrap_text=False)
    first_r = 4
    for idx, team_name in enumerate(final_teams):
        r = first_r + idx
        u_price = None
        if base_unit_prices and team_name in base_unit_prices:
            u_price = base_unit_prices[team_name]
        elif base_unit_prices:
            norm_k = re.sub(r"(?:_新专送|-新专送|-UB|_UB)$", "", team_name.replace("（", "(").replace("）", ")").replace(" ", ""), flags=re.I).replace("-", "").replace("_", "").lower()
            for pk, pv in base_unit_prices.items():
                pk_norm = re.sub(r"(?:_新专送|-新专送|-UB|_UB)$", "", pk.replace("（", "(").replace("）", ")").replace(" ", ""), flags=re.I).replace("-", "").replace("_", "").lower()
                if pk_norm == norm_k:
                    u_price = pv
                    break
        if u_price is None and team_name in existing_existing_u_prices:
            u_price = existing_existing_u_prices[team_name]

        row_map = _build_team_row_formulas(cols, r, base_unit_price=u_price)
        c_team = ws.cell(r, 1, value=team_name)
        c_team.font = data_font
        c_team.alignment = data_align
        c_team.border = _AN_BORDER
        c_team.number_format = "General"

        for c_idx in range(2, 52):
            val = row_map.get(c_idx)
            cell = ws.cell(r, c_idx, value=val)
            cell.font = data_font
            cell.alignment = data_align
            cell.border = _AN_BORDER
            cell.number_format = _ANALYSIS_COL_HEADERS[c_idx - 1][2]
        ws.row_dimensions[r].height = tpl_data_h if tpl_data_h is not None else 22.5

    last_r = first_r + len(final_teams) - 1
    tot_r = last_r + 1

    # Total row
    tot_fill = PatternFill(fill_type="solid", start_color="FF04B0F1", end_color="FF04B0F1")
    tot_font = Font(name=FONT_NAME, size=10, bold=True, color="FFFFFFFF")
    tot_map = _build_total_row_formulas(cols, first_r, last_r, tot_r)
    for c_idx in range(1, 52):
        cell = ws.cell(tot_r, c_idx, value=tot_map.get(c_idx))
        cell.font = tot_font
        cell.fill = tot_fill
        cell.alignment = data_align
        cell.border = _AN_BORDER
        cell.number_format = _ANALYSIS_COL_HEADERS[c_idx - 1][2]
    ws.row_dimensions[tot_r].height = tpl_data_h if tpl_data_h is not None else 22.5

    # Column A fits longest team name snugly without shrinking below finance template width
    max_team_w = max((_display_width(t) for t in final_teams), default=18.0)
    tpl_a_w = tpl_col_widths.get(1)
    ws.column_dimensions["A"].width = round(min(max(max_team_w + 1.0, tpl_a_w or 22.0), 32.0), 1)

    _set_freeze_panes(ws, "B4")
    ws.auto_filter.ref = None
    if ws.sheet_view is not None:
        ws.sheet_view.topLeftCell = "A1"
        ws.sheet_view.showGridLines = True

    return {"teams": len(final_teams), "total_row": tot_r, "daily_pay_col": cols.ds_daily_pay}


_SLIM_ASCII = frozenset("ilIjtfr.,:;-/()| !'`[]")
_WIDE_ASCII = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ%&+@#WMQ")
_DIGIT_ASCII = frozenset("0123456789")

COMPACT_COL_PADDING = 1.4
AUTOFILTER_HEADER_EXTRA = 2.2
COMPACT_MIN_COL_WIDTH = 6.5
ID_COL_KEYWORDS = ("运单", "订单", "账单id", "手机", "身份证", "银行卡", "骑手id", "团队id", "站点id", "门店id")
ENTITY_COL_KEYWORDS = ("团队", "站点", "门店", "方案", "在职时间", "地址")
FREE_TEXT_COL_KEYWORDS = ("事件原因", "详情", "备注", "剔除原因", "违规原因", "投诉内容", "原因")
LONG_TEXT_COL_KEYWORDS = ENTITY_COL_KEYWORDS + FREE_TEXT_COL_KEYWORDS


def _char_width_yahei10(ch: str) -> float:
    o = ord(ch)
    if o > 127:
        return 2.05 if unicodedata.east_asian_width(ch) in ("F", "W") else 1.55
    if ch in _SLIM_ASCII:
        return 0.68
    if ch in _DIGIT_ASCII:
        return 1.12
    if ch in _WIDE_ASCII:
        return 1.30
    return 1.05


def _text_width_yahei10(text: str) -> float:
    return sum(_char_width_yahei10(ch) for ch in text)


def _display_width(value: Any) -> float:
    """Estimate accurate Excel visual column width for 微软雅黑 10pt (zero clipping)."""
    if value is None:
        return 0.0
    if isinstance(value, ArrayFormula):
        return 0.0
    if isinstance(value, dt.datetime):
        return 20.8 if (value.hour or value.minute or value.second) else 11.8
    if isinstance(value, dt.date):
        return 11.8
    if isinstance(value, bool):
        return 5.5
    if isinstance(value, int):
        return _text_width_yahei10(str(value))
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return 0.0
        txt = str(int(value)) if value.is_integer() else f"{value:,.2f}"
        return _text_width_yahei10(txt)
    text = str(value).strip()
    if not text or text.startswith("="):
        return 0.0
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return 0.0
    return max(_text_width_yahei10(ln) for ln in lines)


def compute_yahei10_column_width(
    hdr_text: str,
    sample_ws: list[float],
    *,
    has_autofilter: bool = False,
) -> float:
    """Compute calibrated 微软雅黑 10pt column width from header text and sampled cell widths."""
    hdr_w = _display_width(hdr_text)
    hdr_need = hdr_w + COMPACT_COL_PADDING + (AUTOFILTER_HEADER_EXTRA if has_autofilter else 0.0)
    hdr_low = hdr_text.lower()
    is_id_col = any(k in hdr_low for k in ID_COL_KEYWORDS)
    is_entity_col = any(k in hdr_text for k in ENTITY_COL_KEYWORDS)
    is_free_text = any(k in hdr_text for k in FREE_TEXT_COL_KEYWORDS)

    if is_free_text:
        cap = 40.0
        data_w = (
            sorted(sample_ws)[min(len(sample_ws) - 1, int(len(sample_ws) * 0.98))]
            if sample_ws
            else 0.0
        )
    elif is_entity_col:
        cap = 36.0
        data_w = max(sample_ws) if sample_ws else 0.0
    elif is_id_col:
        cap = 28.0
        data_w = max(sample_ws) if sample_ws else 0.0
    else:
        cap = 24.0
        data_w = max(sample_ws) if sample_ws else 0.0

    data_need = (data_w + COMPACT_COL_PADDING) if data_w > 0 else 0.0
    return round(min(max(hdr_need, data_need, COMPACT_MIN_COL_WIDTH), cap), 1)


def _has_any_border(border: Border | None) -> bool:
    if border is None:
        return False
    return any(
        getattr(side, "style", None) is not None
        for side in (border.left, border.right, border.top, border.bottom)
    )


def unify_fulltime_workbook_styles(wb, sheet_specs: list[Any] | None = None) -> None:
    """Apply unified font, center alignment, row-1 `#F8CBAD` beautification (protecting 6 summary
    sheets + `分析` + rule sheets), wrap-text cleanup, auto-fit column widths, and freeze panes.
    """
    spec_by_name = {s.name: s for s in (sheet_specs or [])}

    for sn in wb.sheetnames:
        ws = wb[sn]
        if ws.sheet_view is not None:
            ws.sheet_view.topLeftCell = "A1"

        if sn in ("分析", "分析表"):
            _set_freeze_panes(ws, "B4")
            continue

        # 隐藏的签名规则表（如泉州签字版2605执行）：仅统一字体为微软雅黑，不破坏其多栏说明排版
        if sn in RULE_PROTECTED_SHEETS and sn != "全职阶梯":
            for r_i in range(1, min(ws.max_row, 220) + 1):
                for c_i in range(1, min(ws.max_column, 30) + 1):
                    cell = ws.cell(r_i, c_i)
                    if isinstance(cell, MergedCell):
                        continue
                    f = cell.font
                    if f and f.name != FONT_NAME:
                        cell.font = Font(
                            name=FONT_NAME,
                            size=f.size or FONT_SIZE,
                            bold=bool(f.bold),
                            italic=bool(f.italic),
                            underline=f.underline,
                            strike=bool(f.strike),
                            color=f.color,
                        )
            continue

        s_spec = spec_by_name.get(sn)
        if s_spec is not None:
            hr = s_spec.header_row
            dr = s_spec.data_start_row
            hdr_len = len(s_spec.headers)
        else:
            is_two_row = sn in TWO_ROW_SUMMARY_SHEETS or any(
                k in sn for k in ("配送所得", "所有扣款", "账单调整", "调账明细", "调整明细")
            )
            first_txt = str(ws.cell(1, 1).value or "").strip()
            if first_txt.startswith("重要提示") or first_txt.startswith("提示："):
                hr = 2
                for r_i in range(2, min(ws.max_row, 6) + 1):
                    vals = [str(ws.cell(r_i, c_i).value or "").strip() for c_i in range(1, min(ws.max_column, 30) + 1)]
                    if any("骑手ID" in v or "骑手id" in v or "账单ID" in v for v in vals):
                        hr = r_i
                        break
                dr = hr + 1
            else:
                hr = 2 if is_two_row else 1
                dr = hr + 1
            hdr_len = 0

        max_col = min(max(ws.max_column or 1, hdr_len), 120)
        # Trim trailing completely empty columns beyond max header
        while max_col > 1:
            has_val = any(ws.cell(r_i, max_col).value is not None for r_i in range(1, min(ws.max_row, 10) + 1))
            if has_val:
                break
            max_col -= 1

        is_protected_hdr = (sn in PROTECTED_HEADER_SHEETS) or (sn in RULE_PROTECTED_SHEETS)
        first_txt = str(ws.cell(1, 1).value or "").strip()
        has_notice = first_txt.startswith("重要提示") or first_txt.startswith("提示：")

        hdr_bordered_cnt = sum(
            1 for c_i in range(1, min(max_col, 15) + 1)
            if _has_any_border(ws.cell(hr, c_i).border)
        )
        use_grid_border = hdr_bordered_cnt >= max(2, min(max_col, 15) // 3)
        sample_border = ws.cell(hr, 1).border if _has_any_border(ws.cell(hr, 1).border) else _GRID_BORDER

        # 1. 表头区域（1..hr）：统一微软雅黑 10pt + 居中对齐 + 排查表头换行；非保护表第1行统一浅橙 #F8CBAD
        for r_i in range(1, hr + 1):
            for c_i in range(1, max_col + 1):
                cell = ws.cell(r_i, c_i)
                is_merged = isinstance(cell, MergedCell)
                if not is_protected_hdr and r_i == 1:
                    cell.fill = STANDARD_HEADER_FILL
                if is_merged:
                    if use_grid_border and not _has_any_border(cell.border):
                        cell.border = copy(sample_border)
                    continue
                is_notice_row = has_notice and r_i < hr
                f = cell.font
                hdr_txt = str(cell.value or "")
                al = cell.alignment
                # 严格保留模板表头原有的自动换行设置（含显式 \n 或原表已开启 wrap_text），绝不擅自关闭表头换行
                keep_wrap = is_notice_row or ("\n" in hdr_txt) or bool(al and al.wrap_text)
                font_color = "FF000000" if (not is_protected_hdr and r_i == 1) else (f.color if f else None)
                cell.font = Font(
                    name=FONT_NAME,
                    size=(f.size if (is_notice_row and f and f.size) else FONT_SIZE),
                    bold=bool(f.bold) if f else False,
                    italic=bool(f.italic) if f else False,
                    underline=f.underline if f else None,
                    strike=bool(f.strike) if f else False,
                    color=font_color,
                )
                cell.alignment = Alignment(
                    horizontal="left" if is_notice_row else "center",
                    vertical="center",
                    wrap_text=keep_wrap,
                    shrink_to_fit=bool(al.shrink_to_fit) if al else False,
                )
                if use_grid_border and not _has_any_border(cell.border):
                    cell.border = copy(sample_border)
                elif not is_protected_hdr and r_i == 1 and not _has_any_border(cell.border):
                    cell.border = copy(_GRID_BORDER)

        # 2. 数据区（dr..max_row）：统一微软雅黑 10pt + 水平/垂直居中，完整保留模板原有 wrap_text 不做改动
        if ws.max_row >= dr:
            dr_styles: list[Any] = []
            dr_changed = False
            for c_i in range(1, max_col + 1):
                cell = ws.cell(dr, c_i)
                if not isinstance(cell, MergedCell):
                    f = cell.font
                    if not f or f.name != FONT_NAME or f.size != FONT_SIZE:
                        cell.font = Font(
                            name=FONT_NAME,
                            size=FONT_SIZE,
                            bold=bool(f.bold) if f else False,
                            italic=bool(f.italic) if f else False,
                            underline=f.underline if f else None,
                            strike=bool(f.strike) if f else False,
                            color=f.color if f else None,
                        )
                        dr_changed = True
                    al = cell.alignment
                    if not al or al.horizontal != "center" or al.vertical != "center":
                        cell.alignment = Alignment(
                            horizontal="center",
                            vertical="center",
                            wrap_text=bool(al.wrap_text) if al else False,
                            shrink_to_fit=bool(al.shrink_to_fit) if al else False,
                        )
                        dr_changed = True
                    if use_grid_border and not _has_any_border(cell.border):
                        cell.border = copy(sample_border)
                        dr_changed = True
                    # 防止 12~14 位整数 ID（如 900003... 骑手ID）在 General 格式下显示为 E+13 科学计数法
                    hdr_low_c = str(ws.cell(hr, c_i).value or "").strip().lower()
                    if (
                        (isinstance(cell.value, int) and not isinstance(cell.value, bool) and abs(cell.value) >= 10**11)
                        or (hdr_low_c.endswith("id") and isinstance(cell.value, int) and not isinstance(cell.value, bool))
                    ) and cell.number_format in (None, "", "General"):
                        cell.number_format = "0"
                        dr_changed = True
                dr_styles.append(cell._style)

            need_sync = dr_changed or (ws.max_row > dr and ws.cell(dr + 1, 1)._style != dr_styles[0])
            if need_sync and dr_styles:
                cells_dict = ws._cells
                style_cls = type(dr_styles[0])
                has_merged = bool(ws.merged_cells.ranges)
                for r_i in range(dr + 1, ws.max_row + 1):
                    for c_i in range(1, max_col + 1):
                        dst = cells_dict.get((r_i, c_i))
                        if dst is None:
                            continue
                        if has_merged and isinstance(dst, MergedCell):
                            continue
                        src_s = dr_styles[c_i - 1]
                        if dst._style != src_s:
                            dst._style = style_cls(src_s)

        # 3. 行高完全保持财务原表/模板设置，不做任何改写

        # 4. 精准紧凑自适应列宽：
        #    - 自动换行列：严格锁定财务原表列宽（仅模板无列宽时按紧凑双行兜底）
        #    - 非换行公式列：取「紧凑表头宽」与「财务原表列宽」的较大值，防 ### 溢出
        #    - 非换行普通数据列：按微软雅黑 10pt 精细字符测宽 + 0.9 安全边距，不截断且不过宽
        sample_end = min(ws.max_row, dr + 299)
        for c_i in range(1, max_col + 1):
            col_l = get_column_letter(c_i)
            tpl_w = ws.column_dimensions[col_l].width
            has_tpl_w = tpl_w is not None and float(tpl_w) > 0
            hdr_cell = ws.cell(hr, c_i)
            hdr_text = str(hdr_cell.value or "").strip()
            if hdr_text.startswith("="):
                hdr_text = _header_match_text(hdr_text)
            hdr_wrapped = bool(hdr_cell.alignment and hdr_cell.alignment.wrap_text) or ("\n" in hdr_text)

            if hdr_wrapped:
                if has_tpl_w:
                    continue
                raw_hdr_w = _display_width(hdr_text)
                if "\n" not in hdr_text and raw_hdr_w > 10.0:
                    fallback_w = max(raw_hdr_w / 2.0 + 0.9, 7.5)
                else:
                    fallback_w = max(raw_hdr_w + COMPACT_COL_PADDING, 7.5)
                ws.column_dimensions[col_l].width = round(min(fallback_w, 16.0), 1)
                continue

            hdr_w = _display_width(hdr_text)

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
                hdr_fit = min(max(hdr_w + COMPACT_COL_PADDING, COMPACT_MIN_COL_WIDTH), 22.0)
                best_w = max(float(tpl_w), hdr_fit) if has_tpl_w else hdr_fit
            elif sample_ws:
                has_af = bool(ws.auto_filter and ws.auto_filter.ref)
                best_w = compute_yahei10_column_width(hdr_text, sample_ws, has_autofilter=has_af)
            else:
                if has_tpl_w:
                    continue
                best_w = compute_yahei10_column_width(hdr_text, [])

            ws.column_dimensions[col_l].width = round(best_w, 1)

        # 5. 冻结窗格：双行表头汇总表冻结 A3，其余单行表头子表一律冻结首行 A2
        if sn in TWO_ROW_SUMMARY_SHEETS or (s_spec is not None and s_spec.kind == "summary" and hr == 2):
            _set_freeze_panes(ws, "A3")
        else:
            _set_freeze_panes(ws, "A2")
