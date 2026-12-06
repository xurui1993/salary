"""新蓝橙「超期提审」列表查询、详情查看与横转纵日价导出。"""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
import tempfile
import threading
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from starlette.background import BackgroundTask

from binding_source_auth import SourceAuthenticationRequired
from binding_sources_http import authenticated
from download_accounts import require_account
from fengshen_bill import BillCollectionError
from lanorange_mdr_download import _json as mdr_json

router = APIRouter(prefix='/api/parttime/overdue-review')

OVERDUE_PAGE_PATH = '/admin/part-time-price/overdue/page'
OVERDUE_DETAIL_PATH = '/admin/part-time-price/overdue/{overdue_id}'

VERTICAL_HEADERS = (
    '日期',
    '城市',
    '站点名称',
    '风神骑手ID',
    '风神骑手姓名',
    '身份证号',
    '手机号',
    '价格',
    '上期单价',
    '结算周期',
    '项目名称',
    '审批编号',
    '审批状态',
    '备注',
)


def _noop_log(*_args, **_kwargs):
    pass


def _extract_dates(overdue: dict, riders: list[dict]) -> list[str]:
    dates: set[str] = set()
    for rider in riders:
        day_prices = rider.get('dayPrices')
        if isinstance(day_prices, dict):
            for key in day_prices:
                if key:
                    dates.add(str(key).strip())
    if not dates:
        start_raw = str(overdue.get('segmentStart') or '').strip()[:10]
        end_raw = str(overdue.get('segmentEnd') or '').strip()[:10]
        try:
            start = dt.date.fromisoformat(start_raw)
            end = dt.date.fromisoformat(end_raw)
            cur = start
            while cur <= end and (cur - start).days <= 62:
                dates.add(cur.isoformat())
                cur += dt.timedelta(days=1)
        except ValueError:
            pass
    return sorted(dates)


def _is_non_empty_price(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _format_price_value(value):
    if isinstance(value, (int, float)):
        return int(value) if float(value).is_integer() else float(value)
    text = str(value).strip()
    try:
        num = float(text)
        return int(num) if num.is_integer() else num
    except ValueError:
        return text


def pivot_overdue_to_vertical_rows(overdue: dict, riders: list[dict]) -> list[list]:
    """将横向 dayPrices（骑手 × 日期）转换为纵向明细行，跳过空价日期。"""
    city = str(overdue.get('cityName') or '').strip()
    cycle = str(overdue.get('settlementCycle') or '').strip()
    project = str(overdue.get('projectName') or '').strip()
    approval_no = str(overdue.get('approvalNo') or '').strip()
    status_name = str(overdue.get('flowStatusName') or '').strip()

    rows: list[list] = []
    for rider in riders:
        if not isinstance(rider, dict):
            continue
        day_prices = rider.get('dayPrices')
        if not isinstance(day_prices, dict) or not day_prices:
            continue
        station = str(rider.get('pointName') or '').strip()
        rider_id = str(rider.get('riderId') or '').strip()
        rider_name = str(rider.get('realName') or '').strip()
        id_card = str(rider.get('idCard') or '').strip()
        mobile = str(rider.get('mobile') or '').strip()
        prev_price = rider.get('prevPrice')
        prev_val = _format_price_value(prev_price) if _is_non_empty_price(prev_price) else ''
        remark = str(rider.get('remark') or '').strip()

        for date_str in sorted(str(k).strip() for k in day_prices.keys() if k):
            raw_price = day_prices.get(date_str)
            if not _is_non_empty_price(raw_price):
                continue
            rows.append([
                date_str,
                city,
                station,
                rider_id,
                rider_name,
                id_card,
                mobile,
                _format_price_value(raw_price),
                prev_val,
                cycle,
                project,
                approval_no,
                status_name,
                remark,
            ])
    return rows


def build_vertical_workbook(rows: list[list], target: Path) -> Path:
    """生成对齐兼职价格档案口径的纵向日价工作簿。"""
    wb = Workbook()
    ws = wb.active
    ws.title = '超期提审日价明细'
    ws.freeze_panes = 'A2'

    header_font = Font(name='微软雅黑', size=10, bold=True, color='FF000000')
    data_font = Font(name='微软雅黑', size=10, color='FF000000')
    header_fill = PatternFill(fill_type='solid', start_color='FFF8CBAD', end_color='FFF8CBAD')
    center = Alignment(horizontal='center', vertical='center')
    thin = Side(style='thin', color='FFD9D9D9')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    text_cols = {1, 4, 6, 7, 12}  # 日期、骑手ID、身份证号、手机号、审批编号

    ws.append(list(VERTICAL_HEADERS))
    for col_idx in range(1, len(VERTICAL_HEADERS) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center
        cell.border = border

    widths = [len(h) * 2 + 4 for h in VERTICAL_HEADERS]
    for row_idx, row in enumerate(rows, start=2):
        ws.append(row)
        for col_idx, val in enumerate(row, start=1):
            cell = ws.cell(row=row_idx, column=col_idx)
            cell.font = data_font
            cell.alignment = center
            cell.border = border
            if col_idx in text_cols:
                cell.number_format = '@'
            if val is not None:
                text = str(val)
                est = sum(2 if ord(ch) > 127 else 1 for ch in text) + 3
                if est > widths[col_idx - 1]:
                    widths[col_idx - 1] = est

    for col_idx, raw_w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = max(11, min(raw_w, 46))

    wb.save(target)
    wb.close()
    return target


def _fetch_overdue_list(page: int, page_size: int, month: str = '', city: str = '',
                        status: str = '', keyword: str = '') -> dict:
    cancelled = threading.Event()
    params: list[tuple[str, str]] = [('pageNum', str(page)), ('pageSize', str(page_size))]
    if month:
        params.append(('month', month))
    if status:
        params.append(('flowStatus', status))
    with authenticated('lanorange_mdr', _noop_log, cancelled) as session:
        data = mdr_json(session, OVERDUE_PAGE_PATH, params, _noop_log) or {}
    raw_list = data.get('list') or data.get('records') or []
    items = [item for item in raw_list if isinstance(item, dict)]
    if month:
        items = [item for item in items if not item.get('priceMonth') or str(item.get('priceMonth')).strip().startswith(month)]
    if city:
        city_clean = city.strip().rstrip('市')
        items = [
            item for item in items
            if city_clean in str(item.get('cityName') or '')
        ]
    if keyword:
        kw = keyword.strip().lower()
        items = [
            item for item in items
            if kw in str(item.get('approvalNo') or '').lower()
            or kw in str(item.get('cityName') or '').lower()
            or kw in str(item.get('originatorName') or '').lower()
            or kw in str(item.get('projectName') or '').lower()
        ]
    total = data.get('total')
    if city or keyword:
        total = len(items)
    elif not isinstance(total, int):
        total = len(items)
    return {
        'items': items,
        'total': total,
        'page': page,
        'page_size': page_size,
    }


def _fetch_overdue_detail(overdue_id: int) -> dict:
    cancelled = threading.Event()
    with authenticated('lanorange_mdr', _noop_log, cancelled) as session:
        data = mdr_json(session, OVERDUE_DETAIL_PATH.format(overdue_id=overdue_id), [], _noop_log) or {}
    overdue = data.get('overdue') if isinstance(data.get('overdue'), dict) else {}
    riders = data.get('riders') if isinstance(data.get('riders'), list) else []
    dates = _extract_dates(overdue, riders)
    return {
        'overdue': overdue,
        'dates': dates,
        'riders': riders,
    }


@router.get('/list')
def list_overdue_reviews(
    request: Request,
    page: int = 1,
    page_size: int = 20,
    month: str = '',
    city: str = '',
    status: str = '',
    keyword: str = '',
):
    require_account(request)
    page = max(1, page)
    page_size = max(1, min(page_size, 100))
    try:
        return _fetch_overdue_list(page, page_size, month=month.strip(), city=city.strip(),
                                   status=status.strip(), keyword=keyword.strip())
    except SourceAuthenticationRequired as exc:
        raise HTTPException(401, str(exc) or '新蓝橙登录已失效，请先完成新蓝橙登录认证') from None
    except BillCollectionError as exc:
        raise HTTPException(502, str(exc)) from None


@router.get('/{overdue_id}')
def get_overdue_review_detail(overdue_id: int, request: Request):
    require_account(request)
    if overdue_id <= 0:
        raise HTTPException(400, '超期提审单号无效')
    try:
        return _fetch_overdue_detail(overdue_id)
    except SourceAuthenticationRequired as exc:
        raise HTTPException(401, str(exc) or '新蓝橙登录已失效，请先完成新蓝橙登录认证') from None
    except BillCollectionError as exc:
        raise HTTPException(502, str(exc)) from None


@router.post('/export')
async def export_overdue_reviews(request: Request):
    require_account(request)
    body = await request.json()
    raw_ids = body.get('ids') if isinstance(body, dict) else None
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(400, '请至少选择 1 条超期提审记录进行导出')
    ids: list[int] = []
    for item in raw_ids:
        try:
            val = int(item)
        except (TypeError, ValueError):
            continue
        if val > 0 and val not in ids:
            ids.append(val)
    if not ids:
        raise HTTPException(400, '所选超期提审单号无效')
    if len(ids) > 50:
        raise HTTPException(400, '单次最多导出 50 条超期提审记录')

    cancelled = threading.Event()
    all_rows: list[list] = []
    label_parts: list[str] = []
    try:
        with authenticated('lanorange_mdr', _noop_log, cancelled) as session:
            for oid in ids:
                data = mdr_json(session, OVERDUE_DETAIL_PATH.format(overdue_id=oid), [], _noop_log) or {}
                overdue = data.get('overdue') if isinstance(data.get('overdue'), dict) else {}
                riders = data.get('riders') if isinstance(data.get('riders'), list) else []
                rows = pivot_overdue_to_vertical_rows(overdue, riders)
                all_rows.extend(rows)
                if len(ids) == 1:
                    city = str(overdue.get('cityName') or '').strip()
                    month = str(overdue.get('priceMonth') or '').strip()
                    approval_no = str(overdue.get('approvalNo') or oid).strip()
                    label_parts = [p for p in (city, month, approval_no) if p]
    except SourceAuthenticationRequired as exc:
        raise HTTPException(401, str(exc) or '新蓝橙登录已失效，请先完成新蓝橙登录认证') from None
    except BillCollectionError as exc:
        raise HTTPException(502, str(exc)) from None

    if not all_rows:
        raise HTTPException(400, '所选超期提审记录中没有可导出的有效骑手日价数据')

    stamp = dt.datetime.now().strftime('%m%d_%H%M')
    if len(ids) == 1 and label_parts:
        filename = f"超期提审日价_{'_'.join(label_parts)}.xlsx"
    else:
        filename = f"超期提审日价汇总_{len(ids)}单_{stamp}.xlsx"

    fd, tmp_name = tempfile.mkstemp(prefix='overdue_export_', suffix='.xlsx')
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        build_vertical_workbook(all_rows, tmp_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    encoded = quote(filename)
    headers = {
        'Content-Disposition': f"attachment; filename=\"overdue_review.xlsx\"; filename*=UTF-8''{encoded}",
    }
    return FileResponse(
        path=str(tmp_path),
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        filename=filename,
        headers=headers,
        background=BackgroundTask(tmp_path.unlink, missing_ok=True),
    )
