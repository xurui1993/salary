"""新蓝橙系统「兼职价格档案」在线查询（按月份筛选）与全量导出接口。"""
from __future__ import annotations

import asyncio
import calendar
import datetime as dt
from pathlib import Path
import shutil
import tempfile
import threading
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
    first_of_this = today.replace(day=1)
    prev_last = first_of_this - dt.timedelta(days=1)
    norm_month = f'{prev_last.year:04d}-{prev_last.month:02d}'
    return norm_month, f'{norm_month}-01', prev_last.isoformat()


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
) -> dict:
    norm_month, start_date, end_date, params = _build_query_params(
        month,
        city_id=city_id,
        project_code=project_code,
        settlement_cycle=settlement_cycle,
        keyword=keyword,
    )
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

    items = data.get('list') or data.get('records') or []
    total = int(data.get('total') or 0)
    return {
        'items': items,
        'total': total,
        'page': page,
        'page_size': page_size,
        'month': norm_month,
        'start_date': start_date,
        'end_date': end_date,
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
    }


def _export_price_archive_bytes(
    month: str,
    city_id: str,
    city_name: str,
    project_code: str,
    settlement_cycle: str,
    keyword: str,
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
            content = Path(out_path).read_bytes()
        parts = ['兼职价格档案', norm_month]
        if (city_name or '').strip():
            parts.append(city_name.strip())
        if (settlement_cycle or '').strip():
            parts.append(settlement_cycle.strip())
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
    settlement_cycle: str = ''
    keyword: str = ''


@router.get('/list')
async def list_price_archive(
    request: Request,
    month: str = Query(default=''),
    city_id: str = Query(default=''),
    project_code: str = Query(default=''),
    settlement_cycle: str = Query(default=''),
    keyword: str = Query(default=''),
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
            payload.settlement_cycle,
            payload.keyword,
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
