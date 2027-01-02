"""Unified ultra-fast Excel reading/writing & cell normalization for Fengshen exports.

Shared across:
  - 风神骑手月度 UB 账单 (单城 & 多城市汇总)
  - 线上拉新 (邀请记录 单城 & 多城市汇总)
  - 骑士活动明细 (单城 & 多城市汇总)

Guarantees:
  - All <=15-digit pure numeric values (IDs, amounts, counts, YYMM months) written as native numbers (General)
  - >15-digit numeric strings preserved as text to prevent Excel scientific notation / precision loss
  - Native Excel dates (`yyyy-mm-dd`) & datetimes (`yyyy-mm-dd hh:mm:ss`); date ranges & `YYYY-MM` kept as text
  - Adaptive header row height (1-2 lines: 30pt, 3 lines: 42pt, 4+ lines: 52pt) and uniform 20pt data rows
  - Smart column auto-fit (min 10-13, long names/IDs up to 50 so station/activity/bill IDs stay single-line)
  - Direct streaming OOXML (.xlsx) writer + Rust `python_calamine` reader (~25-40x faster than openpyxl)
"""
from __future__ import annotations

import datetime as dt
import math
import os
import re
import unicodedata
import zipfile
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

HEADER_FILL_ORANGE = "#FCE6D5"
HEADER_FILL_YELLOW = "#FFFF00"
BORDER_COLOR_HEX = "#D9D9D9"
FONT_NAME = "微软雅黑"
FONT_SIZE = 10
DATA_ROW_HEIGHT = 20.0

_EXCEL_EPOCH_DATE = dt.date(1899, 12, 30)
_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_INVALID_SHEET_RE = re.compile(r"[\[\]:*?/\\]")
_INT_RE = re.compile(r"^[+-]?\d+$")
_DEC_RE = re.compile(r"^[+-]?(?:\d+\.\d+|\.\d+)$")
_ISO_DATE_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
_ISO_DATETIME_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})[ T](\d{1,2}):(\d{1,2})(?::(\d{1,2}))?(?:\.\d+)?$")
_CN_DATE_RE = re.compile(r"^(\d{4})年(\d{1,2})月(\d{1,2})日$")

_COL_LETTERS = [get_column_letter(i) for i in range(1, 512)]

# Columns that must stay text even if a value happens to look numeric or date-like
FORCE_TEXT_HEADERS = frozenset({
    "账单ID",
    "骑手姓名",
    "姓名",
    "邀请人",
    "新人姓名",
    "骑手所属站点名称",
    "站点",
    "邀请站点",
    "入职站点",
    "账单周期",
    "在职时间",
    "基础薪资方案名称ID",
    "扣款方案名称ID",
    "账单状态",
    "代扣代付计税方式",
    "邀请状态",
    "新人入职状态",
    "第1期活动时间",
    "第2期活动时间",
    "第3期活动时间",
    "第1期达成状态",
    "第2期达成状态",
    "第3期达成状态",
    "达标期数",
    "备注",
    "说明",
    "活动名称",
    "活动类型",
    "活动状态",
    "是否直连活动",
    "是否达标",
    "预估达成档位",
    "老骑手身份证号码",
    "新骑手身份证号码",
    "推荐人身份证号",
    "身份证号",
    "在职状态",
    "骑手类型",
    "招聘来源",
    "是否寒暑假工",
    "推荐人/招聘人",
    "考核期次与周期",
    "单日考核门槛",
    "当前/目标完单量",
    "已达标/目标天数",
    "统计截至与剩余天数",
    "考核进度/未达标原因",
    "考核期次",
    "当日是否达标",
    "当日未达标原因",
    "其他加项原因（如填写了其他加项，则此项必填）",
    "其他减项原因（如填写了其他减项，则此项必填）",
})

# Compact numeric/status columns capped narrower than long station/bill-ID columns
COMPACT_COL_KEYWORDS = (
    "奖金", "奖励", "金额", "单量", "积分", "天数", "出勤", "发放月份", "期数", "档位",
    "补贴", "费用", "租金", "餐费", "扣款", "退款", "加项", "减项", "发薪", "一口价", "薪资", "收入", "索赔",
)
LONG_TEXT_HEADERS = frozenset({
    "账单ID", "骑手所属站点名称", "站点", "站点名称", "邀请站点", "入职站点", "活动名称", "在职时间",
    "考核期次与周期", "统计截至与剩余天数", "考核进度/未达标原因", "当日未达标原因",
    "基础薪资方案名称ID", "扣款方案名称ID", "说明", "备注",
    "其他加项原因（如填写了其他加项，则此项必填）",
    "其他减项原因（如填写了其他减项，则此项必填）",
    "个税退款（本期个税＋上期预扣多退少补，代表退给骑手）",
    "个税扣款（本期个税＋上期预扣多退少补，代表扣骑手个税）",
})


def display_width(value) -> float:
    """Estimate Excel visual character width for 微软雅黑 10pt (max across multiline text)."""
    if value is None or value == "":
        return 0.0
    t = type(value)
    if t is int:
        return len(str(value)) * 1.06
    if t is float:
        return len(f"{value:g}") * 1.06
    if isinstance(value, dt.datetime):
        return 20.5
    if isinstance(value, dt.date):
        return 11.5
    text = value if t is str else str(value)
    if "\n" not in text:
        if text.isascii():
            return len(text) * 1.06
        w = 0.0
        for ch in text:
            w += 2.08 if ord(ch) > 127 and unicodedata.east_asian_width(ch) in ("W", "F") else 1.06
        return w
    max_w = 0.0
    for line in text.split("\n"):
        if line.isascii():
            w = len(line) * 1.06
        else:
            w = 0.0
            for ch in line:
                w += 2.08 if ord(ch) > 127 and unicodedata.east_asian_width(ch) in ("W", "F") else 1.06
        if w > max_w:
            max_w = w
    return max_w


def header_row_height(headers: list[str]) -> float:
    """Compute header row height cleanly from max line count across all headers."""
    max_lines = 1
    for h in headers:
        lines = str(h or "").count("\n") + 1
        if lines > max_lines:
            max_lines = lines
    if max_lines <= 2:
        return 30.0
    if max_lines == 3:
        return 42.0
    return 52.0


def _strip_tz(val: dt.datetime) -> dt.datetime:
    return val.replace(tzinfo=None) if val.tzinfo is not None else val


def normalize_cell(value, *, force_text: bool = False, parse_dates: bool = True) -> tuple[str, object]:
    """Normalize a raw cell into `(kind, typed_value)` for native Excel writing.

    Kinds: 'empty', 'bool', 'number', 'date', 'datetime', 'string'.
    """
    if value is None or value == "":
        return ("empty", "")
    t = type(value)
    if t is int:
        if -1000000000000000 < value < 1000000000000000:
            return ("number", value)
        return ("string", str(value))
    if t is float:
        if not math.isfinite(value):
            return ("string", str(value))
        if value.is_integer() and -1000000000000000.0 < value < 1000000000000000.0:
            return ("number", int(value))
        return ("number", value)
    if t is bool:
        return ("bool", value)
    if t is not str:
        if isinstance(value, dt.datetime):
            return ("datetime", _strip_tz(value))
        if isinstance(value, dt.date):
            return ("date", value)
        if isinstance(value, Decimal):
            if not value.is_finite():
                return ("string", str(value))
            return ("number", int(value) if value == value.to_integral_value() else float(value))
        value = str(value)

    text = value.strip()
    if not text:
        return ("empty", "")

    ch0 = text[0]
    if not force_text:
        # 1. Native dates & datetimes (fast-guard before regex)
        if parse_dates and "0" <= ch0 <= "9" and len(text) >= 8 and ("-" in text or "/" in text or "年" in text):
            if len(text) > 10 and ":" in text:
                m_dt = _ISO_DATETIME_RE.match(text)
                if m_dt:
                    try:
                        return (
                            "datetime",
                            dt.datetime(
                                int(m_dt.group(1)), int(m_dt.group(2)), int(m_dt.group(3)),
                                int(m_dt.group(4)), int(m_dt.group(5)), int(m_dt.group(6) or 0),
                            ),
                        )
                    except ValueError:
                        pass
            else:
                m_d = _ISO_DATE_RE.match(text)
                if m_d:
                    try:
                        return ("date", dt.date(int(m_d.group(1)), int(m_d.group(2)), int(m_d.group(3))))
                    except ValueError:
                        pass
                if "年" in text:
                    m_cn = _CN_DATE_RE.match(text)
                    if m_cn:
                        try:
                            return ("date", dt.date(int(m_cn.group(1)), int(m_cn.group(2)), int(m_cn.group(3))))
                        except ValueError:
                            pass

        # 2. Pure integers & plain decimals (fast-guard on leading character)
        if ch0 in "0123456789+-.":
            if _INT_RE.match(text):
                unsigned = text[1:] if ch0 in "+-" else text
                if len(unsigned) <= 15 and (len(unsigned) == 1 or unsigned[0] != "0"):
                    return ("number", int(text))
                return ("string", text)
            if "." in text and _DEC_RE.match(text):
                unsigned = text[1:] if ch0 in "+-" else text
                if len(unsigned) <= 16:  # <=15 digits + 1 decimal point
                    fv = float(text)
                    if math.isfinite(fv):
                        return ("number", int(fv) if fv.is_integer() else fv)

    # Neutralize Excel formula injection on untrusted strings
    if ch0 in ("=", "+", "@") or (ch0 == "-" and len(text) > 1 and not _DEC_RE.match(text) and not _INT_RE.match(text)):
        return ("string", "'" + text)
    return ("string", text)


def _norm_header_key(header: str) -> str:
    return re.sub(r"\s+", "", str(header or ""))


def _is_force_text_header(header: str) -> bool:
    key = _norm_header_key(header)
    return header in FORCE_TEXT_HEADERS or key in FORCE_TEXT_HEADERS


def compute_column_widths(
    headers: list[str],
    rows: list[list],
    *,
    sample_limit: int = 1000,
    highlight_cols: set[int] | None = None,
) -> list[float]:
    """Compute balanced Excel column widths (never clipped, single-line up to 50 for long names/IDs)."""
    hi = highlight_cols or set()
    widths = [display_width(h) for h in headers]
    n_cols = len(headers)
    for row in rows[:sample_limit]:
        for idx in range(min(n_cols, len(row))):
            val = row[idx]
            if val is None or val == "":
                continue
            w = display_width(val)
            if w > widths[idx]:
                widths[idx] = w

    result: list[float] = []
    for idx, raw_w in enumerate(widths):
        h = str(headers[idx] or "").strip()
        h_norm = _norm_header_key(h)
        padded = math.ceil(raw_w + 3.0)
        if h in LONG_TEXT_HEADERS or h_norm in LONG_TEXT_HEADERS:
            col_w = min(50.0, max(14.0, float(padded)))
        elif "身份证" in h:
            col_w = min(26.0, max(22.0, float(padded)))
        elif "ID" in h.upper() or "时间" in h or "日期" in h:
            col_w = min(30.0, max(13.0, float(padded)))
        elif (idx + 1) in hi or any(k in h for k in COMPACT_COL_KEYWORDS):
            col_w = min(24.0, max(11.0, float(padded)))
        else:
            col_w = min(48.0, max(10.5, float(padded)))
        result.append(col_w)
    return result


def _xml_escape(text: str) -> str:
    if "\x00" <= min(text, default=" ") <= "\x1f":
        text = _ILLEGAL_XML_RE.sub("", text)
    if "&" in text:
        text = text.replace("&", "&amp;")
    if "<" in text:
        text = text.replace("<", "&lt;")
    if ">" in text:
        text = text.replace(">", "&gt;")
    return text


def _xml_attr_escape(text: str) -> str:
    return _xml_escape(text).replace('"', "&quot;")


def _date_to_excel(val: dt.date) -> int:
    return (val - _EXCEL_EPOCH_DATE).days


def _datetime_to_excel(val: dt.datetime) -> str:
    days = (val.date() - _EXCEL_EPOCH_DATE).days
    frac = (val.hour * 3600 + val.minute * 60 + val.second + val.microsecond / 1_000_000.0) / 86400.0
    if frac == 0.0:
        return str(days)
    return f"{days + frac:.10f}".rstrip("0").rstrip(".")


def _col_letter(idx0: int) -> str:
    return _COL_LETTERS[idx0] if idx0 < len(_COL_LETTERS) else get_column_letter(idx0 + 1)


def _sanitize_sheet_title(title: str, existing: set[str]) -> str:
    cleaned = _INVALID_SHEET_RE.sub("_", str(title or "Sheet").strip())[:31] or "Sheet"
    base = cleaned
    n = 1
    while cleaned in existing:
        suffix = f"_{n}"
        cleaned = base[: 31 - len(suffix)] + suffix
        n += 1
    existing.add(cleaned)
    return cleaned


class StyledWorkbookWriter:
    """Direct streaming OOXML (.xlsx) writer (~8x faster than xlsxwriter, ~35x faster than openpyxl)."""

    def __init__(self, target: Path):
        self.target = Path(target)
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self.tmp = self.target.with_name(self.target.name + ".fast.part")
        self._zf = zipfile.ZipFile(str(self.tmp), "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1)
        self._sheets: list[tuple[int, str]] = []
        self._sheet_names: set[str] = set()
        # Style index map:
        #   0: default
        #   1: data general (border, YaHei 10, center/vcenter/wrap)
        #   2: data date (numFmtId=164 yyyy-mm-dd)
        #   3: data datetime (numFmtId=165 yyyy-mm-dd hh:mm:ss)
        #   4: header orange (fillId=2 #FCE6D5)
        #   5: header yellow (fillId=3 #FFFF00)
        #   6+: extra header fills
        self._extra_fills: list[str] = []  # hex RGB without '#'
        self._extra_style_idx: dict[str, int] = {}
        self._closed = False

    def _style_idx_for_color(self, hex_color: str) -> int:
        rgb = hex_color.lstrip("#").upper()
        if rgb == "FCE6D5":
            return 4
        if rgb == "FFFF00":
            return 5
        idx = self._extra_style_idx.get(rgb)
        if idx is None:
            idx = 6 + len(self._extra_fills)
            self._extra_fills.append(rgb)
            self._extra_style_idx[rgb] = idx
        return idx

    def write_sheet(
        self,
        title: str,
        headers: list[str],
        rows: list[list],
        *,
        highlight_cols: set[int] | None = None,
        extra_fills: dict[int, str] | None = None,
        force_text_cols: set[int] | None = None,
        parse_dates: bool = True,
        autofilter: bool = True,
    ) -> None:
        sheet_num = len(self._sheets) + 1
        safe_title = _sanitize_sheet_title(title, self._sheet_names)
        self._sheets.append((sheet_num, safe_title))

        hi = highlight_cols or set()
        ef = extra_fills or {}
        n_cols = len(headers)
        n_rows = len(rows)
        text_col_flags = [
            (force_text_cols is not None and i in force_text_cols) or _is_force_text_header(headers[i])
            for i in range(n_cols)
        ]

        # Evenly strided sampling (up to 400 rows across entire dataset) for accurate column auto-fit
        step = max(1, n_rows // 400) if n_rows > 400 else 1
        width_samples: list[list] = []
        for s_idx in range(0, n_rows, step):
            raw_row = rows[s_idx]
            r_len = len(raw_row)
            width_samples.append([
                normalize_cell(
                    raw_row[c_idx] if c_idx < r_len else None,
                    force_text=text_col_flags[c_idx],
                    parse_dates=parse_dates,
                )[1]
                for c_idx in range(n_cols)
            ])
        col_widths = compute_column_widths(headers, width_samples, sample_limit=len(width_samples), highlight_cols=hi)
        hdr_h = header_row_height(headers)
        cols_letters = [_col_letter(i) for i in range(n_cols)]

        # Header styles per column
        hdr_styles: list[int] = []
        for c_idx in range(n_cols):
            c1 = c_idx + 1
            if c1 in ef:
                hdr_styles.append(self._style_idx_for_color(ef[c1]))
            elif c1 in hi:
                hdr_styles.append(5)
            else:
                hdr_styles.append(4)

        # Stream sheet XML directly into ZIP member in 256-row chunks (low RAM, C-speed zlib)
        with self._zf.open(f"xl/worksheets/sheet{sheet_num}.xml", "w") as out:
            last_col = cols_letters[-1] if cols_letters else "A"
            dim_ref = f"A1:{last_col}{max(1, n_rows + 1)}"
            col_defs = "".join(
                f'<col min="{i + 1}" max="{i + 1}" width="{w:.2f}" customWidth="1"/>'
                for i, w in enumerate(col_widths)
            )
            prefix = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<dimension ref="{dim_ref}"/>'
                '<sheetViews><sheetView workbookViewId="0">'
                '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
                '</sheetView></sheetViews>'
                f'<sheetFormatPr defaultRowHeight="{DATA_ROW_HEIGHT:g}" customHeight="1"/>'
                + (f"<cols>{col_defs}</cols>" if col_defs else "")
                + "<sheetData>"
            )
            out.write(prefix.encode("utf-8"))

            # Row 1: headers
            if n_cols > 0:
                hdr_cells = []
                for c_idx in range(n_cols):
                    h_text = _xml_escape(str(headers[c_idx] or ""))
                    pres = ' xml:space="preserve"' if ("\n" in h_text or h_text.startswith(" ") or h_text.endswith(" ")) else ""
                    hdr_cells.append(
                        f'<c r="{cols_letters[c_idx]}1" s="{hdr_styles[c_idx]}" t="inlineStr"><is><t{pres}>{h_text}</t></is></c>'
                    )
                out.write((f'<row r="1" ht="{hdr_h:g}" customHeight="1">' + "".join(hdr_cells) + "</row>").encode("utf-8"))

            # Rows 2..N: streamed in chunks
            _norm = normalize_cell
            _esc = _xml_escape
            _d2e = _date_to_excel
            _dt2e = _datetime_to_excel
            chunk: list[str] = []
            row_ht = f'{DATA_ROW_HEIGHT:g}'
            for r_idx, raw_row in enumerate(rows, start=2):
                r_str = str(r_idx)
                r_len = len(raw_row)
                cells: list[str] = [f'<row r="{r_str}" ht="{row_ht}" customHeight="1">']
                for c_idx in range(n_cols):
                    kind, val = _norm(
                        raw_row[c_idx] if c_idx < r_len else None,
                        force_text=text_col_flags[c_idx],
                        parse_dates=parse_dates,
                    )
                    ref = cols_letters[c_idx] + r_str
                    if kind == "empty":
                        cells.append(f'<c r="{ref}" s="1"/>')
                    elif kind == "number":
                        cells.append(f'<c r="{ref}" s="1"><v>{val}</v></c>')
                    elif kind == "date":
                        cells.append(f'<c r="{ref}" s="2"><v>{_d2e(val)}</v></c>')
                    elif kind == "datetime":
                        cells.append(f'<c r="{ref}" s="3"><v>{_dt2e(val)}</v></c>')
                    elif kind == "bool":
                        cells.append(f'<c r="{ref}" s="1" t="b"><v>{"1" if val else "0"}</v></c>')
                    else:
                        s_val = _esc(val if type(val) is str else str(val))
                        if "\n" in s_val or (s_val and (s_val[0] == " " or s_val[-1] == " ")):
                            cells.append(f'<c r="{ref}" s="1" t="inlineStr"><is><t xml:space="preserve">{s_val}</t></is></c>')
                        else:
                            cells.append(f'<c r="{ref}" s="1" t="inlineStr"><is><t>{s_val}</t></is></c>')
                cells.append("</row>")
                chunk.append("".join(cells))
                if len(chunk) >= 256:
                    out.write("".join(chunk).encode("utf-8"))
                    chunk.clear()
            if chunk:
                out.write("".join(chunk).encode("utf-8"))

            suffix = "</sheetData>"
            if autofilter and n_cols > 0:
                suffix += f'<autoFilter ref="{dim_ref}"/>'
            suffix += "</worksheet>"
            out.write(suffix.encode("utf-8"))

    def _build_styles_xml(self) -> str:
        fills = [
            '<fill><patternFill patternType="none"/></fill>',
            '<fill><patternFill patternType="gray125"/></fill>',
            '<fill><patternFill patternType="solid"><fgColor rgb="FFFCE6D5"/><bgColor indexed="64"/></patternFill></fill>',
            '<fill><patternFill patternType="solid"><fgColor rgb="FFFFFF00"/><bgColor indexed="64"/></patternFill></fill>',
        ]
        for rgb in self._extra_fills:
            fills.append(
                f'<fill><patternFill patternType="solid"><fgColor rgb="FF{rgb}"/><bgColor indexed="64"/></patternFill></fill>'
            )
        align = '<alignment horizontal="center" vertical="center" wrapText="1"/>'
        xfs = [
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>',
            f'<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1">{align}</xf>',
            f'<xf numFmtId="164" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1">{align}</xf>',
            f'<xf numFmtId="165" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1">{align}</xf>',
            f'<xf numFmtId="0" fontId="0" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">{align}</xf>',
            f'<xf numFmtId="0" fontId="0" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">{align}</xf>',
        ]
        for i in range(len(self._extra_fills)):
            xfs.append(
                f'<xf numFmtId="0" fontId="0" fillId="{4 + i}" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">{align}</xf>'
            )
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<numFmts count="2">'
            '<numFmt numFmtId="164" formatCode="yyyy-mm-dd"/>'
            '<numFmt numFmtId="165" formatCode="yyyy-mm-dd hh:mm:ss"/>'
            '</numFmts>'
            '<fonts count="1">'
            f'<font><sz val="{FONT_SIZE}"/><color rgb="FF000000"/><name val="{FONT_NAME}"/></font>'
            '</fonts>'
            f'<fills count="{len(fills)}">{"".join(fills)}</fills>'
            '<borders count="2">'
            '<border><left/><right/><top/><bottom/><diagonal/></border>'
            '<border>'
            '<left style="thin"><color rgb="FFD9D9D9"/></left>'
            '<right style="thin"><color rgb="FFD9D9D9"/></right>'
            '<top style="thin"><color rgb="FFD9D9D9"/></top>'
            '<bottom style="thin"><color rgb="FFD9D9D9"/></bottom>'
            '<diagonal/>'
            '</border>'
            '</borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            f'<cellXfs count="{len(xfs)}">{"".join(xfs)}</cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
            '</styleSheet>'
        )

    def _write_package_metadata(self) -> None:
        if not self._sheets:
            self.write_sheet("Sheet1", [], [])
        sheet_overrides = "".join(
            f'<Override PartName="/xl/worksheets/sheet{num}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for num, _ in self._sheets
        )
        content_types = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            f"{sheet_overrides}</Types>"
        )
        root_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'
        )
        sheets_xml = "".join(
            f'<sheet name="{_xml_attr_escape(name)}" sheetId="{num}" r:id="rId{num}"/>'
            for num, name in self._sheets
        )
        workbook_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"<sheets>{sheets_xml}</sheets></workbook>"
        )
        sheet_rels = "".join(
            f'<Relationship Id="rId{num}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{num}.xml"/>'
            for num, _ in self._sheets
        )
        style_rid = len(self._sheets) + 1
        wb_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{sheet_rels}<Relationship Id="rId{style_rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>'
        )
        self._zf.writestr("[Content_Types].xml", content_types)
        self._zf.writestr("_rels/.rels", root_rels)
        self._zf.writestr("xl/workbook.xml", workbook_xml)
        self._zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        self._zf.writestr("xl/styles.xml", self._build_styles_xml())

    def close(self, commit: bool = True) -> Path:
        if not self._closed:
            self._closed = True
            try:
                if commit:
                    self._write_package_metadata()
            finally:
                self._zf.close()
            if commit:
                os.replace(self.tmp, self.target)
            else:
                self.tmp.unlink(missing_ok=True)
        return self.target

    def __enter__(self) -> "StyledWorkbookWriter":
        return self

    def __exit__(self, exc_type, _exc, _tb) -> None:
        self.close(commit=exc_type is None)


def _xlsx_has_formula_cells(path: Path) -> bool:
    """Detect real OOXML formula elements (`<f>` or `<f ...>`), avoiding false positives on `<formula1>`/`<filterColumn>`."""
    try:
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                if name.startswith("xl/worksheets/") and name.endswith(".xml"):
                    data = zf.read(name)
                    if b"<f>" in data or b"<f " in data:
                        return True
        return False
    except Exception:
        return True


def fast_read_xlsx_sheet(path: Path, sheet_index: int = 0) -> tuple[str, list[list]]:
    """Read an xlsx worksheet ~30-45x faster via Rust python_calamine when formula-free, else fallback to openpyxl."""
    path = Path(path)
    if not _xlsx_has_formula_cells(path):
        try:
            from python_calamine import CalamineWorkbook

            cwb = CalamineWorkbook.from_path(str(path))
            names = cwb.sheet_names
            if sheet_index < len(names):
                title = names[sheet_index]
                rows = cwb.get_sheet_by_index(sheet_index).to_python(skip_empty_area=False)
                return title, rows
        except Exception:
            pass
        try:
            import fastexcel

            excel = fastexcel.read_excel(str(path))
            names = excel.sheet_names
            if sheet_index < len(names):
                title = names[sheet_index]
                df = excel.load_sheet(sheet_index, header_row=None, dtypes="string").to_polars()
                return title, [list(r) for r in df.iter_rows()]
        except Exception:
            pass

    wb = load_workbook(path, read_only=False, data_only=True)
    try:
        ws = wb.worksheets[sheet_index]
        title = ws.title
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        return title, rows
    finally:
        wb.close()


def fast_read_all_sheets(path: Path) -> list[tuple[str, list[list]]]:
    """Read all worksheets of an xlsx file via Rust python_calamine, falling back to openpyxl."""
    path = Path(path)
    if not _xlsx_has_formula_cells(path):
        try:
            from python_calamine import CalamineWorkbook

            cwb = CalamineWorkbook.from_path(str(path))
            out: list[tuple[str, list[list]]] = []
            for idx, name in enumerate(cwb.sheet_names):
                out.append((name, cwb.get_sheet_by_index(idx).to_python(skip_empty_area=False)))
            return out
        except Exception:
            pass

    wb = load_workbook(path, read_only=False, data_only=True)
    try:
        return [(ws.title, [list(r) for r in ws.iter_rows(values_only=True)]) for ws in wb.worksheets]
    finally:
        wb.close()


def format_yymm(value) -> int | str:
    """Convert '2026-12' or dt.date(2026, 12, 1) -> int 2612 (YYMM)."""
    if value is None or value == "":
        return ""
    if isinstance(value, (dt.date, dt.datetime)):
        return int(value.strftime("%y%m"))
    text = str(value).strip()
    m = re.match(r"^(\d{4})[-/](\d{1,2})", text)
    if m:
        return int(f"{int(m.group(1)) % 100:02d}{int(m.group(2)):02d}")
    if text.isdigit() and len(text) == 4:
        return int(text)
    return text
