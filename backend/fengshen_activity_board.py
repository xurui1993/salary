"""Official Fengshen rider activity dashboard (商对骑活动看板, Quark BI reportId=1834532) collector.

Produces up to 5 unified, streamlined sheets (NO 采集记录 sheet):
  1. 邀请活动明细 — 30 cols (A-R orange + S-V yellow 发放月份/达标期数/奖励金额 + W-AD blue ID/Lanorange);
                    month-filtered mode reconciles 1:1 with Fengshen monthly UB bill + includes month 未达标 rows
  2. 短线活动明细 — streamlined 18 cols with 发放月份 (YYMM), 奖金, 备注 (直连 vs 计入月度账单)
  3. 长线活动明细 — streamlined 20 cols with 发放月份 (YYMM), 总奖励, 备注
  4. 风神线上拉线 — 13 cols (only in month-filtered mode and when non-empty), UB bill rows of matched invite riders
  5. 线下内推     — 12 cols from Lanorange archive (synced with all-months / month-filtered scope)

Uses fast `xlsxwriter` streaming writes, Rust `python_calamine` reads, task-level shared Quark BI auth & short cache,
15-min shared monthly UB JSON cache, and concurrent live invite/template fetches.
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

from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from fengshen_bill import (
    AuthenticationRequired,
    BillCollectionError,
    atomic_json,
    login_rejection,
    transient_payload_error,
)
from fengshen_excel_fast import (
    StyledWorkbookWriter,
    fast_read_all_sheets,
    format_yymm,
)
from fengshen_merchant_exports import (
    HEADERS as INVITATION_HEADERS,
    INVITATION_HIGHLIGHT_COLS,
    _numeric_cell_value,
    _ordered_rules,
    clean_invited_name,
    invitation_rows_for_record,
)
from fengshen_invite_enrichment import (
    INVITATION_ENRICH_FILLS,
    OFFLINE_REFERRAL_HEADERS,
    OFFLINE_REFERRAL_SHEET_TITLE,
)
from fengshen_activity_trace import (
    ONLINE_PUSH_HEADERS,
    ONLINE_PUSH_HIGHLIGHT_COLS,
    ONLINE_PUSH_SHEET_TITLE,
)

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
    "invite": list(INVITATION_HEADERS),
    "short": [
        "城市", "骑手ID", "骑手姓名", "站点ID", "活动ID", "活动名称", "活动类型",
        "是否直连活动", "活动状态", "开始日期", "结束日期", "结算日期",
        "完单量", "发放月份", "奖金", "预估达成档位", "预估奖金", "备注",
    ],
    "long": [
        "城市", "运力线骑手ID", "平台骑手ID", "骑手姓名", "站点ID", "父活动ID", "活动ID",
        "第几期", "活动名称", "活动类型", "活动状态", "活动开始日期", "活动结束日期",
        "是否达标", "有效出勤天数", "总完单量", "总积分", "发放月份", "总奖励", "备注",
    ],
}
SHEET_HIGHLIGHT_COLS = {
    "邀请活动明细": set(INVITATION_HIGHLIGHT_COLS),
    "短线活动明细": {14, 15, 17, 18},
    "长线活动明细": {18, 19, 20},
}
SHEET_EXTRA_FILLS = {
    "邀请活动明细": dict(INVITATION_ENRICH_FILLS),
}


def _display_width(value) -> int:
    width = 0
    for line in str("" if value is None else value).split("\n"):
        width = max(width, sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in line))
    return width


def _is_plain_number(text: str) -> bool:
    try:
        v = float(text)
        return v == v and abs(v) != float("inf")
    except ValueError:
        return False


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


def _checksum(path: Path) -> str:
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _is_bonus_header(header: str) -> bool:
    h = str(header or "").strip().lower()
    return any(k in h for k in ("bonus", "奖金", "金额", "总奖励", "达标备注", "发放月份", "达标期数", "备注"))


def _style_sheet(
    ws,
    headers: list[str],
    rows: list[list],
    *,
    highlight_cols: set[int] | None = None,
    extra_fills: dict[int, str] | None = None,
):
    """Legacy openpyxl sheet styler retained for backwards-compatible callers/tests."""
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
        cap = 24 if is_compact else 50
        ws.column_dimensions[get_column_letter(col_idx)].width = min(cap, max(10, int(w * 1.1) + 3))


def _months_in_range(start: str, end: str) -> set[str]:
    d1 = dt.date.fromisoformat(start[:10])
    d2 = dt.date.fromisoformat(end[:10])
    out: set[str] = set()
    cur = d1.replace(day=1)
    end_first = d2.replace(day=1)
    while cur <= end_first:
        out.add(cur.strftime("%Y-%m"))
        cur = dt.date(cur.year + (1 if cur.month == 12 else 0), 1 if cur.month == 12 else cur.month + 1, 1)
    return out


class QuarkActivityBoardClient:
    """Read-only client for Fengshen's Quark BI 商对骑活动看板 (reportId=1834532)."""

    _RETRYABLE_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})

    def __init__(self, fengshen_client, log=lambda msg: None):
        self.client = fengshen_client
        self.log = log
        self._ctx: dict | None = None

    def _http_request(self, method: str, url: str, *, desc: str, attempts: int = 3, **kwargs):
        import requests

        last_status = None
        for attempt in range(attempts):
            if attempt:
                wait_s = min(6.0, 1.5 * (2 ** (attempt - 1)))
                cancelled = getattr(self.client, "cancelled", None)
                if cancelled is not None:
                    cancelled.wait(wait_s)
            self.client.checkpoint()
            try:
                fn = self.client.session.get if method == "GET" else self.client.session.post
                resp = fn(url, **kwargs)
            except requests.RequestException:
                if attempt < attempts - 1:
                    continue
                raise BillCollectionError(f"{desc}连接失败或超时，请稍后重试") from None
            if resp.status_code == 401:
                raise AuthenticationRequired("风神骑士活动看板登录已失效，请重新登录")
            if resp.status_code in self._RETRYABLE_STATUSES:
                last_status = resp.status_code
                if attempt < attempts - 1:
                    continue
                raise BillCollectionError(f"{desc}失败（HTTP {last_status}）")
            if resp.status_code != 200:
                raise BillCollectionError(f"{desc}失败（HTTP {resp.status_code}）")
            return resp
        raise BillCollectionError(f"{desc}失败")

    def _ensure_context(self) -> dict:
        if self._ctx is not None:
            return self._ctx
        self.client.checkpoint()
        hdrs = {
            "Accept": "application/json",
            "Origin": "https://a.ele.me",
            "Referer": "https://a.ele.me/",
        }
        resp = self._http_request(
            "GET",
            FBI_GET_REPORT_URL,
            desc="风神骑士活动看板入口获取",
            headers=hdrs,
            params={"reportId": ACTIVITY_BOARD_REPORT_ID},
            timeout=(10, 25),
        )
        try:
            payload = resp.json()
        except ValueError:
            raise BillCollectionError("风神骑士活动看板入口响应格式异常") from None
        qurl = ((payload.get("data") or {}) if isinstance(payload, dict) else {}).get("url")
        if not qurl:
            raise BillCollectionError("风神骑士活动看板未返回访问地址，请检查登录状态和看板权限")
        self._http_request("GET", qurl, desc="风神骑士活动看板页面加载", timeout=(10, 30))
        qs = parse_qs(urlparse(qurl).query)
        qparams = (qs.get("QUARK_PARAMS") or [""])[0]
        da_app = (qs.get("DA_APP_NAME") or [""])[0]
        qhdrs = {
            "Accept": "application/json",
            "Origin": "https://quark.alibaba.com",
            "Referer": qurl,
        }
        detail_resp = self._http_request(
            "GET",
            QUARK_PAGE_DETAIL_URL,
            desc="风神骑士活动看板配置读取",
            headers=qhdrs,
            params={"id": ACTIVITY_BOARD_REPORT_ID, "QUARK_PARAMS": qparams, "DA_APP_NAME": da_app},
            timeout=(10, 30),
        )
        try:
            detail_json = detail_resp.json()
        except ValueError:
            raise BillCollectionError("风神骑士活动看板配置响应格式异常") from None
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
            rj = None
            for attempt in range(3):
                if attempt:
                    cancelled = getattr(self.client, "cancelled", None)
                    if cancelled is not None:
                        cancelled.wait(min(6.0, 1.5 * attempt))
                    self.client.checkpoint()
                resp = self._http_request(
                    "POST",
                    QUARK_WIDGET_DATA_URL,
                    desc=f"骑士活动看板数据读取（{spec['sheet']}）",
                    headers={**ctx["qhdrs"], "Content-Type": "application/json"},
                    params={"QUARK_PARAMS": ctx["qparams"], "DA_APP_NAME": ctx["da_app"], "_": "fbi-common-table"},
                    json={"params": body},
                    timeout=(10, 45),
                )
                try:
                    rj = resp.json()
                except ValueError:
                    if attempt < 2:
                        continue
                    raise BillCollectionError(f"骑士活动看板返回格式异常（{spec['sheet']}）") from None
                if isinstance(rj, dict) and login_rejection(rj):
                    raise AuthenticationRequired("风神骑士活动看板登录已失效，请重新登录")
                if isinstance(rj, dict) and rj.get("success"):
                    break
                if isinstance(rj, dict) and transient_payload_error(rj) and attempt < 2:
                    continue
                raise BillCollectionError(
                    f"骑士活动看板查询失败（{spec['sheet']}）：{(rj or {}).get('message') or '未知错误'}"
                )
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
        all_months: bool = True,
        include_separation: bool | None = False,
        cache=None,
    ) -> Path:
        """Collect up to 5 streamlined activity sheets (NO 采集记录) via fast xlsxwriter.

        - 邀请活动明细: 30-col schema (A-R orange + S-V yellow + W-AD blue ID/Lanorange);
                        in month-filtered mode reconciles 1:1 with Fengshen UB bill + month 未达标 rows
        - 短线活动明细: streamlined 18 cols with 发放月份 (YYMM), 奖金, 备注
        - 长线活动明细: streamlined 20 cols with 发放月份 (YYMM), 总奖励, 备注
        - 风神线上拉线: 13 cols (month-filtered mode only, omitted if empty)
        - 线下内推:     12 cols from Lanorange archive (when enrichment_ctx is available)
        """
        from fengshen_activity_trace import (
            SETTLEMENT_LAG_DAYS,
            _dec,
            _fetch_team_invite_records,
            _is_direct_wallet_activity,
            _parse_loose_date,
            reconcile_month_invites_with_ub,
        )

        raw = Path(raw)
        raw.mkdir(parents=True, exist_ok=True)
        scope = {
            "kind": "rider_activity_detail",
            "city": city,
            "agency_id": str(agency_id),
            "start": start,
            "end": end,
            "all_months": bool(all_months),
        }
        atomic_json(raw / "scope.json", scope)
        target_months = None if all_months else _months_in_range(start, end)
        agency_str = str(agency_id)

        # 1. 邀请活动明细 — fetch live records BEFORE Quark BI touches session
        self.log(f"[下载] {city} 邀请活动明细（30列统一口径）...")
        live_recs, tpl_map = [], (cache.templates if cache is not None else {})
        try:
            self.client.select_city(agency_str)
            live_recs, tpl_map = _fetch_team_invite_records(self.client, agency_str, self.log, cache=cache)
        except Exception as exc:
            self.log(f"[下载] {city} 线上拉新实时记录读取失败：{exc}")

        names: dict[str, str] = {}
        for rec in live_recs:
            if not isinstance(rec, dict) or rec.get("templateId") is None:
                continue
            er_id = str(rec.get("invitingParticipantId") or "").strip()
            ee_id = str(rec.get("invitedParticipantId") or "").strip()
            er_n = clean_invited_name(rec.get("invitingParticipantName"))
            ee_n = clean_invited_name(rec.get("invitedName"))
            if er_id and er_n:
                names.setdefault(er_id, er_n)
            if ee_id and ee_n:
                names.setdefault(ee_id, ee_n)

        invite_rows: list[list] = []
        online_push_rows: list[list] = []
        if target_months is not None:
            for ym in sorted(target_months):
                m_inv, m_push, _ = reconcile_month_invites_with_ub(
                    city=city,
                    agency_id=agency_str,
                    month=ym,
                    client=self.client,
                    live_recs=live_recs,
                    tpl_map=tpl_map,
                    include_separation=include_separation,
                    cache=cache,
                    log=self.log,
                )
                invite_rows.extend(m_inv)
                online_push_rows.extend(m_push)
        else:
            for rec in live_recs:
                if not isinstance(rec, dict) or rec.get("templateId") is None:
                    continue
                tid = str(rec["templateId"])
                invite_rows.extend(
                    invitation_rows_for_record(rec, city=city, template=tpl_map.get(tid), target_months=None)
                )

        # Widen Quark BI query start windows (date_cond filters on 活动开始日期!)
        start_d = dt.date.fromisoformat(start[:10])
        end_d = dt.date.fromisoformat(end[:10])
        if all_months:
            short_q_start = min(start_d - dt.timedelta(days=25), end_d - dt.timedelta(days=150)).isoformat()
            long_q_start = min(start_d - dt.timedelta(days=65), end_d - dt.timedelta(days=180)).isoformat()
        else:
            short_q_start = (start_d - dt.timedelta(days=25)).isoformat()
            long_q_start = (start_d - dt.timedelta(days=65)).isoformat()

        # 2 & 3. 短线 + 长线活动明细: parallelize when both are cold (cuts all-months latency ~40%)
        self.log(f"[下载] {city} 短线与长线活动明细...")
        if cache is not None:
            import requests as _requests
            from concurrent.futures import ThreadPoolExecutor

            short_key = (short_q_start, end)
            long_key = (agency_str, long_q_start, end)
            both_cold = (
                short_key not in cache.short_cache
                and long_key not in cache.long_cache
                and isinstance(getattr(self.client, "session", None), _requests.Session)
                and callable(getattr(self.client, "clone_read_only_client", None))
            )
            if both_cold:
                ctx = self._ensure_context()

                def _fetch_par(t_key: str, s_date: str):
                    cloned = self.client.clone_read_only_client()
                    try:
                        b = QuarkActivityBoardClient(cloned, log=self.log)
                        b._ctx = ctx
                        _, r_rows = b.fetch_table(t_key, agency_id=agency_str, start_date=s_date, end_date=end)
                        return r_rows
                    finally:
                        cloned.close()

                with ThreadPoolExecutor(max_workers=2, thread_name_prefix="fs-act-sl") as pool:
                    f_s = pool.submit(_fetch_par, "short", short_q_start)
                    f_l = pool.submit(_fetch_par, "long", long_q_start)
                    raw_short = f_s.result()
                    raw_long = f_l.result()
                with cache._lock:
                    cache.short_cache[short_key] = raw_short
                    cache.long_cache[long_key] = raw_long
            else:
                raw_short = cache.fetch_short(self.client, agency_str, short_q_start, end, self.log)
                raw_long = cache.fetch_long(self.client, agency_str, long_q_start, end, self.log)
        else:
            _, raw_short = self.fetch_table("short", agency_id=agency_str, start_date=short_q_start, end_date=end)
            _, raw_long = self.fetch_table("long", agency_id=agency_str, start_date=long_q_start, end_date=end)

        short_rows: list[list] = []
        for row in raw_short:
            r_ag = str(row.get("代理商id") or "").strip()
            if r_ag and r_ag != agency_str:
                continue
            bonus_dec = _dec(row.get("bonus"))
            if bonus_dec <= 0:
                continue
            clear_d = _parse_loose_date(row.get("latest_clear_date"))
            end_d = _parse_loose_date(row.get("end_date"))
            ref_d = clear_d if clear_d is not None else (end_d + dt.timedelta(days=SETTLEMENT_LAG_DAYS) if end_d else None)
            if target_months is not None and (ref_d is None or ref_d.strftime("%Y-%m") not in target_months):
                continue
            rid = str(row.get("courier_id") or "").strip()
            direct_flag = str(row.get("是否直连活动") or "").strip()
            remark = "直连钱包（不计入月度账单）" if _is_direct_wallet_activity(direct_flag) else "计入月度账单"
            short_rows.append([
                city,
                rid,
                str(row.get("骑手姓名") or row.get("courier_name") or "").strip() or names.get(rid, ""),
                str(row.get("team_id") or ""),
                str(row.get("activity_id") or ""),
                str(row.get("活动名称") or ""),
                str(row.get("活动类型") or ""),
                direct_flag,
                str(row.get("活动状态") or ""),
                str(row.get("start_date") or ""),
                str(row.get("end_date") or ""),
                str(row.get("latest_clear_date") or ""),
                row.get("completed_order_num") or 0,
                format_yymm(ref_d) if ref_d else "",
                row.get("bonus") or 0,
                str(row.get("预估达成档位") or ""),
                row.get("预估奖金") or 0,
                remark,
            ])

        long_rows: list[list] = []
        for row in raw_long:
            r_ag = str(row.get("代理商id") or "").strip()
            if r_ag and r_ag != agency_str:
                continue
            reward_dec = _dec(row.get("总奖励"))
            if reward_dec <= 0:
                continue
            end_d = _parse_loose_date(row.get("活动结束日期"))
            settle_d = end_d + dt.timedelta(days=SETTLEMENT_LAG_DAYS) if end_d else None
            if target_months is not None and (settle_d is None or settle_d.strftime("%Y-%m") not in target_months):
                continue
            rid1 = str(row.get("运力线骑手id") or "").strip()
            rid2 = str(row.get("平台骑手id") or "").strip()
            long_rows.append([
                city,
                rid1,
                rid2,
                names.get(rid1, "") or names.get(rid2, ""),
                str(row.get("team_id") or ""),
                str(row.get("父活动id") or ""),
                str(row.get("activity_id") or ""),
                str(row.get("第几期") or ""),
                str(row.get("活动名称") or ""),
                str(row.get("活动类型") or ""),
                str(row.get("活动状态") or ""),
                str(row.get("活动开始日期") or "")[:10],
                str(row.get("活动结束日期") or "")[:10],
                str(row.get("是否达标") or ""),
                row.get("active_day") or 0,
                row.get("total_order_count") or 0,
                row.get("总积分") or 0,
                format_yymm(settle_d) if settle_d else "",
                row.get("总奖励") or 0,
                "计入月度账单",
            ])

        offline_rows = None
        if cache is not None and cache.enrichment_ctx is not None:
            if invite_rows:
                invite_rows = cache.enrichment_ctx.enrich_rows(invite_rows, city=city, agency_id=agency_str)
            offline_rows = cache.enrichment_ctx.get_offline_referrals(city=city, target_months=target_months)

        output = raw / "result.xlsx"
        sheet_data = [
            ("邀请活动明细", DEFAULT_HEADERS["invite"], invite_rows, SHEET_HIGHLIGHT_COLS.get("邀请活动明细", set()), SHEET_EXTRA_FILLS.get("邀请活动明细", {})),
            ("短线活动明细", DEFAULT_HEADERS["short"], short_rows, SHEET_HIGHLIGHT_COLS.get("短线活动明细", set()), {}),
            ("长线活动明细", DEFAULT_HEADERS["long"], long_rows, SHEET_HIGHLIGHT_COLS.get("长线活动明细", set()), {}),
        ]
        if online_push_rows:
            sheet_data.append((ONLINE_PUSH_SHEET_TITLE, ONLINE_PUSH_HEADERS, online_push_rows, set(ONLINE_PUSH_HIGHLIGHT_COLS), {}))
        if offline_rows is not None:
            sheet_data.append((OFFLINE_REFERRAL_SHEET_TITLE, OFFLINE_REFERRAL_HEADERS, offline_rows, set(), {}))

        with StyledWorkbookWriter(output) as writer:
            for sname, hdrs, srows, hi_cols, ex_fills in sheet_data:
                writer.write_sheet(
                    sname,
                    hdrs,
                    srows,
                    highlight_cols=hi_cols,
                    extra_fills=ex_fills,
                    parse_dates=True,
                    autofilter=True,
                )
        total_rows = (
            len(invite_rows)
            + len(short_rows)
            + len(long_rows)
            + len(online_push_rows)
            + (len(offline_rows) if offline_rows is not None else 0)
        )
        atomic_json(raw / "result.json", {
            "rows": total_rows,
            "online_push_rows": len(online_push_rows),
            "offline_rows": len(offline_rows) if offline_rows is not None else 0,
            "bytes": output.stat().st_size,
            "sha256": _checksum(output),
            "scope": scope,
        })
        return output


def _offline_date_sort_key(value) -> str:
    if value is None or value == "":
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d")
    return str(value).strip()[:10]


def merge_rider_activity_workbooks(sources: list[Path], target: Path, scope: dict) -> dict:
    """Merge multiple city rider_activity_detail workbooks into one multi-city workbook (NO 采集记录 sheet)."""
    sources = [Path(s) for s in sources]
    if len(sources) < 2:
        raise BillCollectionError("骑士活动明细汇总至少需要两个城市文件")
    target = Path(target)
    sheet_names = [TABLE_SPECS[k]["sheet"] for k in ("invite", "short", "long")]
    merged_headers: dict[str, list[str]] = {}
    merged_rows: dict[str, list[list]] = {name: [] for name in sheet_names}
    merged_online_push: list[list] = []
    has_offline_sheet = False
    merged_offline: list[list] = []

    for src in sources:
        if src.is_symlink() or not src.is_file():
            raise BillCollectionError("骑士活动明细城市文件不可用，未生成汇总")
        sheets = dict(fast_read_all_sheets(src))
        for name in sheet_names:
            rows = sheets.get(name)
            if not rows:
                continue
            hdr_list = [str(v or "").strip() for v in rows[0]]
            if name not in merged_headers:
                merged_headers[name] = hdr_list
            elif merged_headers[name] != hdr_list:
                raise BillCollectionError(f"多城市骑士活动明细「{name}」表头不一致，未生成汇总")
            for row in rows[1:]:
                if any(v not in (None, "") for v in row):
                    merged_rows[name].append(list(row))

        push_rows = sheets.get(ONLINE_PUSH_SHEET_TITLE)
        if push_rows:
            push_hdr = [str(v or "").strip() for v in push_rows[0]]
            if push_hdr != ONLINE_PUSH_HEADERS:
                raise BillCollectionError(f"多城市骑士活动明细「{ONLINE_PUSH_SHEET_TITLE}」表头不一致，未生成汇总")
            for row in push_rows[1:]:
                values = list(row[:len(ONLINE_PUSH_HEADERS)])
                if len(values) < len(ONLINE_PUSH_HEADERS):
                    values += [""] * (len(ONLINE_PUSH_HEADERS) - len(values))
                if any(v not in (None, "") for v in values):
                    merged_online_push.append(values)

        off_rows = sheets.get(OFFLINE_REFERRAL_SHEET_TITLE)
        if off_rows:
            has_offline_sheet = True
            off_hdr = [str(v or "").strip() for v in off_rows[0]]
            if off_hdr != OFFLINE_REFERRAL_HEADERS:
                raise BillCollectionError(f"多城市骑士活动明细「{OFFLINE_REFERRAL_SHEET_TITLE}」表头不一致，未生成汇总")
            for row in off_rows[1:]:
                values = list(row[:len(OFFLINE_REFERRAL_HEADERS)])
                if len(values) < len(OFFLINE_REFERRAL_HEADERS):
                    values += [""] * (len(OFFLINE_REFERRAL_HEADERS) - len(values))
                if any(v not in (None, "") for v in values):
                    merged_offline.append(values)

    if has_offline_sheet:
        merged_offline.sort(key=lambda r: (_offline_date_sort_key(r[2]), str(r[3] or "")), reverse=True)

    total_rows = 0
    with StyledWorkbookWriter(target) as writer:
        for key in ("invite", "short", "long"):
            name = TABLE_SPECS[key]["sheet"]
            hdrs = merged_headers.get(name) or DEFAULT_HEADERS[key]
            rows = merged_rows[name]
            hi = SHEET_HIGHLIGHT_COLS.get(name)
            ef = SHEET_EXTRA_FILLS.get(name, {})
            if hi is None or (len(hdrs) != len(DEFAULT_HEADERS[key])):
                hi = {idx for idx, h in enumerate(hdrs, start=1) if _is_bonus_header(h)}
                ef = {}
            writer.write_sheet(name, hdrs, rows, highlight_cols=hi, extra_fills=ef, parse_dates=True, autofilter=True)
            total_rows += len(rows)
        if merged_online_push:
            writer.write_sheet(
                ONLINE_PUSH_SHEET_TITLE,
                ONLINE_PUSH_HEADERS,
                merged_online_push,
                highlight_cols=set(ONLINE_PUSH_HIGHLIGHT_COLS),
                parse_dates=True,
                autofilter=True,
            )
            total_rows += len(merged_online_push)
        if has_offline_sheet:
            writer.write_sheet(
                OFFLINE_REFERRAL_SHEET_TITLE,
                OFFLINE_REFERRAL_HEADERS,
                merged_offline,
                parse_dates=True,
                autofilter=True,
            )
            total_rows += len(merged_offline)

    return {
        "rows": total_rows,
        "online_push_rows": len(merged_online_push),
        "offline_rows": len(merged_offline) if has_offline_sheet else 0,
        "sources": len(sources),
    }
