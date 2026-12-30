"""新蓝橙系统「兼职价格档案」在线查询（按月份筛选）与全量导出接口。"""
from __future__ import annotations

import asyncio
import calendar
import datetime as dt
from decimal import Decimal, InvalidOperation
import io
from pathlib import Path
import shutil
import tempfile
import threading
import time
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel

from binding_source_auth import SourceAuthenticationRequired
from download_accounts import require_permission
from fengshen_bill import BillCollectionError
from lanorange_mdr_download import SOURCE, _export, _json, authenticated

router = APIRouter(prefix='/api/parttime/price-archive')

PAGE_PATH = '/admin/part-time-price/archive/page'
EXPORT_PATH = '/admin/part-time-price/archive/export'
DEFAULT_SETTLEMENT_CYCLES = ('月结', '半月结', '周结', '日结')
_PRICE_CACHE_TTL = 300
_PRICE_CACHE_LOCK = threading.Lock()
_PRICE_CACHE: dict[tuple, dict] = {}


def _normalize_price_str(value) -> str:
    """将单价值规范为精确去尾零十进制字符串（如 6.50 -> '6.5'，10.00 -> '10'），避免科学计数法与浮点误差。"""
    if value is None or isinstance(value, bool):
        return ''
    text = str(value).strip().replace('¥', '').replace('￥', '').replace(',', '')
    if not text:
        return ''
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return text
    formatted = format(dec, 'f')
    if '.' in formatted:
        formatted = formatted.rstrip('0').rstrip('.')
    return '0' if formatted in ('-0', '') else formatted


def _sorted_unique_prices(values) -> list[str]:
    seen: dict[str, Decimal] = {}
    for raw in values or ():
        norm = _normalize_price_str(raw)
        if not norm or norm in seen:
            continue
        try:
            seen[norm] = Decimal(norm)
        except InvalidOperation:
            seen[norm] = Decimal('999999999')
    return [k for k, _ in sorted(seen.items(), key=lambda kv: (kv[1], kv[0]))]


def _load_scope_items_cached(
    norm_month: str,
    city_id: str,
    project_code: str,
    settlement_cycle: str,
    keyword: str,
    params: list[tuple[str, str]],
    *,
    max_pages: int = 20,
) -> dict:
    """按筛选条件拉取全部记录并缓存 5 分钟，供单价下拉生成与精确单价筛选复用。"""
    cache_key = (norm_month, city_id.strip(), project_code.strip(), settlement_cycle.strip(), keyword.strip())
    now = time.monotonic()
    with _PRICE_CACHE_LOCK:
        cached = _PRICE_CACHE.get(cache_key)
        if cached and (now - cached['mono']) < _PRICE_CACHE_TTL:
            return cached

    cancelled = threading.Event()

    def _log(*_a, **_k):
        pass

    all_items: list[dict] = []
    total = 0
    batch_size = 500
    with authenticated(SOURCE, _log, cancelled) as session:
        for page_num in range(1, max_pages + 1):
            data = _json(
                session,
                PAGE_PATH,
                params + [('pageNum', str(page_num)), ('pageSize', str(batch_size))],
                _log,
            )
            page_items = data.get('list') or data.get('records') or []
            if page_num == 1:
                total = int(data.get('total') or 0)
            all_items.extend(it for it in page_items if isinstance(it, dict))
            if not page_items or len(all_items) >= total:
                break

    prices = _sorted_unique_prices(it.get('price') for it in all_items)
    cycles = merge_settlement_cycles(
        str(it.get('settlementCycle') or '').strip()
        for it in all_items
        if it.get('settlementCycle')
    )
    entry = {
        'mono': time.monotonic(),
        'items': all_items,
        'total': total,
        'prices': prices,
        'settlement_cycles': cycles,
    }
    with _PRICE_CACHE_LOCK:
        _PRICE_CACHE[cache_key] = entry
    return entry


def merge_settlement_cycles(*groups) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for group in (DEFAULT_SETTLEMENT_CYCLES, *groups):
        for item in group or ():
            val = str(item or '').strip()
            if val and val not in seen:
                seen.add(val)
                result.append(val)
    return result


def _month_to_date_range(month: str) -> tuple[str, str, str]:
    raw = (month or '').strip()[:7]
    if len(raw) == 7 and raw[4] == '-':
        try:
            year = int(raw[:4])
            mon = int(raw[5:7])
            if 1 <= mon <= 12:
                last_day = calendar.monthrange(year, mon)[1]
                return raw, f'{year:04d}-{mon:02d}-01', f'{year:04d}-{mon:02d}-{last_day:02d}'
        except ValueError:
            pass
    today = dt.date.today()
    last_day = calendar.monthrange(today.year, today.month)[1]
    norm_month = f'{today.year:04d}-{today.month:02d}'
    return norm_month, f'{norm_month}-01', f'{norm_month}-{last_day:02d}'


def _build_query_params(
    month: str,
    *,
    city_id: str = '',
    project_code: str = '',
    settlement_cycle: str = '',
    keyword: str = '',
) -> tuple[str, str, str, list[tuple[str, str]]]:
    norm_month, start_date, end_date = _month_to_date_range(month)
    params: list[tuple[str, str]] = [
        ('startDate', start_date),
        ('endDate', end_date),
    ]
    if (city_id or '').strip():
        params.append(('cityIds', city_id.strip()))
    if (project_code or '').strip():
        params.append(('projectCode', project_code.strip()))
    if (settlement_cycle or '').strip():
        params.append(('settlementCycle', settlement_cycle.strip()))
    if (keyword or '').strip():
        params.append(('keyword', keyword.strip()))
    return norm_month, start_date, end_date, params


def _fetch_price_archive_page(
    month: str,
    page: int,
    page_size: int,
    city_id: str,
    project_code: str,
    settlement_cycle: str,
    keyword: str,
    price: str = '',
) -> dict:
    norm_month, start_date, end_date, params = _build_query_params(
        month,
        city_id=city_id,
        project_code=project_code,
        settlement_cycle=settlement_cycle,
        keyword=keyword,
    )
    target_price = _normalize_price_str(price)
    if target_price:
        scope = _load_scope_items_cached(
            norm_month, city_id, project_code, settlement_cycle, keyword, params
        )
        matched = [
            it for it in scope['items']
            if _normalize_price_str(it.get('price')) == target_price
        ]
        total = len(matched)
        start_idx = max(0, (page - 1) * page_size)
        return {
            'items': matched[start_idx:start_idx + page_size],
            'total': total,
            'page': page,
            'page_size': page_size,
            'month': norm_month,
            'start_date': start_date,
            'end_date': end_date,
            'settlement_cycles': scope['settlement_cycles'],
            'prices': scope['prices'],
        }

    scope = _load_scope_items_cached(
        norm_month, city_id, project_code, settlement_cycle, keyword, params, max_pages=10
    )
    all_items = scope['items']
    total = scope['total']
    start_idx = max(0, (page - 1) * page_size)
    if start_idx < len(all_items) or total <= len(all_items):
        page_items = all_items[start_idx:start_idx + page_size]
    else:
        cancelled = threading.Event()

        def _log(*_a, **_k):
            pass

        with authenticated(SOURCE, _log, cancelled) as session:
            data = _json(
                session,
                PAGE_PATH,
                params + [('pageNum', str(page)), ('pageSize', str(page_size))],
                _log,
            )
        page_items = data.get('list') or data.get('records') or []
        total = int(data.get('total') or total)

    return {
        'items': page_items,
        'total': total,
        'page': page,
        'page_size': page_size,
        'month': norm_month,
        'start_date': start_date,
        'end_date': end_date,
        'settlement_cycles': scope['settlement_cycles'],
        'prices': scope['prices'],
    }


def _fetch_filter_options() -> dict:
    from lanorange_mdr_download import platform_cities

    cancelled = threading.Event()

    def _log(*_a, **_k):
        pass

    rows = platform_cities(_log, cancelled)
    cities_map: dict[str, str] = {}
    projects_map: dict[str, str] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        cid = str(row.get('cityId') if row.get('cityId') is not None else (row.get('id') if row.get('id') is not None else '')).strip()
        cname = str(row.get('cityName') or row.get('areaName') or row.get('name') or '').strip()
        if cid and cname and cid not in cities_map:
            cities_map[cid] = cname
        pcode = str(row.get('projectCode') or '').strip()
        pname = str(row.get('projectName') or '').strip()
        if pcode and pname and pcode not in projects_map:
            projects_map[pcode] = pname

    if not projects_map:
        try:
            with authenticated(SOURCE, _log, cancelled) as session:
                proj_rows = _json(session, '/admin/base/project/list', [], _log)
                for row in proj_rows if isinstance(proj_rows, list) else ():
                    if not isinstance(row, dict):
                        continue
                    pcode = str(row.get('projectCode') or row.get('code') or '').strip()
                    pname = str(row.get('projectName') or row.get('name') or pcode).strip()
                    if pcode and pname and pcode not in projects_map:
                        projects_map[pcode] = pname
        except Exception:
            pass

    return {
        'cities': [{'id': cid, 'name': cname} for cid, cname in sorted(cities_map.items(), key=lambda kv: kv[1])],
        'projects': [{'code': code, 'name': name} for code, name in sorted(projects_map.items(), key=lambda kv: kv[1])],
        'settlement_cycles': list(DEFAULT_SETTLEMENT_CYCLES),
    }


def _filter_price_archive_workbook(
    raw_bytes: bytes,
    *,
    city_name: str = '',
    project_code: str = '',
    project_name: str = '',
    settlement_cycle: str = '',
    keyword: str = '',
    price: str = '',
) -> bytes:
    """流式校验导出的 Excel 行是否严格匹配页面筛选条件（O(N) 线性过滤，避免大表卡顿）。"""
    city_clean = (city_name or '').strip().rstrip('市')
    proj_code_clean = (project_code or '').strip().lower()
    proj_name_clean = (project_name or '').strip().lower()
    cycle_clean = (settlement_cycle or '').strip()
    kw_clean = (keyword or '').strip().lower()
    price_clean = _normalize_price_str(price)
    if not any((city_clean, proj_code_clean, proj_name_clean, cycle_clean, kw_clean, price_clean)):
        return raw_bytes

    try:
        import openpyxl
        from openpyxl.cell import WriteOnlyCell
        from openpyxl.styles import Alignment, Font, PatternFill
        wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
    except Exception:
        return raw_bytes

    try:
        ws = wb.active
        if ws is None:
            return raw_bytes
        sheet_title = ws.title or '兼职价格档案'
        row_iter = ws.iter_rows(values_only=True)
        header_row = next(row_iter, None)
        if not header_row:
            return raw_bytes

        headers = [str(v or '').strip() for v in header_row]
        city_cols = [i for i, h in enumerate(headers) if '城市' in h]
        proj_cols = [i for i, h in enumerate(headers) if '项目' in h]
        cycle_cols = [i for i, h in enumerate(headers) if '周期' in h]
        price_cols = [i for i, h in enumerate(headers) if '单价' in h]
        has_proj_filter = bool(proj_name_clean or proj_code_clean) and bool(proj_cols)

        kept_rows: list[tuple] = []
        dropped = 0
        for row in row_iter:
            if not any(v is not None and str(v).strip() != '' for v in row):
                continue
            if city_clean and city_cols:
                city_ok = False
                for i in city_cols:
                    if i < len(row) and row[i] is not None:
                        cell_city = str(row[i]).strip().rstrip('市')
                        if cell_city and (city_clean in cell_city or cell_city in city_clean):
                            city_ok = True
                            break
                if not city_ok:
                    dropped += 1
                    continue
            if has_proj_filter:
                proj_ok = False
                for i in proj_cols:
                    if i < len(row) and row[i] is not None:
                        cell_low = str(row[i]).strip().lower()
                        if cell_low and (
                            (proj_name_clean and proj_name_clean in cell_low)
                            or (proj_code_clean and proj_code_clean in cell_low)
                        ):
                            proj_ok = True
                            break
                if not proj_ok:
                    dropped += 1
                    continue
            if cycle_clean and cycle_cols:
                if not any(
                    i < len(row) and row[i] is not None and str(row[i]).strip() == cycle_clean
                    for i in cycle_cols
                ):
                    dropped += 1
                    continue
            if price_clean and price_cols:
                if not any(
                    i < len(row) and row[i] is not None and _normalize_price_str(row[i]) == price_clean
                    for i in price_cols
                ):
                    dropped += 1
                    continue
            if kw_clean:
                if not any(v is not None and kw_clean in str(v).lower() for v in row):
                    dropped += 1
                    continue
            kept_rows.append(row)
    finally:
        wb.close()

    if dropped == 0:
        return raw_bytes

    out_wb = openpyxl.Workbook(write_only=True)
    out_ws = out_wb.create_sheet(title=sheet_title)
    header_fill = PatternFill(start_color='E8F4FA', end_color='E8F4FA', fill_type='solid')
    header_font = Font(name='Microsoft YaHei', size=10, bold=True, color='0F172A')
    header_align = Alignment(horizontal='center', vertical='center')
    styled_headers = []
    for title in headers:
        cell = WriteOnlyCell(out_ws, value=title)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = header_align
        styled_headers.append(cell)
    out_ws.append(styled_headers)
    for row in kept_rows:
        out_ws.append(list(row))

    buf = io.BytesIO()
    out_wb.save(buf)
    out_wb.close()
    return buf.getvalue()


def _export_price_archive_bytes(
    month: str,
    city_id: str,
    city_name: str,
    project_code: str,
    project_name: str,
    settlement_cycle: str,
    keyword: str,
    price: str = '',
) -> tuple[bytes, str]:
    norm_month, _start_date, _end_date, params = _build_query_params(
        month,
        city_id=city_id,
        project_code=project_code,
        settlement_cycle=settlement_cycle,
        keyword=keyword,
    )
    cancelled = threading.Event()

    def _log(*_a, **_k):
        pass

    tmp_dir = Path(tempfile.mkdtemp(prefix='mdr_price_archive_export_'))
    try:
        target = tmp_dir / '兼职价格档案.xlsx'
        with authenticated(SOURCE, _log, cancelled) as session:
            out_path = _export(session, EXPORT_PATH, params, target, cancelled)
            raw_content = Path(out_path).read_bytes()
        content = _filter_price_archive_workbook(
            raw_content,
            city_name=city_name,
            project_code=project_code,
            project_name=project_name,
            settlement_cycle=settlement_cycle,
            keyword=keyword,
            price=price,
        )
        parts = ['兼职价格档案', norm_month]
        if (project_name or '').strip():
            parts.append(project_name.strip())
        if (city_name or '').strip():
            parts.append(city_name.strip())
        if (settlement_cycle or '').strip():
            parts.append(settlement_cycle.strip())
        price_clean = _normalize_price_str(price)
        if price_clean:
            parts.append(f'单价{price_clean}')
        if (keyword or '').strip():
            parts.append(keyword.strip()[:16])
        filename = '_'.join(parts) + '.xlsx'
        return content, filename
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


class PriceArchiveExportPayload(BaseModel):
    month: str = ''
    city_id: str = ''
    city_name: str = ''
    project_code: str = ''
    project_name: str = ''
    settlement_cycle: str = ''
    keyword: str = ''
    price: str = ''


@router.get('/list')
async def list_price_archive(
    request: Request,
    month: str = Query(default=''),
    city_id: str = Query(default=''),
    project_code: str = Query(default=''),
    settlement_cycle: str = Query(default=''),
    keyword: str = Query(default=''),
    price: str = Query(default=''),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    require_permission(request, 'reports', 'payroll', any_of=True)
    try:
        return await asyncio.to_thread(
            _fetch_price_archive_page,
            month,
            page,
            page_size,
            city_id,
            project_code,
            settlement_cycle,
            keyword,
            price,
        )
    except SourceAuthenticationRequired as exc:
        raise HTTPException(401, str(exc) or '新蓝橙登录已失效，请先完成登录') from None
    except BillCollectionError as exc:
        raise HTTPException(502, str(exc)) from None


@router.get('/options')
async def get_price_archive_options(request: Request):
    require_permission(request, 'reports', 'payroll', any_of=True)
    try:
        return await asyncio.to_thread(_fetch_filter_options)
    except SourceAuthenticationRequired as exc:
        raise HTTPException(401, str(exc) or '新蓝橙登录已失效，请先完成登录') from None
    except BillCollectionError as exc:
        raise HTTPException(502, str(exc)) from None


@router.post('/export')
async def export_price_archive(payload: PriceArchiveExportPayload, request: Request):
    require_permission(request, 'reports', 'payroll', any_of=True)
    try:
        content, filename = await asyncio.to_thread(
            _export_price_archive_bytes,
            payload.month,
            payload.city_id,
            payload.city_name,
            payload.project_code,
            payload.project_name,
            payload.settlement_cycle,
            payload.keyword,
            payload.price,
        )
    except SourceAuthenticationRequired as exc:
        raise HTTPException(401, str(exc) or '新蓝橙登录已失效，请先完成登录') from None
    except BillCollectionError as exc:
        raise HTTPException(409, str(exc)) from None

    encoded = quote(filename)
    return Response(
        content=content,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={
            'Content-Disposition': f"attachment; filename=\"price_archive.xlsx\"; filename*=UTF-8''{encoded}",
            'Cache-Control': 'no-store',
        },
    )
