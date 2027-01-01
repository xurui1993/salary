"""Official Fengshen rider activity dashboard (商对骑活动看板, Quark BI reportId=1834532) collector.

Collects three rider-level detail tables via Quark BI's read-only widget data API:
  1. 邀请活动明细 (骑手达标明细, mmhyj63vm_smgjec)
  2. 短线活动明细 (短线活动骑手圈选明细, 7qqxoh9n)
  3. 长线活动明细 (子活动_圈选骑手明细, mm4128jhe_bpakdp)
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import unicodedata
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from fengshen_bill import BillCollectionError, atomic_json

ACTIVITY_BOARD_REPORT_ID = 1834532
ACTIVITY_BOARD_SOURCE_URL = "https://a.ele.me/app/fnjp-gfe/fearow/index.html?resourceId=1834532#/fbi"
FBI_GET_REPORT_URL = "https://app2-edu.ele.me/kunkka-svr/fs/fbi/getReport"
QUARK_PAGE_DETAIL_URL = "https://quark.alibaba.com/fbi/.json?action=report/FbiPageAction&event_submit_doGetPageDetail=true"
QUARK_WIDGET_DATA_URL = "https://quark.alibaba.com/fbi/.json?action=report/WidgetAction&event_submit_doGetWidgetData=true"

HEADER_FILL_HEX = "FCE6D5"
HIGHLIGHT_FILL_HEX = "FFFF00"
BORDER_COLOR_ARGB = "FFD9D9D9"
HEADER_ROW_HEIGHT = 30
DATA_ROW_HEIGHT = 20
PAGE_SIZE = 5000
MAX_PAGES_PER_TABLE = 200

# Verified widget IDs, fallback names, and condition widget mappings on reportId=1834532.
TABLE_SPECS = {
    "invite": {
        "sheet": "邀请活动明细",
        "widget_id": "mmhyj63vm_smgjec",
        "widget_name": "骑手达标明细",
        "agency_cond": ("mmhyje3k6_y430y5", "multiselect"),
        "date_cond": None,
        "extra_conds": [],
    },
    "short": {
        "sheet": "短线活动明细",
        "widget_id": "7qqxoh9n",
        "widget_name": "短线活动骑手圈选明细",
        "agency_cond": ("3ep2xivf", "select"),
        "date_cond": ("mmc08qfk2_nrxs9c", "daterange"),
        "extra_conds": [("mmm7uq7mo_6hwzto", "0", "input")],  # bonus > 0
    },
    "long": {
        "sheet": "长线活动明细",
        "widget_id": "mm4128jhe_bpakdp",
        "widget_name": "子活动_圈选骑手明细",
        "agency_cond": ("mm412gzdm_fr8k5r", "select"),
        "date_cond": ("mmbzztpjb_eabjfa", "daterange"),
        "extra_conds": [],
    },
}

DEFAULT_HEADERS = {
    "invite": [
        "城市", "运力线", "战区", "城市(看板)", "子商id", "子商名称", "总商id", "总商名称",
        "邀请活动id", "活动状态", "邀请状态", "邀请时间", "活动开始日期", "活动结束日期",
        "任务活动id", "邀请人骑手id", "邀请人站点id", "邀请人站点名称", "被邀请人骑手id",
        "邀请人入职站点id", "邀请人入职站点名称", "总达标期数", "新人获得总奖励金额", "老人奖励总奖励金额",
    ],
    "short": [
        "城市", "courier_id", "completed_order_num", "bonus", "预估达成档位", "预估奖金",
        "activity_year", "bu_name", "city_name", "运力线", "代理商名称", "代理商id",
        "总商id", "总商名称", "team_id", "activity_id", "活动组id", "活动名称", "活动类型",
        "是否直连活动", "最后更新时间", "活动状态", "start_date", "end_date", "latest_clear_date",
    ],
    "long": [
        "城市", "运力线骑手id", "平台骑手id", "是否圈选骑手", "是否达标", "总奖励", "总积分",
        "active_day", "total_order_count", "activity_year", "bu_name", "city_name", "运力线",
        "活动形式", "代理商id", "代理商名称", "总商id", "总商名称", "team_id", "activity_id",
        "父活动id", "活动对象", "第几期", "活动名称", "活动状态", "活动类型", "活动开始日期", "活动结束日期",
    ],
}


def _display_width(value) -> int:
    width = 0
    for line in str("" if value is None else value).split("\n"):
        width = max(width, sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in line))
    return width


def _safe_cell(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    if not text:
        return ""
    # Convert <=15-digit pure integers or plain decimals to real numbers (General format)
    if text.isdigit():
        if len(text) <= 15 and (len(text) == 1 or not text.startswith("0")):
            return int(text)
        return text
    if _is_plain_number(text):
        digits_only = text.lstrip("+-").replace(".", "")
        if len(digits_only) <= 15 and not (text.lstrip("+-").startswith("0") and "." not in text):
            try:
                d = Decimal(text)
                return int(d) if d == d.to_integral_value() else float(d)
            except (InvalidOperation, ValueError):
                pass
    if text[:1] in ("=", "+", "@") or (text.startswith("-") and len(text) > 1):
        return "'" + text
    return text


def _is_plain_number(text: str) -> bool:
    try:
        v = float(text)
        return v == v and abs(v) != float("inf")
    except ValueError:
        return False


def _checksum(path: Path) -> str:
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _is_bonus_header(header: str) -> bool:
    h = str(header or "").strip().lower()
    return any(k in h for k in ("bonus", "奖金", "金额", "总奖励", "达标备注"))


def _style_sheet(
    ws,
    headers: list[str],
    rows: list[list],
    *,
    highlight_cols: set[int] | None = None,
    extra_fills: dict[int, str] | None = None,
):
    font = Font(name="微软雅黑", size=10, bold=False, color="FF000000")
    align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    thin = Side(style="thin", color=BORDER_COLOR_ARGB)
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    base_fill = PatternFill(start_color="FF" + HEADER_FILL_HEX, end_color="FF" + HEADER_FILL_HEX, fill_type="solid")
    hi_fill = PatternFill(start_color="FF" + HIGHLIGHT_FILL_HEX, end_color="FF" + HIGHLIGHT_FILL_HEX, fill_type="solid")
    extra_fill_objs = {
        col: PatternFill(start_color="FF" + rgb.lstrip("#"), end_color="FF" + rgb.lstrip("#"), fill_type="solid")
        for col, rgb in (extra_fills or {}).items()
    }
    if highlight_cols is None:
        highlight_cols = {idx for idx, h in enumerate(headers, start=1) if _is_bonus_header(h)}
    ws.append(headers)
    ws.row_dimensions[1].height = HEADER_ROW_HEIGHT
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(1, col_idx)
        cell.font = font
        cell.alignment = align
        cell.border = border
        if col_idx in extra_fill_objs:
            cell.fill = extra_fill_objs[col_idx]
        elif col_idx in highlight_cols:
            cell.fill = hi_fill
        else:
            cell.fill = base_fill
    widths = [_display_width(h) for h in headers]
    for row_idx, row in enumerate(rows, start=2):
        safe_row = [_safe_cell(row[i] if i < len(row) else "") for i in range(len(headers))]
        ws.append(safe_row)
        ws.row_dimensions[row_idx].height = DATA_ROW_HEIGHT
        for col_idx, val in enumerate(safe_row, start=1):
            cell = ws.cell(row_idx, col_idx)
            cell.font = font
            cell.alignment = align
            cell.border = border
            cell.number_format = "General"
            if row_idx <= 502 and col_idx <= len(widths):
                widths[col_idx - 1] = max(widths[col_idx - 1], _display_width(val))
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(1, len(rows) + 1)}"
    for col_idx, w in enumerate(widths, start=1):
        is_compact = (col_idx in highlight_cols or col_idx in extra_fill_objs) and headers[col_idx - 1] not in ("达标备注", "备注", "说明")
        cap = 20 if is_compact else 54
        ws.column_dimensions[get_column_letter(col_idx)].width = min(cap, max(10, int(w * 1.1) + 3))


def _write_receipt_sheet(ws, scope: dict, receipts: list[dict]):
    ws.append(["来源网址", ACTIVITY_BOARD_SOURCE_URL])
    ws.append(["筛选范围", json.dumps(scope, ensure_ascii=False)])
    ws.append([])
    ws.append(["商家编号", "范围", "表名", "日期范围", "数据行数", "处理结果", "说明"])
    for item in receipts:
        ws.append([
            item.get("business_id", ""),
            item.get("city", ""),
            item.get("table", ""),
            item.get("period", ""),
            item.get("row_count", 0),
            item.get("result", ""),
            item.get("message", ""),
        ])


class QuarkActivityBoardClient:
    """Read-only client for Fengshen's Quark BI 商对骑活动看板 (reportId=1834532)."""

    def __init__(self, fengshen_client, log=lambda msg: None):
        self.client = fengshen_client
        self.log = log
        self._ctx: dict | None = None

    def _ensure_context(self) -> dict:
        if self._ctx is not None:
            return self._ctx
        self.client.checkpoint()
        hdrs = {
            "Accept": "application/json",
            "Origin": "https://a.ele.me",
            "Referer": "https://a.ele.me/",
        }
        resp = self.client.session.get(
            FBI_GET_REPORT_URL,
            headers=hdrs,
            params={"reportId": ACTIVITY_BOARD_REPORT_ID},
            timeout=(10, 25),
        )
        if resp.status_code != 200:
            raise BillCollectionError(f"风神骑士活动看板入口获取失败（HTTP {resp.status_code}）")
        payload = resp.json()
        qurl = ((payload.get("data") or {}) if isinstance(payload, dict) else {}).get("url")
        if not qurl:
            raise BillCollectionError("风神骑士活动看板未返回访问地址，请检查登录状态和看板权限")
        # Establish Quark session cookies
        page_resp = self.client.session.get(qurl, timeout=(10, 30))
        if page_resp.status_code != 200:
            raise BillCollectionError(f"风神骑士活动看板页面加载失败（HTTP {page_resp.status_code}）")
        qs = parse_qs(urlparse(qurl).query)
        qparams = (qs.get("QUARK_PARAMS") or [""])[0]
        da_app = (qs.get("DA_APP_NAME") or [""])[0]
        qhdrs = {
            "Accept": "application/json",
            "Origin": "https://quark.alibaba.com",
            "Referer": qurl,
        }
        detail_resp = self.client.session.get(
            QUARK_PAGE_DETAIL_URL,
            headers=qhdrs,
            params={"id": ACTIVITY_BOARD_REPORT_ID, "QUARK_PARAMS": qparams, "DA_APP_NAME": da_app},
            timeout=(10, 30),
        )
        if detail_resp.status_code != 200:
            raise BillCollectionError(f"风神骑士活动看板配置读取失败（HTTP {detail_resp.status_code}）")
        detail_json = detail_resp.json()
        if not detail_json.get("success"):
            raise BillCollectionError(f"风神骑士活动看板配置异常：{detail_json.get('message') or '未知错误'}")
        vm = (detail_json.get("data") or {}).get("viewModule") or {}
        token = (vm.get("auth") or {}).get("reportIdToken")
        meta_time = vm.get("gmtModified")
        widgets = vm.get("widgets") or []
        by_wid = {w.get("widgetId"): w for w in widgets if isinstance(w, dict) and w.get("widgetId")}
        by_name = {}
        for w in widgets:
            if isinstance(w, dict) and w.get("type") == "default" and w.get("name"):
                by_name[w["name"]] = w
        self._ctx = {
            "qurl": qurl,
            "qparams": qparams,
            "da_app": da_app,
            "qhdrs": qhdrs,
            "token": token,
            "meta_time": meta_time,
            "by_wid": by_wid,
            "by_name": by_name,
        }
        return self._ctx

    def fetch_table(
        self,
        table_key: str,
        *,
        agency_id: str,
        start_date: str | None = None,
        end_date: str | None = None,
        extra_filters: bool = True,
    ) -> tuple[list[str], list[dict[str, str]]]:
        """Fetch all rows of one table in 商对骑活动看板 for the given agency and optional date range."""
        spec = TABLE_SPECS[table_key]
        ctx = self._ensure_context()
        widget = ctx["by_wid"].get(spec["widget_id"]) or ctx["by_name"].get(spec["widget_name"])
        if not widget:
            raise BillCollectionError(f"骑士活动看板未找到组件：{spec['widget_name']}")
        wcfg = json.loads(widget.get("widgetConfig") or "{}")
        dc = (wcfg.get("dataConfig") or [{}])[0]
        ds_id = (dc.get("selectedDatasets") or [{}])[0].get("datasetId")
        qid = dc.get("guid")
        fields_map = {
            f["guid"]: (f.get("caption") or f.get("alias") or f.get("name") or f.get("column") or f["guid"])
            for f in (dc.get("fields") or [])
            if isinstance(f, dict) and f.get("guid")
        }
        guids = [g for a in (dc.get("areas") or []) for g in (a.get("fields") or [])]
        if not ds_id or not qid or not guids:
            raise BillCollectionError(f"骑士活动看板组件结构变化：{spec['widget_name']}")

        conds = []
        ag_cid, ag_vtype = spec["agency_cond"]
        conds.append({"id": ag_cid, "value": [str(agency_id)], "valueType": ag_vtype})
        if spec["date_cond"] and start_date and end_date:
            dt_cid, dt_vtype = spec["date_cond"]
            conds.append({"id": dt_cid, "value": [str(start_date), str(end_date)], "valueType": dt_vtype})
        if extra_filters:
            for ec_id, ec_val, ec_vtype in spec["extra_conds"]:
                conds.append({"id": ec_id, "value": ec_val, "valueType": ec_vtype})

        cols: list[str] = []
        records: list[dict[str, str]] = []
        offset = 0
        total = None
        for page_idx in range(1, MAX_PAGES_PER_TABLE + 1):
            self.client.checkpoint()
            cfgs = [
                {"datasetGuid": ds_id, "type": "field", "config": {"guids": guids}},
                {"datasetGuid": ds_id, "type": "pagination", "config": {"limit": PAGE_SIZE, "offset": offset}},
            ] + [{"datasetGuid": ds_id, "type": "condition", "config": c} for c in conds]
            body = {
                "reportId": ACTIVITY_BOARD_REPORT_ID,
                "widgetId": widget["widgetId"],
                "queryId": qid,
                "dataType": "table",
                "reportIdToken": ctx["token"],
                "metaTime": ctx["meta_time"],
                "configs": cfgs,
            }
            resp = self.client.session.post(
                QUARK_WIDGET_DATA_URL,
                headers={**ctx["qhdrs"], "Content-Type": "application/json"},
                params={"QUARK_PARAMS": ctx["qparams"], "DA_APP_NAME": ctx["da_app"], "_": "fbi-common-table"},
                json={"params": body},
                timeout=(10, 45),
            )
            if resp.status_code != 200:
                raise BillCollectionError(f"骑士活动看板数据读取失败（{spec['sheet']}，HTTP {resp.status_code}）")
            rj = resp.json()
            if not rj.get("success"):
                raise BillCollectionError(f"骑士活动看板查询失败（{spec['sheet']}）：{rj.get('message') or '未知错误'}")
            val_list = (rj.get("data") or {}).get("value") or []
            if not val_list:
                break
            v0 = val_list[0]
            if not cols:
                cols = [fields_map.get((cm.get("field") or {}).get("guid"), "?") for cm in (v0.get("columnMeta") or [])]
            if total is None and isinstance(v0.get("count"), int):
                total = v0["count"]
            batch = v0.get("data") or []
            for raw_row in batch:
                records.append({cols[i]: ("" if raw_row[i] is None else str(raw_row[i])) for i in range(min(len(cols), len(raw_row)))})
            offset += len(batch)
            if not batch or (total is not None and offset >= total) or len(batch) < PAGE_SIZE:
                break
            self.log(f"[下载] {spec['sheet']}：已读取第 {page_idx} 页，共 {len(records)}/{total or '?'} 条")
        return cols, records

    def collect_workbook(
        self,
        raw: Path,
        *,
        city: str,
        agency_id: str,
        start: str,
        end: str,
    ) -> Path:
        """Collect all 3 activity tables into one multi-sheet workbook for a city and date range."""
        raw = Path(raw)
        raw.mkdir(parents=True, exist_ok=True)
        scope = {
            "kind": "rider_activity_detail",
            "city": city,
            "agency_id": str(agency_id),
            "start": start,
            "end": end,
        }
        atomic_json(raw / "scope.json", scope)
        wb = Workbook()
        # Remove default sheet; we add our 3 data sheets + receipt sheet
        wb.remove(wb.active)
        receipts = []
        total_rows = 0

        for key in ("invite", "short", "long"):
            spec = TABLE_SPECS[key]
            period_label = "全量（不限邀请日期）" if key == "invite" else f"{start} 至 {end}"
            self.log(f"[下载] {city} {spec['sheet']}（{period_label}）...")
            cols, records = self.fetch_table(
                key,
                agency_id=str(agency_id),
                start_date=None if key == "invite" else start,
                end_date=None if key == "invite" else end,
            )
            # Prepend '城市' column if not already first
            if cols:
                headers = ["城市"] + [f"{c}(看板)" if c == "城市" else c for c in cols]
                rows = [[city] + [rec.get(c, "") for c in cols] for rec in records]
            else:
                headers = DEFAULT_HEADERS[key]
                rows = []
            ws = wb.create_sheet(title=spec["sheet"])
            _style_sheet(ws, headers, rows)
            total_rows += len(rows)
            receipts.append({
                "business_id": str(agency_id),
                "city": city,
                "table": spec["sheet"],
                "period": period_label,
                "row_count": len(rows),
                "result": "已导出",
                "message": "短线活动已过滤奖金>0" if key == "short" else "",
            })

        ws_rcpt = wb.create_sheet(title="采集记录")
        _write_receipt_sheet(ws_rcpt, scope, receipts)

        output = raw / "result.xlsx"
        temporary = raw / "result.xlsx.part"
        wb.save(temporary)
        wb.close()
        os.replace(temporary, output)
        atomic_json(raw / "result.json", {
            "rows": total_rows,
            "bytes": output.stat().st_size,
            "sha256": _checksum(output),
            "scope": scope,
        })
        return output


def merge_rider_activity_workbooks(sources: list[Path], target: Path, scope: dict) -> dict:
    """Merge multiple city rider_activity_detail workbooks into one multi-city summary workbook."""
    sources = [Path(s) for s in sources]
    if len(sources) < 2:
        raise BillCollectionError("骑士活动明细汇总至少需要两个城市文件")
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    sheet_names = [TABLE_SPECS[k]["sheet"] for k in ("invite", "short", "long")]
    merged_headers: dict[str, list[str]] = {}
    merged_rows: dict[str, list[list]] = {name: [] for name in sheet_names}

    for src in sources:
        if src.is_symlink() or not src.is_file():
            raise BillCollectionError("骑士活动明细城市文件不可用，未生成汇总")
        wb = load_workbook(src, read_only=True, data_only=True)
        try:
            for name in sheet_names:
                if name not in wb.sheetnames:
                    continue
                ws = wb[name]
                it = ws.iter_rows(values_only=True)
                hdr = next(it, None)
                if not hdr:
                    continue
                hdr_list = [str(v or "").strip() for v in hdr]
                if name not in merged_headers:
                    merged_headers[name] = hdr_list
                elif merged_headers[name] != hdr_list:
                    raise BillCollectionError(f"多城市骑士活动明细「{name}」表头不一致，未生成汇总")
                for row in it:
                    vals = ["" if v is None else str(v) for v in row]
                    if any(vals):
                        merged_rows[name].append(vals)
        finally:
            wb.close()

    out_wb = Workbook()
    out_wb.remove(out_wb.active)
    receipts = []
    total_rows = 0
    for key in ("invite", "short", "long"):
        name = TABLE_SPECS[key]["sheet"]
        hdrs = merged_headers.get(name) or DEFAULT_HEADERS[key]
        rows = merged_rows[name]
        ws = out_wb.create_sheet(title=name)
        _style_sheet(ws, hdrs, rows)
        total_rows += len(rows)
        receipts.append({
            "business_id": scope.get("商家编号", ""),
            "city": "多城市",
            "table": name,
            "period": scope.get("日期范围", ""),
            "row_count": len(rows),
            "result": "已汇总",
            "message": f"合并 {len(sources)} 个城市",
        })
    ws_rcpt = out_wb.create_sheet(title="采集记录")
    _write_receipt_sheet(ws_rcpt, scope, receipts)

    temporary = target.with_name(target.name + ".part")
    out_wb.save(temporary)
    out_wb.close()
    os.replace(temporary, target)
    return {"rows": total_rows, "sources": len(sources)}
