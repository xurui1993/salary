"""风神系统「查询通道」统一在线查询、批量名单核查与美化导出接口。

覆盖模块：
- waybill: 数据分析 · 运单数据（新）
- detail: 数据分析 · 数据详情
- violations: 申述管理 · 服务奖惩（文件解析 + 5 分钟短时缓存）
- rider_bill: 财务管理 · 骑手账单管家（月度 UB 账单）
- invitation: 骑手管理 · 招募工具 -> 邀请活动（新）
- salary_config: 财务管理 · 薪资配置台（协议待抓包接入占位）
"""
from __future__ import annotations

import asyncio
import csv
import datetime as dt
from decimal import Decimal, InvalidOperation
import io
import json
import logging
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from pydantic import BaseModel, Field

from download_accounts import require_permission
from fengshen_auth_routes import BROKER
from fengshen_bill import (
    AuthenticationRequired,
    BillCollectionError,
    MONTHLY_QUERY_URL,
    nested_value,
)
from fengshen_http import AGENCIES_URL, DETAIL_QUERY, FengshenHttpClient, HttpTransportError, TEAMS_URL
from fengshen_merchant_exports import (
    HEADERS as INVITATION_HEADERS,
    invitation_row,
    merchant_teams,
    number as merchant_number,
)
from fengshen_merchant_protocol import INVITE_AUTH, INVITE_QUERY, INVITE_TEAMS
from fengshen_orders import QUERY_URL, SHANGHAI, VIOLATIONS_URL, secure_file_url

_log = logging.getLogger(__name__)

router = APIRouter(prefix='/api/query/fengshen')

MAX_DATE_SPAN_DAYS = 31
MAX_BATCH_QUERIES = 200
MAX_FULL_SCAN_ROWS = 20000
CACHE_TTL_SECONDS = 300
CACHE_MAX_ENTRIES = 16

_TOKEN_SPLIT_RE = re.compile(r'[\r\n,，;；\t]+')

_CACHE_LOCK = threading.Lock()
_FULL_CACHE: dict[tuple[Any, ...], tuple[float, list[dict[str, Any]], list[dict[str, Any]], int, bool]] = {}


class BatchOrExportPayload(BaseModel):
    mode: str = 'filter'
    agency_id: str | None = None
    team_id: str | None = None
    team_name: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    month: str | None = None
    time_basis: str = 'finish'
    state: str | None = None
    appeal_status: str | None = None
    settle_status: str | None = None
    invite_status: str | None = None
    entry_status: str | None = None
    keyword: str = ''
    queries: list[str] = Field(default_factory=list)
    refresh: bool = False


def parse_batch_queries(raw_queries: list[str] | str) -> list[str]:
    pieces: list[str] = []
    if isinstance(raw_queries, str):
        pieces = _TOKEN_SPLIT_RE.split(raw_queries)
    else:
        for entry in raw_queries or []:
            if isinstance(entry, str):
                pieces.extend(_TOKEN_SPLIT_RE.split(entry))
    seen: set[str] = set()
    result: list[str] = []
    for piece in pieces:
        token = piece.strip()
        if not token or token in seen:
            continue
        seen.add(token)
        result.append(token)
        if len(result) >= MAX_BATCH_QUERIES:
            break
    return result


def _auth_required_error(message: str = '风神未登录或会话已失效，请先完成风神认证') -> HTTPException:
    return HTTPException(
        status_code=401,
        detail={'code': 'FENGSHEN_AUTH_REQUIRED', 'message': message},
    )


def _open_client() -> FengshenHttpClient:
    saved = BROKER.vault.load()
    if not saved:
        raise _auth_required_error()
    client = FengshenHttpClient(saved)
    client.timeout = (8, 30)
    client.attempts = 2
    return client


def _parse_date_range(start_date: str | None, end_date: str | None, *, default_days: int = 7) -> tuple[str, str]:
    today = dt.datetime.now(SHANGHAI).date()
    if not end_date:
        end_d = today
    else:
        try:
            end_d = dt.date.fromisoformat(end_date.strip())
        except ValueError as exc:
            raise HTTPException(400, f'结束日期格式无效：{end_date}') from exc
    if not start_date:
        start_d = end_d - dt.timedelta(days=max(0, default_days - 1))
    else:
        try:
            start_d = dt.date.fromisoformat(start_date.strip())
        except ValueError as exc:
            raise HTTPException(400, f'开始日期格式无效：{start_date}') from exc
    if start_d > end_d:
        raise HTTPException(400, '开始日期不能晚于结束日期')
    span = (end_d - start_d).days + 1
    if span > MAX_DATE_SPAN_DAYS:
        raise HTTPException(400, f'单次查询日期跨度不能超过 {MAX_DATE_SPAN_DAYS} 天（当前 {span} 天）')
    return start_d.isoformat(), end_d.isoformat()


def _parse_month(month: str | None) -> str:
    target_month = (month or dt.datetime.now(SHANGHAI).strftime('%Y-%m')).strip()
    try:
        dt.datetime.strptime(target_month, '%Y-%m')
    except ValueError as exc:
        raise HTTPException(400, f'账期月份格式应为 YYYY-MM：{target_month}') from exc
    return target_month


def _day_range_ms(start_date: str, end_date: str) -> tuple[int, int]:
    start_dt = dt.datetime.combine(dt.date.fromisoformat(start_date), dt.time.min, tzinfo=SHANGHAI)
    end_dt = dt.datetime.combine(dt.date.fromisoformat(end_date), dt.time(23, 59, 59, 999000), tzinfo=SHANGHAI)
    return int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000)


def _to_decimal(val: Any) -> Decimal | None:
    if val in (None, '', '-'):
        return None
    try:
        cleaned = str(val).replace('¥', '').replace('￥', '').replace(',', '').strip()
        if not cleaned:
            return None
        return Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None


def _fmt_cny(total: Decimal) -> str:
    return f'¥{total.quantize(Decimal("0.01"))}'


def _fmt_ts(value: Any) -> str:
    if value in (None, '', 0):
        return ''
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        num = float(value)
        if num <= 0:
            return ''
        if num > 100_000_000_000:
            num = num / 1000.0
        try:
            return dt.datetime.fromtimestamp(num, SHANGHAI).strftime('%Y-%m-%d %H:%M:%S')
        except (OSError, OverflowError, ValueError):
            return str(value)
    return str(value)


def _row_matches_keyword(row: dict[str, Any], keyword: str) -> bool:
    kw = (keyword or '').strip().lower()
    if not kw:
        return True
    tokens = [t for t in kw.split() if t]
    haystack = ' '.join(str(v) for v in row.values() if v not in (None, '')).lower()
    return all(token in haystack for token in tokens)


def _row_matches_token(row: dict[str, Any], token: str) -> bool:
    needle = token.strip().lower()
    if not needle:
        return False
    for val in row.values():
        text = str(val or '').strip().lower()
        if not text:
            continue
        if text == needle or needle in text:
            return True
    return False


def _filter_batch_rows(rows: list[dict[str, Any]], tokens: list[str]) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    if not tokens:
        return [], [], []
    matched_tokens: list[str] = []
    unmatched_tokens: list[str] = []
    matched_indices: list[int] = []
    seen_idx: set[int] = set()
    for token in tokens:
        hit = False
        for idx, row in enumerate(rows):
            if _row_matches_token(row, token):
                hit = True
                if idx not in seen_idx:
                    seen_idx.add(idx)
                    matched_indices.append(idx)
        if hit:
            matched_tokens.append(token)
        else:
            unmatched_tokens.append(token)
    return [rows[i] for i in matched_indices], matched_tokens, unmatched_tokens


def _fetch_agencies(client: FengshenHttpClient) -> list[dict[str, Any]]:
    from fengshen_city_catalog import OFF_SHELF_CITIES, PARTNER_GROUP

    payload = client.request_json('GET', AGENCIES_URL)
    raw = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        raise BillCollectionError('当前风神账号未返回可访问的城市列表')
    partner_rows = [
        row for row in raw
        if isinstance(row, dict) and str(row.get('agencySubTypeName') or '').strip() == PARTNER_GROUP
    ]
    source_rows = partner_rows if partner_rows else [row for row in raw if isinstance(row, dict)]
    result: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for row in source_rows:
        aid = str(row.get('agencyId') or row.get('id') or '').strip()
        if not aid or aid in seen_ids:
            continue
        city_name = str(row.get('agencyCityName') or row.get('cityName') or '').strip()
        if partner_rows and city_name in OFF_SHELF_CITIES:
            continue
        display_name = city_name or str(row.get('agencyName') or row.get('name') or aid).strip()
        seen_ids.add(aid)
        result.append({'id': aid, 'name': display_name, 'cityName': display_name})
    result.sort(key=lambda item: item['name'])
    return result


def _select_agency(client: FengshenHttpClient, agency_id: str | None) -> tuple[str, str]:
    agencies = _fetch_agencies(client)
    if not agencies:
        raise BillCollectionError('当前风神账号未返回可访问的城市列表')
    if agency_id:
        target = next((a for a in agencies if a['id'] == str(agency_id)), None)
        if not target:
            raise HTTPException(400, f'当前风神账号无权访问城市编号 {agency_id}')
        client.select_city(target['id'])
        return target['id'], target['name']
    current = client.identity()
    cur_id = str(current.get('agencyId') or agencies[0]['id'])
    matched = next((a for a in agencies if a['id'] == cur_id), agencies[0])
    client.select_city(matched['id'])
    return matched['id'], matched['name']


def _extract_list_and_total(payload: Any) -> tuple[list[dict[str, Any]], int]:
    if not isinstance(payload, dict):
        return [], 0
    for container in (payload.get('result'), payload.get('data'), payload):
        if not isinstance(container, dict):
            continue
        inner = container.get('data') if isinstance(container.get('data'), dict) else container
        rows = None
        for key in ('list', 'records', 'value', 'rows', 'data'):
            candidate = inner.get(key)
            if isinstance(candidate, list):
                rows = candidate
                break
        if rows is not None:
            total = None
            for tkey in ('total', 'totalCount', 'totalItems', 'count'):
                tv = inner.get(tkey)
                if isinstance(tv, int) and not isinstance(tv, bool):
                    total = tv
                    break
                tv_parent = container.get(tkey)
                if isinstance(tv_parent, int) and not isinstance(tv_parent, bool):
                    total = tv_parent
                    break
            return [r for r in rows if isinstance(r, dict)], (total if total is not None else len(rows))
    return [], 0


def _cache_get(key: tuple[Any, ...], *, refresh: bool = False):
    if refresh:
        return None
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _FULL_CACHE.get(key)
        if entry and now - entry[0] < CACHE_TTL_SECONDS:
            return entry[1], entry[2], entry[3], entry[4]
    return None


def _cache_put(
    key: tuple[Any, ...],
    rows: list[dict[str, Any]],
    columns: list[dict[str, Any]],
    raw_total: int,
    truncated: bool,
) -> None:
    now = time.monotonic()
    with _CACHE_LOCK:
        if len(_FULL_CACHE) >= CACHE_MAX_ENTRIES:
            oldest = min(_FULL_CACHE, key=lambda k: _FULL_CACHE[k][0])
            _FULL_CACHE.pop(oldest, None)
        _FULL_CACHE[key] = (now, rows, columns, raw_total, truncated)


def _build_excel_bytes(sheet_title: str, columns: list[dict[str, Any]], rows: list[dict[str, Any]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title[:31]
    ws.freeze_panes = 'A2'

    header_fill = PatternFill(start_color='E6F4F1', end_color='E6F4F1', fill_type='solid')
    header_font = Font(name='Microsoft YaHei', size=10, bold=True, color='0F3D36')
    body_font = Font(name='Microsoft YaHei', size=10, color='1F2937')
    thin_side = Side(style='thin', color='DCE4E8')
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    amount_keys = {'fee', 'baseFee', 'deductionAmount', 'payableAmount', '处罚金额', '处罚'}

    ws.append([col['label'] for col in columns])
    ws.row_dimensions[1].height = 24
    for col_idx, col in enumerate(columns, start=1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.border = cell_border
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)

    max_lens = [len(str(col['label'])) * 2 for col in columns]
    for row_idx, row in enumerate(rows, start=2):
        for col_idx, col in enumerate(columns, start=1):
            key = col['key']
            raw_val = row.get(key, '')
            cell = ws.cell(row=row_idx, column=col_idx)
            cell.font = body_font
            cell.border = cell_border
            if key in amount_keys:
                dec = _to_decimal(raw_val)
                if dec is not None:
                    cell.value = float(dec)
                    cell.number_format = '#,##0.00'
                    cell.alignment = Alignment(horizontal='right', vertical='center')
                else:
                    cell.value = str(raw_val or '')
                    cell.alignment = Alignment(horizontal='right', vertical='center')
            else:
                text = str(raw_val if raw_val is not None else '')
                cell.value = text
                cell.alignment = Alignment(horizontal='left', vertical='center', wrap_text='\n' in text)
            text_len = min(44, max(len(line) for line in str(cell.value or '').split('\n')) + 2)
            if text_len > max_lens[col_idx - 1]:
                max_lens[col_idx - 1] = text_len

    for col_idx, col in enumerate(columns, start=1):
        letter = ws.cell(row=1, column=col_idx).column_letter
        base_width = int(col.get('width') or 14)
        ws.column_dimensions[letter].width = max(base_width, min(46, max_lens[col_idx - 1] + 2))

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _parse_downloaded_tabular(raw_bytes: bytes, file_name: str) -> tuple[list[dict[str, Any]], list[str]]:
    suffix = Path(file_name).suffix.lower()
    if suffix == '.xlsx' or raw_bytes[:2] == b'PK':
        wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
        try:
            ws = wb.active
            it = ws.iter_rows(values_only=True)
            header_row = next(it, None)
            if not header_row:
                return [], []
            headers = [str(h).strip() if h is not None else f'列{i + 1}' for i, h in enumerate(header_row)]
            rows: list[dict[str, Any]] = []
            for values in it:
                if not any(v not in (None, '') for v in values):
                    continue
                item = {headers[i]: ('' if values[i] is None else str(values[i]).strip()) for i in range(min(len(headers), len(values)))}
                rows.append(item)
            return rows, headers
        finally:
            wb.close()
    text = None
    for enc in ('utf-8-sig', 'gb18030', 'gbk', 'utf-8'):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw_bytes.decode('utf-8', errors='replace')
    reader = csv.DictReader(io.StringIO(text))
    headers = [str(h).strip() for h in (reader.fieldnames or []) if h]
    rows = []
    for raw_row in reader:
        item = {str(k).strip(): ('' if v is None else str(v).strip()) for k, v in raw_row.items() if k}
        if any(item.values()):
            rows.append(item)
    return rows, headers


# ---------------------------------------------------------------------------
# 各模块数据标准化与拉取
# ---------------------------------------------------------------------------

WAYBILL_COLUMNS = [
    {'key': 'trackingId', 'label': '运单号', 'width': 22, 'copyable': True},
    {'key': 'teamName', 'label': '站点/团队', 'width': 20},
    {'key': 'riderName', 'label': '骑手姓名', 'width': 12, 'copyable': True},
    {'key': 'riderId', 'label': '骑手ID', 'width': 14, 'copyable': True},
    {'key': 'productName', 'label': '产品/业务', 'width': 14},
    {'key': 'stateDesc', 'label': '运单状态', 'width': 12, 'badge': True},
    {'key': 'createdAt', 'label': '下单时间', 'width': 20},
    {'key': 'finishedAt', 'label': '完成时间', 'width': 20},
    {'key': 'distance', 'label': '配送距离', 'width': 12},
    {'key': 'fee', 'label': '配送费', 'width': 12, 'amount': True},
]


def _normalize_waybill_rows(raw_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            'trackingId': str(r.get('trackingId') or r.get('id') or r.get('orderId') or ''),
            'teamName': str(r.get('teamName') or r.get('stationName') or ''),
            'riderName': str(r.get('riderName') or r.get('driverName') or r.get('knightName') or ''),
            'riderId': str(r.get('riderId') or r.get('driverId') or r.get('knightId') or ''),
            'productName': str(r.get('productName') or r.get('businessName') or ''),
            'stateDesc': str(r.get('trackingStateDesc') or r.get('stateDesc') or r.get('statusDesc') or r.get('trackingState') or ''),
            'createdAt': _fmt_ts(r.get('trackingCreatedTime') or r.get('createdAt') or r.get('createTime')),
            'finishedAt': _fmt_ts(r.get('trackingFinishTime') or r.get('finishedAt') or r.get('finishTime')),
            'distance': str(r.get('distance') or r.get('deliveryDistance') or ''),
            'fee': str(r.get('deliveryFee') or r.get('riderFee') or r.get('fee') or ''),
        }
        for r in raw_rows
    ]


DETAIL_COLUMNS = [
    {'key': 'date', 'label': '日期', 'width': 13},
    {'key': 'teamName', 'label': '站点/团队', 'width': 22},
    {'key': 'teamId', 'label': '团队ID', 'width': 14},
    {'key': 'riderName', 'label': '骑手姓名', 'width': 12, 'copyable': True},
    {'key': 'riderId', 'label': '骑手ID', 'width': 14, 'copyable': True},
    {'key': 'validOrders', 'label': '有效完成单', 'width': 12},
    {'key': 'onTimeRate', 'label': '准时率', 'width': 12},
    {'key': 'onlineDuration', 'label': '在线时长', 'width': 12},
    {'key': 'abnormalOrders', 'label': '异常/违规单', 'width': 12},
]


def _normalize_detail_rows(raw_rows: list[dict[str, Any]], fallback_date: str) -> list[dict[str, Any]]:
    return [
        {
            'date': str(r.get('dt') or r.get('date') or r.get('statDate') or fallback_date),
            'teamName': str(r.get('teamName') or r.get('stationName') or ''),
            'teamId': str(r.get('teamId') or ''),
            'riderName': str(r.get('riderName') or r.get('driverName') or r.get('name') or ''),
            'riderId': str(r.get('riderId') or r.get('driverId') or ''),
            'validOrders': str(r.get('validFinishOrderCnt') or r.get('validOrderCount') or r.get('finishOrderCnt') or ''),
            'onTimeRate': str(r.get('onTimeRate') or r.get('timelyRate') or ''),
            'onlineDuration': str(r.get('onlineDuration') or r.get('workDuration') or ''),
            'abnormalOrders': str(r.get('abnormalOrderCnt') or r.get('violationCnt') or ''),
        }
        for r in raw_rows
    ]


RIDER_BILL_COLUMNS = [
    {'key': 'billCycle', 'label': '账期', 'width': 12},
    {'key': 'teamName', 'label': '站点/团队', 'width': 20},
    {'key': 'riderName', 'label': '骑手姓名', 'width': 12, 'copyable': True},
    {'key': 'riderId', 'label': '骑手ID', 'width': 14, 'copyable': True},
    {'key': 'orderCount', 'label': '完成单量', 'width': 12},
    {'key': 'baseFee', 'label': '基础配送费', 'width': 13, 'amount': True},
    {'key': 'deductionAmount', 'label': '扣款/奖惩', 'width': 13, 'amount': True},
    {'key': 'payableAmount', 'label': '应发/账单金额', 'width': 15, 'amount': True},
    {'key': 'settleStatus', 'label': '结算状态', 'width': 12, 'badge': True},
]


def _normalize_rider_bill_rows(raw_rows: list[dict[str, Any]], month: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for r in raw_rows:
        payable = r.get('totalSalary') or r.get('shouldPayAmount') or r.get('actualAmount') or r.get('billAmount') or ''
        result.append({
            'billCycle': str(r.get('billCycle') or month),
            'teamName': str(r.get('teamName') or r.get('stationName') or ''),
            'riderName': str(r.get('riderName') or r.get('knightName') or r.get('driverName') or ''),
            'riderId': str(r.get('riderId') or r.get('knightId') or r.get('driverId') or ''),
            'orderCount': str(r.get('orderCount') or r.get('finishOrderCount') or r.get('validOrderCount') or ''),
            'baseFee': str(r.get('baseFee') or r.get('deliveryFee') or ''),
            'deductionAmount': str(r.get('deductionAmount') or r.get('violationAmount') or ''),
            'payableAmount': str(payable),
            'settleStatus': str(r.get('settleStatusDesc') or r.get('settleStatus') or ''),
        })
    return result


def _paginate_full(
    fetch_page_fn,
    *,
    page_size: int = 100,
    max_rows: int = MAX_FULL_SCAN_ROWS,
) -> tuple[list[dict[str, Any]], int, bool]:
    all_rows: list[dict[str, Any]] = []
    page = 1
    raw_total = 0
    truncated = False
    while len(all_rows) < max_rows:
        page_rows, total = fetch_page_fn(page, page_size)
        if page == 1:
            raw_total = total
        if not page_rows:
            break
        all_rows.extend(page_rows)
        if len(all_rows) >= total or len(page_rows) < page_size:
            break
        page += 1
    if len(all_rows) > max_rows:
        all_rows = all_rows[:max_rows]
        truncated = True
    elif raw_total > len(all_rows) and len(all_rows) >= max_rows:
        truncated = True
    return all_rows, max(raw_total, len(all_rows)), truncated


def _load_full_waybill(
    client: FengshenHttpClient,
    agency_id: str,
    start_date: str,
    end_date: str,
    time_basis: str,
    *,
    refresh: bool = False,
):
    cache_key = ('waybill', agency_id, start_date, end_date, time_basis)
    cached = _cache_get(cache_key, refresh=refresh)
    if cached is not None:
        return (*cached, True)

    first_ms, last_ms = _day_range_ms(start_date, end_date)
    created = time_basis == 'created'
    start_key = 'trackingCreatedStart' if created else 'trackingFinishStart'
    end_key = 'trackingCreatedEnd' if created else 'trackingFinishEnd'
    period_key = 'trackingCreatedTimePeriodList' if created else 'trackingFinishTimePeriodList'

    def _fetch_page(pg: int, ps: int):
        req_fields = {
            start_key: first_ms,
            end_key: last_ms,
            period_key: ['0-86400'],
            'trackingStateKey': 'all',
            'trackingLabelKey': 'all',
            'current': pg,
            'pageSize': ps,
        }
        payload = client.request_json('POST', QUERY_URL, body={'params': {'request': req_fields}})
        raw_rows, total = _extract_list_and_total(payload)
        return _normalize_waybill_rows(raw_rows), total

    rows, raw_total, truncated = _paginate_full(_fetch_page, page_size=100)
    _cache_put(cache_key, rows, WAYBILL_COLUMNS, raw_total, truncated)
    return rows, WAYBILL_COLUMNS, raw_total, truncated, False


def _load_full_detail(
    client: FengshenHttpClient,
    agency_id: str,
    team_id: str,
    start_date: str,
    end_date: str,
    *,
    refresh: bool = False,
):
    cache_key = ('detail', agency_id, team_id or '', start_date, end_date)
    cached = _cache_get(cache_key, refresh=refresh)
    if cached is not None:
        return (*cached, True)

    def _fetch_page(pg: int, ps: int):
        payload = client.request_json(
            'GET',
            DETAIL_QUERY,
            params={
                'teamId': (team_id or '').strip(),
                'startAt': start_date,
                'endAt': end_date,
                'pageNum': pg,
                'pageSize': ps,
            },
        )
        raw_rows, total = _extract_list_and_total(payload)
        return _normalize_detail_rows(raw_rows, start_date), total

    rows, raw_total, truncated = _paginate_full(_fetch_page, page_size=100)
    _cache_put(cache_key, rows, DETAIL_COLUMNS, raw_total, truncated)
    return rows, DETAIL_COLUMNS, raw_total, truncated, False


def _load_full_violations(
    client: FengshenHttpClient,
    agency_id: str,
    start_date: str,
    end_date: str,
    *,
    refresh: bool = False,
):
    cache_key = ('violations', agency_id, start_date, end_date)
    cached = _cache_get(cache_key, refresh=refresh)
    if cached is not None:
        return (*cached, True)

    first_ms, last_ms = _day_range_ms(start_date, end_date)
    payload = client.request_json(
        'POST',
        VIOLATIONS_URL,
        body={'params': {'request': {'violationStartTime': first_ms, 'violationEndTime': last_ms, 'appealStatus': []}}},
    )
    file_url = nested_value(payload, ['result', 'data', 'fileUrl'])
    rows: list[dict[str, Any]] = []
    raw_headers: list[str] = []
    if isinstance(file_url, str) and file_url.strip():
        checked_url = secure_file_url(file_url.strip())
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'violations.csv'
            client.download(checked_url, target)
            raw_bytes = target.read_bytes()
        rows, raw_headers = _parse_downloaded_tabular(raw_bytes, checked_url)

    preferred_headers = [
        '违规编号', '日期', '运单号', '团队名称', '骑手id', '配送员姓名',
        '违规分类', '违规类型', '违规原因', '违规状态', '申诉状态', '处罚金额',
    ]
    used_headers = [h for h in preferred_headers if h in raw_headers] if raw_headers else preferred_headers
    for h in raw_headers:
        if h not in used_headers and h not in ('违规来源', '剩余申诉时间'):
            used_headers.append(h)
    columns = [
        {
            'key': h,
            'label': h,
            'width': 18 if '编号' in h or '运单' in h or '原因' in h else 13,
            'copyable': h in ('违规编号', '运单号', '骑手id', '配送员姓名'),
            'badge': h in ('违规状态', '申诉状态'),
            'amount': h in ('处罚金额', '处罚'),
        }
        for h in used_headers
    ]
    _cache_put(cache_key, rows, columns, len(rows), False)
    return rows, columns, len(rows), False, False


def _load_full_rider_bill(
    client: FengshenHttpClient,
    agency_id: str,
    month: str,
    *,
    refresh: bool = False,
):
    cache_key = ('rider_bill', agency_id, month)
    cached = _cache_get(cache_key, refresh=refresh)
    if cached is not None:
        return (*cached, True)

    def _fetch_page(pg: int, ps: int):
        body = {
            'params': {
                'request': {
                    'bizType': 3,
                    'billCycle': month,
                    'teamIds': None,
                    'settleStatusList': [],
                    'pageNum': pg,
                    'pageSize': ps,
                }
            }
        }
        payload = client.request_json('POST', MONTHLY_QUERY_URL, body=body)
        raw_rows, total = _extract_list_and_total(payload)
        return _normalize_rider_bill_rows(raw_rows, month), total

    rows, raw_total, truncated = _paginate_full(_fetch_page, page_size=100)
    _cache_put(cache_key, rows, RIDER_BILL_COLUMNS, raw_total, truncated)
    return rows, RIDER_BILL_COLUMNS, raw_total, truncated, False


def _invitation_columns() -> list[dict[str, Any]]:
    return [
        {
            'key': h,
            'label': h,
            'width': 18 if '时间' in h or '站点' in h else 13,
            'copyable': h in ('邀请人', '邀请人ID', '新人姓名', '新人ID', '新人手机号'),
            'badge': h in ('邀请状态', '新人入职状态'),
        }
        for h in INVITATION_HEADERS
    ]


def _load_full_invitation(
    client: FengshenHttpClient,
    agency_id: str,
    agency_name: str,
    team_id: str,
    *,
    refresh: bool = False,
):
    cache_key = ('invitation', agency_id, team_id or '')
    cached = _cache_get(cache_key, refresh=refresh)
    if cached is not None:
        return (*cached, True)

    columns = _invitation_columns()
    client.request_json('GET', INVITE_AUTH)
    visible_teams = client.request_json('GET', INVITE_TEAMS).get('data') or []
    visible_ids = [merchant_number(t['id']) for t in visible_teams if isinstance(t, dict) and t.get('id') is not None]
    current_teams = merchant_teams(client.request_json('POST', TEAMS_URL, body={}), agency_id)
    station_ids = [key for key in visible_ids if key in current_teams]
    if team_id and team_id.strip():
        station_ids = [sid for sid in station_ids if sid == team_id.strip()]
    if not station_ids:
        _cache_put(cache_key, [], columns, 0, False)
        return [], columns, 0, False, False

    station_json = json.dumps([int(v) for v in station_ids], separators=(',', ':'))

    def _fetch_page(pg: int, ps: int):
        data = client.request_json(
            'GET',
            INVITE_QUERY,
            params={'activityType': 26, 'stationIds': station_json, 'pageNum': pg, 'pageSize': ps},
        ).get('data') or {}
        records = data.get('value') or []
        total = int(data.get('totalItems') or 0)
        normalized = []
        for record in records:
            values = invitation_row(record, city=agency_name)
            normalized.append({INVITATION_HEADERS[i]: str(values[i] if values[i] is not None else '') for i in range(len(INVITATION_HEADERS))})
        return normalized, total

    rows, raw_total, truncated = _paginate_full(_fetch_page, page_size=50)
    _cache_put(cache_key, rows, columns, raw_total, truncated)
    return rows, columns, raw_total, truncated, False


def _apply_module_filters(
    module: str,
    rows: list[dict[str, Any]],
    *,
    team_name: str = '',
    state: str = '',
    appeal_status: str = '',
    settle_status: str = '',
    invite_status: str = '',
    entry_status: str = '',
    keyword: str = '',
) -> list[dict[str, Any]]:
    t_name = (team_name or '').strip()
    st_val = (state or '').strip()
    ap_val = (appeal_status or '').strip()
    se_val = (settle_status or '').strip()
    iv_val = (invite_status or '').strip()
    en_val = (entry_status or '').strip()

    filtered: list[dict[str, Any]] = []
    for row in rows:
        if t_name:
            row_team = row.get('teamName') or row.get('团队名称') or row.get('邀请站点') or ''
            if t_name not in str(row_team):
                continue
        if module == 'waybill' and st_val and st_val not in str(row.get('stateDesc') or ''):
            continue
        if module == 'violations' and ap_val and str(row.get('申诉状态') or '') != ap_val:
            continue
        if module == 'rider_bill' and se_val and se_val not in str(row.get('settleStatus') or ''):
            continue
        if module == 'invitation':
            if iv_val and str(row.get('邀请状态') or '') != iv_val:
                continue
            if en_val and str(row.get('新人入职状态') or '') != en_val:
                continue
        if not _row_matches_keyword(row, keyword):
            continue
        filtered.append(row)
    return filtered


def _compute_summary(module: str, rows: list[dict[str, Any]], total: int, raw_total: int, page_rows: list[dict[str, Any]]) -> dict[str, Any]:
    summary: dict[str, Any] = {
        'totalRows': total,
        'rawRows': raw_total,
        'pageRows': len(page_rows),
    }
    if module == 'violations':
        total_penalty = Decimal('0')
        for r in rows:
            dec = _to_decimal(r.get('处罚金额') or r.get('处罚'))
            if dec is not None:
                total_penalty += dec
        summary['amountLabel'] = '处罚总额（元）'
        summary['amountValue'] = _fmt_cny(total_penalty)
    elif module == 'rider_bill':
        total_pay = Decimal('0')
        for r in rows:
            dec = _to_decimal(r.get('payableAmount'))
            if dec is not None:
                total_pay += dec
        summary['amountLabel'] = '账单合计（元）'
        summary['amountValue'] = _fmt_cny(total_pay)
    return summary


# ---------------------------------------------------------------------------
# 统一查询执行器（智能单页 vs 全量缓存筛选 vs 批量名单）
# ---------------------------------------------------------------------------

def _execute_query_sync(
    module: str,
    *,
    agency_id: str | None = None,
    team_id: str | None = None,
    team_name: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    month: str | None = None,
    time_basis: str = 'finish',
    state: str | None = None,
    appeal_status: str | None = None,
    settle_status: str | None = None,
    invite_status: str | None = None,
    entry_status: str | None = None,
    keyword: str = '',
    batch_tokens: list[str] | None = None,
    page: int = 1,
    page_size: int = 20,
    refresh: bool = False,
    for_export: bool = False,
) -> dict[str, Any]:
    s_date = e_date = m_str = ''
    if module in ('waybill', 'detail', 'violations'):
        s_date, e_date = _parse_date_range(start_date, end_date, default_days=7)
    elif module == 'rider_bill':
        m_str = _parse_month(month)

    tokens = batch_tokens or []
    need_full = (
        for_export
        or bool(tokens)
        or bool((keyword or '').strip())
        or bool((team_name or '').strip())
        or bool((state or '').strip())
        or bool((appeal_status or '').strip())
        or bool((settle_status or '').strip())
        or bool((invite_status or '').strip())
        or bool((entry_status or '').strip())
        or module == 'violations'
    )

    client = _open_client()
    try:
        resolved_agency_id, resolved_agency_name = _select_agency(client, agency_id)

        if not need_full:
            # 快速路径：直连风神原生分页（秒开首屏）
            if module == 'waybill':
                first_ms, last_ms = _day_range_ms(s_date, e_date)
                created = time_basis == 'created'
                req_fields = {
                    ('trackingCreatedStart' if created else 'trackingFinishStart'): first_ms,
                    ('trackingCreatedEnd' if created else 'trackingFinishEnd'): last_ms,
                    ('trackingCreatedTimePeriodList' if created else 'trackingFinishTimePeriodList'): ['0-86400'],
                    'trackingStateKey': 'all',
                    'trackingLabelKey': 'all',
                    'current': page,
                    'pageSize': page_size,
                }
                payload = client.request_json('POST', QUERY_URL, body={'params': {'request': req_fields}})
                raw_rows, total = _extract_list_and_total(payload)
                page_rows = _normalize_waybill_rows(raw_rows)
                columns = WAYBILL_COLUMNS
            elif module == 'detail':
                payload = client.request_json(
                    'GET',
                    DETAIL_QUERY,
                    params={'teamId': (team_id or '').strip(), 'startAt': s_date, 'endAt': e_date, 'pageNum': page, 'pageSize': page_size},
                )
                raw_rows, total = _extract_list_and_total(payload)
                page_rows = _normalize_detail_rows(raw_rows, s_date)
                columns = DETAIL_COLUMNS
            elif module == 'rider_bill':
                body = {
                    'params': {
                        'request': {
                            'bizType': 3, 'billCycle': m_str, 'teamIds': None,
                            'settleStatusList': [], 'pageNum': page, 'pageSize': page_size,
                        }
                    }
                }
                payload = client.request_json('POST', MONTHLY_QUERY_URL, body=body)
                raw_rows, total = _extract_list_and_total(payload)
                page_rows = _normalize_rider_bill_rows(raw_rows, m_str)
                columns = RIDER_BILL_COLUMNS
            else:
                columns = _invitation_columns()
                client.request_json('GET', INVITE_AUTH)
                visible_teams = client.request_json('GET', INVITE_TEAMS).get('data') or []
                visible_ids = [merchant_number(t['id']) for t in visible_teams if isinstance(t, dict) and t.get('id') is not None]
                current_teams = merchant_teams(client.request_json('POST', TEAMS_URL, body={}), resolved_agency_id)
                station_ids = [key for key in visible_ids if key in current_teams]
                if team_id and team_id.strip():
                    station_ids = [sid for sid in station_ids if sid == team_id.strip()]
                if not station_ids:
                    page_rows, total = [], 0
                else:
                    data = client.request_json(
                        'GET',
                        INVITE_QUERY,
                        params={
                            'activityType': 26,
                            'stationIds': json.dumps([int(v) for v in station_ids], separators=(',', ':')),
                            'pageNum': page,
                            'pageSize': page_size,
                        },
                    ).get('data') or {}
                    records = data.get('value') or []
                    total = int(data.get('totalItems') or 0)
                    page_rows = [
                        {INVITATION_HEADERS[i]: str(vals[i] if vals[i] is not None else '') for i in range(len(INVITATION_HEADERS))}
                        for vals in (invitation_row(r, city=resolved_agency_name) for r in records)
                    ]

            return {
                'module': module,
                'agencyId': resolved_agency_id,
                'agencyName': resolved_agency_name,
                'startDate': s_date,
                'endDate': e_date,
                'month': m_str,
                'page': page,
                'pageSize': page_size,
                'total': total,
                'rows': page_rows,
                'columns': columns,
                'cached': False,
                'truncated': False,
                'summary': _compute_summary(module, page_rows, total, total, page_rows),
            }

        # 全量缓存筛选 / 批量名单 / 全量导出路径
        if module == 'waybill':
            all_rows, columns, raw_total, truncated, from_cache = _load_full_waybill(
                client, resolved_agency_id, s_date, e_date, time_basis, refresh=refresh,
            )
        elif module == 'detail':
            all_rows, columns, raw_total, truncated, from_cache = _load_full_detail(
                client, resolved_agency_id, team_id or '', s_date, e_date, refresh=refresh,
            )
        elif module == 'violations':
            all_rows, columns, raw_total, truncated, from_cache = _load_full_violations(
                client, resolved_agency_id, s_date, e_date, refresh=refresh,
            )
        elif module == 'rider_bill':
            all_rows, columns, raw_total, truncated, from_cache = _load_full_rider_bill(
                client, resolved_agency_id, m_str, refresh=refresh,
            )
        else:
            all_rows, columns, raw_total, truncated, from_cache = _load_full_invitation(
                client, resolved_agency_id, resolved_agency_name, team_id or '', refresh=refresh,
            )
    finally:
        client.close()

    pre_filtered = _apply_module_filters(
        module,
        all_rows,
        team_name=team_name or '',
        state=state or '',
        appeal_status=appeal_status or '',
        settle_status=settle_status or '',
        invite_status=invite_status or '',
        entry_status=entry_status or '',
        keyword='' if tokens else keyword,
    )

    matched_queries: list[str] = []
    unmatched_queries: list[str] = []
    if tokens:
        filtered, matched_queries, unmatched_queries = _filter_batch_rows(pre_filtered, tokens)
    else:
        filtered = pre_filtered

    total = len(filtered)
    if for_export or tokens:
        page_rows = filtered
    else:
        start_idx = max(0, (page - 1) * page_size)
        page_rows = filtered[start_idx:start_idx + page_size]

    result: dict[str, Any] = {
        'module': module,
        'agencyId': resolved_agency_id,
        'agencyName': resolved_agency_name,
        'startDate': s_date,
        'endDate': e_date,
        'month': m_str,
        'page': page,
        'pageSize': page_size,
        'total': total,
        'rows': page_rows,
        'columns': columns,
        'cached': from_cache,
        'truncated': truncated,
        'summary': _compute_summary(module, filtered, total, raw_total, page_rows),
    }
    if tokens:
        result['query_count'] = len(tokens)
        result['matched_queries'] = matched_queries
        result['unmatched_queries'] = unmatched_queries
    return result


# 保持向后兼容的别名供单元测试直接调用
def _query_waybill_sync(**kwargs) -> dict[str, Any]:
    return _execute_query_sync('waybill', **kwargs)


def _query_violations_sync(**kwargs) -> dict[str, Any]:
    return _execute_query_sync('violations', **kwargs)


def _handle_upstream_error(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, AuthenticationRequired):
        return _auth_required_error(str(exc) or '风神会话已失效，请重新登录')
    if isinstance(exc, (BillCollectionError, HttpTransportError)):
        return HTTPException(502, str(exc))
    _log.warning('风神查询通道异常 error=%s: %s', type(exc).__name__, exc)
    return HTTPException(500, f'风神查询失败：{exc}')


@router.get('/agencies')
async def list_agencies(request: Request):
    require_permission(request, 'reports')

    def _run():
        client = _open_client()
        try:
            agencies = _fetch_agencies(client)
            ident = client.identity()
            cur_id = str(ident.get('agencyId') or '')
            if not any(a['id'] == cur_id for a in agencies) and agencies:
                cur_id = agencies[0]['id']
            return {
                'currentAgencyId': cur_id,
                'accountLabel': str(ident.get('account_label') or ident.get('userName') or ident.get('name') or ''),
                'agencies': agencies,
            }
        finally:
            client.close()

    try:
        return await asyncio.to_thread(_run)
    except Exception as exc:
        raise _handle_upstream_error(exc) from exc


@router.get('/teams')
async def list_teams(request: Request, agency_id: str | None = Query(default=None)):
    require_permission(request, 'reports')

    def _run():
        client = _open_client()
        try:
            resolved_id, _ = _select_agency(client, agency_id)
            teams_map = merchant_teams(client.request_json('POST', TEAMS_URL, body={}), resolved_id)
            return {
                'agencyId': resolved_id,
                'teams': [{'id': tid, 'name': tname} for tid, tname in sorted(teams_map.items(), key=lambda x: x[1])],
            }
        finally:
            client.close()

    try:
        return await asyncio.to_thread(_run)
    except Exception as exc:
        raise _handle_upstream_error(exc) from exc


@router.get('/waybill')
async def query_waybill(
    request: Request,
    agency_id: str | None = Query(default=None),
    team_name: str = Query(default=''),
    start_date: str | None = Query(default=None),
    end_date: str | None = Query(default=None),
    time_basis: str = Query(default='finish'),
    state: str = Query(default=''),
    keyword: str = Query(default=''),
    refresh: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    require_permission(request, 'reports')
    try:
        return await asyncio.to_thread(
            _execute_query_sync,
            'waybill',
            agency_id=agency_id,
            team_name=team_name,
            start_date=start_date,
            end_date=end_date,
            time_basis=time_basis,
            state=state,
            keyword=keyword,
            refresh=refresh,
            page=page,
            page_size=page_size,
        )
    except Exception as exc:
        raise _handle_upstream_error(exc) from exc


@router.get('/detail')
async def query_detail(
    request: Request,
    agency_id: str | None = Query(default=None),
    team_id: str | None = Query(default=None),
    team_name: str = Query(default=''),
    start_date: str | None = Query(default=None),
    end_date: str | None = Query(default=None),
    keyword: str = Query(default=''),
    refresh: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    require_permission(request, 'reports')
    try:
        return await asyncio.to_thread(
            _execute_query_sync,
            'detail',
            agency_id=agency_id,
            team_id=team_id,
            team_name=team_name,
            start_date=start_date,
            end_date=end_date,
            keyword=keyword,
            refresh=refresh,
            page=page,
            page_size=page_size,
        )
    except Exception as exc:
        raise _handle_upstream_error(exc) from exc


@router.get('/violations')
async def query_violations(
    request: Request,
    agency_id: str | None = Query(default=None),
    team_name: str = Query(default=''),
    start_date: str | None = Query(default=None),
    end_date: str | None = Query(default=None),
    keyword: str = Query(default=''),
    appeal_status: str = Query(default=''),
    refresh: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    require_permission(request, 'reports')
    try:
        return await asyncio.to_thread(
            _execute_query_sync,
            'violations',
            agency_id=agency_id,
            team_name=team_name,
            start_date=start_date,
            end_date=end_date,
            keyword=keyword,
            appeal_status=appeal_status,
            refresh=refresh,
            page=page,
            page_size=page_size,
        )
    except Exception as exc:
        raise _handle_upstream_error(exc) from exc


@router.get('/rider-bill')
async def query_rider_bill(
    request: Request,
    agency_id: str | None = Query(default=None),
    team_name: str = Query(default=''),
    month: str | None = Query(default=None),
    settle_status: str = Query(default=''),
    keyword: str = Query(default=''),
    refresh: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    require_permission(request, 'reports')
    try:
        return await asyncio.to_thread(
            _execute_query_sync,
            'rider_bill',
            agency_id=agency_id,
            team_name=team_name,
            month=month,
            settle_status=settle_status,
            keyword=keyword,
            refresh=refresh,
            page=page,
            page_size=page_size,
        )
    except Exception as exc:
        raise _handle_upstream_error(exc) from exc


@router.get('/invitation')
async def query_invitation(
    request: Request,
    agency_id: str | None = Query(default=None),
    team_id: str | None = Query(default=None),
    invite_status: str = Query(default=''),
    entry_status: str = Query(default=''),
    keyword: str = Query(default=''),
    refresh: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    require_permission(request, 'reports')
    try:
        return await asyncio.to_thread(
            _execute_query_sync,
            'invitation',
            agency_id=agency_id,
            team_id=team_id,
            invite_status=invite_status,
            entry_status=entry_status,
            keyword=keyword,
            refresh=refresh,
            page=page,
            page_size=page_size,
        )
    except Exception as exc:
        raise _handle_upstream_error(exc) from exc


@router.get('/salary-config')
async def query_salary_config(request: Request):
    require_permission(request, 'reports')
    return {
        'module': 'salary_config',
        'ready': False,
        'status': 'pending_protocol',
        'message': '风神「财务管理 · 薪资配置台」尚未采集真实接口协议，提供抓包（HAR / cURL）后即可无缝接入。',
    }


VALID_LIVE_MODULES = {
    'waybill': '风神运单数据',
    'detail': '风神数据详情',
    'violations': '风神服务奖惩',
    'rider_bill': '风神骑手账单管家',
    'invitation': '风神邀请活动',
}


@router.post('/{module}/batch')
async def batch_query_fengshen(module: str, payload: BatchOrExportPayload, request: Request):
    require_permission(request, 'reports')
    if module not in VALID_LIVE_MODULES:
        raise HTTPException(400, f'不支持批量查询的模块：{module}')
    tokens = parse_batch_queries(payload.queries)
    if not tokens:
        raise HTTPException(400, '请先输入至少一条查询名单')
    try:
        return await asyncio.to_thread(
            _execute_query_sync,
            module,
            agency_id=payload.agency_id,
            team_id=payload.team_id,
            team_name=payload.team_name,
            start_date=payload.start_date,
            end_date=payload.end_date,
            month=payload.month,
            time_basis=payload.time_basis,
            state=payload.state,
            appeal_status=payload.appeal_status,
            settle_status=payload.settle_status,
            invite_status=payload.invite_status,
            entry_status=payload.entry_status,
            batch_tokens=tokens,
            refresh=payload.refresh,
        )
    except Exception as exc:
        raise _handle_upstream_error(exc) from exc


@router.post('/export/{module}')
async def export_fengshen_query_post(module: str, payload: BatchOrExportPayload, request: Request):
    require_permission(request, 'reports')
    if module not in VALID_LIVE_MODULES:
        raise HTTPException(400, f'暂不支持导出的查询模块：{module}')
    tokens = parse_batch_queries(payload.queries) if payload.mode == 'batch' else []
    if payload.mode == 'batch' and not tokens:
        raise HTTPException(400, '请先输入批量查询名单后再导出')

    def _run_export() -> tuple[str, bytes]:
        data = _execute_query_sync(
            module,
            agency_id=payload.agency_id,
            team_id=payload.team_id,
            team_name=payload.team_name,
            start_date=payload.start_date,
            end_date=payload.end_date,
            month=payload.month,
            time_basis=payload.time_basis,
            state=payload.state,
            appeal_status=payload.appeal_status,
            settle_status=payload.settle_status,
            invite_status=payload.invite_status,
            entry_status=payload.entry_status,
            keyword=payload.keyword,
            batch_tokens=tokens,
            refresh=payload.refresh,
            for_export=True,
        )
        period = (
            f"{data['startDate']}_{data['endDate']}"
            if data.get('startDate')
            else (data.get('month') or dt.datetime.now(SHANGHAI).strftime('%Y%m%d'))
        )
        suffix = '_名单核查' if tokens else ''
        filename = f"{VALID_LIVE_MODULES[module]}_{data.get('agencyName') or '风神'}_{period}{suffix}.xlsx"
        content = _build_excel_bytes(VALID_LIVE_MODULES[module], data['columns'], data['rows'])
        return filename, content

    try:
        filename, content = await asyncio.to_thread(_run_export)
    except Exception as exc:
        raise _handle_upstream_error(exc) from exc

    return Response(
        content=content,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': f"attachment; filename*=UTF-8''{quote(filename)}"},
    )
