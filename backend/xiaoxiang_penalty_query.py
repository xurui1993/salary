"""灯塔查询 → 扣款明细：按月实时拉取小象灯塔扣罚数据（5 分钟服务端缓存）、组合筛选分页与按当前筛选结果导出 Excel。"""
from __future__ import annotations

import asyncio
import datetime as dt
import math
from pathlib import Path
import tempfile
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response

from download_accounts import require_permission
from fengshen_bill import BillCollectionError
import xiaoxiang_lighthouse as xl
import xiaoxiang_penalty as xp

router = APIRouter(prefix='/api/lighthouse/penalty-detail')


def _default_month() -> str:
    return dt.datetime.now(xp._TZ).strftime('%Y-%m')


def _parse_categories(raw: str) -> list[str]:
    if not raw or not raw.strip():
        return []
    return [part.strip() for part in raw.split(',') if part.strip()]


def _strip_internal_fields(item: dict) -> dict:
    return {k: v for k, v in item.items() if not k.startswith('_')}


def _load_month_or_raise(month: str, force_refresh: bool) -> dict:
    try:
        return xp.fetch_month_penalty_cached(month, force_refresh=force_refresh)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except xl.SessionExpired as exc:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise HTTPException(409, {
            'code': 'XIAOXIANG_AUTH_REQUIRED',
            'message': str(exc) or '小象灯塔登录态已失效，请先在平台连接中完成小象灯塔认证',
        }) from None
    except (xl.LighthouseError, BillCollectionError) as exc:
        raise HTTPException(502, str(exc)) from None


@router.get('/query')
async def query_penalty_detail(
    request: Request,
    month: str = Query(default=''),
    categories: str = Query(default=''),
    city: str = Query(default=''),
    site: str = Query(default=''),
    penalty_object: str = Query(default=''),
    violator_id: str = Query(default=''),
    violator_name: str = Query(default=''),
    order_id: str = Query(default=''),
    judge_order_id: str = Query(default=''),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=10, le=200),
    refresh: bool = Query(default=False),
):
    require_permission(request, 'reports', 'payroll', any_of=True)
    target_month = (month or '').strip() or _default_month()
    entry = await asyncio.to_thread(_load_month_or_raise, target_month, refresh)

    matched, summary = xp.filter_penalty_items(
        entry['items'],
        categories=_parse_categories(categories),
        city=city,
        site=site,
        penalty_object=penalty_object,
        violator_id=violator_id,
        violator_name=violator_name,
        order_id=order_id,
        judge_order_id=judge_order_id,
    )
    total = len(matched)
    total_pages = max(1, math.ceil(total / page_size)) if total else 1
    safe_page = min(page, total_pages)
    start_idx = (safe_page - 1) * page_size
    page_items = [_strip_internal_fields(it) for it in matched[start_idx:start_idx + page_size]]

    return {
        'month': entry['month'],
        'start_date': entry['start_date'],
        'end_date': entry['end_date'],
        'fetched_at': entry['fetched_at'],
        'stats': entry['stats'],
        'summary': summary,
        'options': {
            'categories': [*xp.CATEGORY_ORDER, xp.OTHER_CATEGORY],
            'cities': entry['cities'],
            'sites': entry['sites'],
            'city_sites': entry['city_sites'],
            'penalty_objects': ['配送员', '合作商'],
        },
        'pagination': {
            'page': safe_page,
            'page_size': page_size,
            'total': total,
            'total_pages': total_pages,
        },
        'items': page_items,
    }


@router.get('/export')
async def export_penalty_detail(
    request: Request,
    month: str = Query(default=''),
    categories: str = Query(default=''),
    city: str = Query(default=''),
    site: str = Query(default=''),
    penalty_object: str = Query(default=''),
    violator_id: str = Query(default=''),
    violator_name: str = Query(default=''),
    order_id: str = Query(default=''),
    judge_order_id: str = Query(default=''),
    refresh: bool = Query(default=False),
):
    require_permission(request, 'reports', 'payroll', any_of=True)
    target_month = (month or '').strip() or _default_month()
    entry = await asyncio.to_thread(_load_month_or_raise, target_month, refresh)

    matched, _ = xp.filter_penalty_items(
        entry['items'],
        categories=_parse_categories(categories),
        city=city,
        site=site,
        penalty_object=penalty_object,
        violator_id=violator_id,
        violator_name=violator_name,
        order_id=order_id,
        judge_order_id=judge_order_id,
    )
    matched_ids = {it['id'] for it in matched}
    month_num = int(target_month[5:7])
    mmdd = dt.datetime.now(xp._TZ).strftime('%m%d')
    filename = f'{month_num}月扣款明细查询导出{mmdd}.xlsx'

    def _build_bytes() -> bytes:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = xp.export_filtered_penalty_workbook(
                entry['classified'],
                matched_ids,
                Path(tmp) / filename,
            )
            return out_path.read_bytes()

    content = await asyncio.to_thread(_build_bytes)
    encoded = quote(filename)
    return Response(
        content=content,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={
            'Content-Disposition': f"attachment; filename=\"penalty_detail.xlsx\"; filename*=UTF-8''{encoded}",
            'Cache-Control': 'no-store',
        },
    )
