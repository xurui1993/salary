"""新蓝橙系统「骑手档案」在线查询（条件检索 / 批量名单查询）与 16 列标准导出接口。"""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import re
import shutil
import tempfile
import threading
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel

from binding_source_auth import SourceAuthenticationRequired
from download_accounts import require_permission
from fengshen_bill import BillCollectionError
from lanorange_mdr_download import SOURCE, _export, _json, authenticated
from lanorange_price_archive import _fetch_filter_options

router = APIRouter(prefix='/api/query/rider-archive')

PAGE_PATH = '/admin/hr/archive/page'
EXPORT_PATH = '/admin/hr/archive/export'
MAX_BATCH_QUERIES = 200
MAX_DIRECT_EXPORT_ROWS = 3000

_TOKEN_SPLIT_RE = re.compile(r'[\r\n,，;；\t]+')

EXPORT_COLUMNS = [
    ('项目', 'projectName', 14),
    ('城市', 'cityName', 11),
    ('站点', 'stationName', 24),
    ('骑手ID', 'riderId', 16),
    ('姓名', 'realName', 12),
    ('身份证号', 'idCard', 22),
    ('手机号', 'phone', 15),
    ('入职日期', 'entryDate', 13),
    ('招聘来源', 'recruitSource', 14),
    ('在职状态', 'status', 11),
    ('骑手类型', 'riderType', 12),
    ('是否寒暑假工', 'vacationWorker', 13),
    ('推荐人身份证号', 'referrerIdCard', 22),
    ('推荐人/招聘人', 'referrerName', 14),
    ('离职日期', 'leaveDate', 13),
    ('解除合作类别', 'exitType', 16),
]


def parse_batch_queries(raw_queries: list[str] | str) -> list[str]:
    """拆分、去空、保序去重批量查询名单（最多 MAX_BATCH_QUERIES 条）。"""
    items: list[str] = []
    if isinstance(raw_queries, str):
        pieces = _TOKEN_SPLIT_RE.split(raw_queries)
    else:
        pieces = []
        for entry in raw_queries or []:
            pieces.extend(_TOKEN_SPLIT_RE.split(str(entry or '')))
    seen: set[str] = set()
    for piece in pieces:
        token = piece.strip()
        if not token or token in seen:
            continue
        seen.add(token)
        items.append(token)
        if len(items) >= MAX_BATCH_QUERIES:
            break
    return items


def _pick(row: dict, *keys: str) -> str:
    for key in keys:
        val = row.get(key)
        if val is not None and str(val).strip() != '':
            return str(val).strip()
    return ''


def _format_vacation_worker(row: dict) -> str:
    val = row.get('vacationWorker')
    if val is None or str(val).strip() == '':
        val = row.get('isVacationWorker')
    if val is None or str(val).strip() == '':
        return ''
    text = str(val).strip().lower()
    if text in ('1', 'true', 'yes', '是'):
        return '是'
    if text in ('0', 'false', 'no', '否'):
        return '否'
    return str(val).strip()


def normalize_archive_row(row: dict, matched_query: str = '') -> dict:
    if not isinstance(row, dict):
        return {}
    status_text = _pick(
        row,
        'employmentStatusName',
        'workStatusName',
        'onJobStatusName',
        'jobStatusName',
        'statusName',
        'empStatusName',
        'employmentStatus',
        'workStatus',
        'onJobStatus',
        'status',
    )
    status_map = {
        '1': '在职',
        '2': '离职',
        '0': '离职',
        'on_job': '在职',
        'resigned': '离职',
        'active': '在职',
        'inactive': '离职',
    }
    status_display = status_map.get(status_text.lower(), status_text)
    record_id = _pick(row, 'id', 'archiveId', 'employeeId', 'riderId', 'idCard')
    normalized = {
        'id': record_id,
        'projectName': _pick(row, 'projectName', 'project', 'projectCode'),
        'projectCode': _pick(row, 'projectCode', 'project'),
        'cityId': _pick(row, 'cityId'),
        'cityName': _pick(row, 'cityName', 'city', 'areaName'),
        'stationName': _pick(row, 'pointName', 'stationName', 'siteName', 'teamName', 'deptName', 'storeName'),
        'riderId': _pick(row, 'riderId', 'fengshenRiderId', 'thirdRiderId', 'employeeNo', 'empNo', 'jobNo', 'staffNo'),
        'realName': _pick(row, 'realName', 'name', 'riderName', 'employeeName', 'userName'),
        'idCard': _pick(row, 'idCard', 'idCardNo', 'idNumber', 'certNo'),
        'phone': _pick(row, 'mobile', 'phone', 'phoneNumber', 'tel'),
        'entryDate': _pick(row, 'entryDate', 'hireDate', 'joinDate', 'onboardDate', 'createDate')[:10],
        'recruitSource': _pick(row, 'recruitSource', 'recruitChannel', 'sourceName', 'sourceTypeName'),
        'status': status_display,
        'riderType': _pick(row, 'riderTypeName', 'riderAttribute', 'jobTypeName', 'workTypeName', 'employmentTypeName', 'postName'),
        'vacationWorker': _format_vacation_worker(row),
        'referrerIdCard': _pick(row, 'referrerIdCard', 'recommenderIdCard'),
        'referrerName': _pick(row, 'referrerName', 'recommenderName', 'recruiterName'),
        'leaveDate': _pick(row, 'leaveDate', 'resignDate', 'exitDate', 'quitDate', 'dimissionDate')[:10],
        'exitType': _pick(row, 'exitType', 'exitTypeName', 'leaveReason', 'leaveType'),
        'updatedAt': _pick(row, 'updatedAt', 'updateTime', 'modifyTime'),
    }
    if matched_query:
        normalized['matchedQuery'] = matched_query
    return normalized


def _build_query_params(
    *,
    city_id: str = '',
    project_code: str = '',
    status: str = '',
    keyword: str = '',
) -> list[tuple[str, str]]:
    params: list[tuple[str, str]] = [('postType', 'rider')]
    if (city_id or '').strip():
        params.append(('cityId', city_id.strip()))
    if (project_code or '').strip():
        params.append(('projectCode', project_code.strip()))
    st = (status or '').strip()
    if st in ('1', '2'):
        params.append(('employmentStatus', st))
    elif st == '0':
        params.append(('employmentStatus', '2'))
    if (keyword or '').strip():
        params.append(('keyword', keyword.strip()))
    return params


def _extract_rows_and_total(data) -> tuple[list[dict], int]:
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)], len(data)
    if isinstance(data, dict):
        raw_items = data.get('list') or data.get('records') or data.get('rows') or []
        items = [r for r in raw_items if isinstance(r, dict)]
        raw_total = data.get('total') if data.get('total') is not None else len(items)
        try:
            total = int(raw_total)
        except (TypeError, ValueError):
            total = len(items)
        return items, total
    return [], 0


def _fetch_rider_archive_page(
    page: int,
    page_size: int,
    city_id: str,
    project_code: str,
    status: str,
    keyword: str,
) -> dict:
    params = _build_query_params(
        city_id=city_id,
        project_code=project_code,
        status=status,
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

    raw_items, total = _extract_rows_and_total(data)
    items = [normalize_archive_row(row) for row in raw_items]
    return {
        'items': items,
        'total': total,
        'page': page,
        'page_size': page_size,
    }


def _fetch_rider_archive_batch(
    queries: list[str],
    city_id: str,
    project_code: str,
    status: str,
) -> dict:
    tokens = parse_batch_queries(queries)
    if not tokens:
        return {
            'items': [],
            'total': 0,
            'query_count': 0,
            'matched_queries': [],
            'unmatched_queries': [],
        }

    cancelled = threading.Event()

    def _log(*_a, **_k):
        pass

    items: list[dict] = []
    seen_keys: set[tuple[str, str, str, str]] = set()
    matched_queries: list[str] = []
    unmatched_queries: list[str] = []

    with authenticated(SOURCE, _log, cancelled) as session:
        for token in tokens:
            params = _build_query_params(
                city_id=city_id,
                project_code=project_code,
                status=status,
                keyword=token,
            )
            data = _json(
                session,
                PAGE_PATH,
                params + [('pageNum', '1'), ('pageSize', '20')],
                _log,
            )
            raw_rows, _ = _extract_rows_and_total(data)
            if not raw_rows:
                unmatched_queries.append(token)
                continue
            matched_queries.append(token)
            for raw in raw_rows:
                norm = normalize_archive_row(raw, matched_query=token)
                dedupe_key = (
                    norm.get('id') or '',
                    norm.get('riderId') or '',
                    norm.get('idCard') or '',
                    norm.get('stationName') or '',
                )
                if any(dedupe_key) and dedupe_key in seen_keys:
                    continue
                if any(dedupe_key):
                    seen_keys.add(dedupe_key)
                items.append(norm)

    return {
        'items': items,
        'total': len(items),
        'query_count': len(tokens),
        'matched_queries': matched_queries,
        'unmatched_queries': unmatched_queries,
    }


def build_batch_export_workbook(items: list[dict], unmatched_queries: list[str] | None = None) -> bytes:
    """严格按 16 列标准顺序生成骑手档案 Excel 工作簿。"""
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = '骑手档案查询结果'

    header_fill = PatternFill(start_color='E8F4FA', end_color='E8F4FA', fill_type='solid')
    header_font = Font(name='Microsoft YaHei', size=10, bold=True, color='0F172A')
    body_font = Font(name='Microsoft YaHei', size=10, color='1E293B')
    thin = Side(border_style='thin', color='CBD5E1')
    cell_border = Border(left=thin, right=thin, top=thin, bottom=thin)

    for col_idx, (title, _key, width) in enumerate(EXPORT_COLUMNS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=title)
        cell.fill = header_fill
        cell.font = header_font
        cell.border = cell_border
        cell.alignment = Alignment(horizontal='center', vertical='center')
        ws.column_dimensions[openpyxl.utils.get_column_letter(col_idx)].width = width
    ws.row_dimensions[1].height = 24
    ws.freeze_panes = 'A2'

    text_cols = {'riderId', 'phone', 'idCard', 'referrerIdCard'}
    for row_idx, item in enumerate(items, start=2):
        for col_idx, (_title, key, _width) in enumerate(EXPORT_COLUMNS, start=1):
            val = str(item.get(key) or '')
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.font = body_font
            cell.border = cell_border
            if key in text_cols:
                cell.number_format = '@'

    if unmatched_queries:
        ws_miss = wb.create_sheet('未命中名单')
        cell = ws_miss.cell(row=1, column=1, value='未匹配到档案的查询关键词')
        cell.fill = header_fill
        cell.font = header_font
        cell.border = cell_border
        ws_miss.column_dimensions['A'].width = 30
        for row_idx, token in enumerate(unmatched_queries, start=2):
            c = ws_miss.cell(row=row_idx, column=1, value=token)
            c.font = body_font
            c.border = cell_border
            c.number_format = '@'

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _status_display_label(status: str) -> str:
    st = (status or '').strip()
    if st == '1':
        return '在职'
    if st in ('0', '2'):
        return '离职'
    return st


def _filter_rider_archive_workbook(
    raw_bytes: bytes,
    *,
    city_name: str = '',
    project_code: str = '',
    project_name: str = '',
    status: str = '',
    keyword: str = '',
) -> bytes:
    """流式校验上游导出的骑手档案 Excel（O(N) 线性过滤，避免大表卡顿）。"""
    city_clean = (city_name or '').strip().rstrip('市')
    proj_code_clean = (project_code or '').strip().lower()
    proj_name_clean = (project_name or '').strip().lower()
    status_label = _status_display_label(status)
    kw_clean = (keyword or '').strip().lower()
    if not any((city_clean, proj_code_clean, proj_name_clean, status_label, kw_clean)):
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
        sheet_title = ws.title or '骑手档案'
        row_iter = ws.iter_rows(values_only=True)
        header_row = next(row_iter, None)
        if not header_row:
            return raw_bytes

        headers = [str(v or '').strip() for v in header_row]
        city_cols = [i for i, h in enumerate(headers) if '城市' in h]
        proj_cols = [i for i, h in enumerate(headers) if '项目' in h]
        status_cols = [i for i, h in enumerate(headers) if '状态' in h]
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
            if status_label and status_cols:
                if not any(
                    i < len(row) and row[i] is not None and str(row[i]).strip() == status_label
                    for i in status_cols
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


def _export_filter_archive_bytes(
    city_id: str,
    city_name: str,
    project_code: str,
    project_name: str,
    status: str,
    keyword: str,
) -> tuple[bytes, str]:
    params = _build_query_params(
        city_id=city_id,
        project_code=project_code,
        status=status,
        keyword=keyword,
    )
    cancelled = threading.Event()

    def _log(*_a, **_k):
        pass

    status_label = _status_display_label(status)
    parts = ['骑手档案', dt.date.today().isoformat()]
    if (city_name or '').strip():
        parts.append(city_name.strip())
    if (project_name or '').strip():
        parts.append(project_name.strip())
    if status_label:
        parts.append(status_label)
    if (keyword or '').strip():
        parts.append(keyword.strip()[:16])
    filename = '_'.join(parts) + '.xlsx'

    with authenticated(SOURCE, _log, cancelled) as session:
        first = _json(session, PAGE_PATH, params + [('pageNum', '1'), ('pageSize', '200')], _log)
        first_rows, total = _extract_rows_and_total(first)
        if total <= MAX_DIRECT_EXPORT_ROWS:
            all_items = [normalize_archive_row(row) for row in first_rows]
            page_num = 2
            while len(all_items) < total and page_num <= 20:
                nxt = _json(session, PAGE_PATH, params + [('pageNum', str(page_num)), ('pageSize', '200')], _log)
                nxt_rows, _ = _extract_rows_and_total(nxt)
                if not nxt_rows:
                    break
                all_items.extend(normalize_archive_row(row) for row in nxt_rows)
                page_num += 1
            return build_batch_export_workbook(all_items), filename

        tmp_dir = Path(tempfile.mkdtemp(prefix='mdr_rider_archive_export_'))
        try:
            target = tmp_dir / '骑手档案.xlsx'
            out_path = _export(session, EXPORT_PATH, params, target, cancelled)
            raw_content = Path(out_path).read_bytes()
            filtered = _filter_rider_archive_workbook(
                raw_content,
                city_name=city_name,
                project_code=project_code,
                project_name=project_name,
                status=status,
                keyword=keyword,
            )
            return filtered, filename
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


class RiderArchiveBatchPayload(BaseModel):
    queries: list[str] = []
    city_id: str = ''
    project_code: str = ''
    status: str = ''


class RiderArchiveExportPayload(BaseModel):
    mode: str = 'filter'
    city_id: str = ''
    city_name: str = ''
    project_code: str = ''
    project_name: str = ''
    status: str = ''
    keyword: str = ''
    queries: list[str] = []


@router.get('/options')
async def get_rider_archive_options(request: Request):
    require_permission(request, 'reports', 'payroll', any_of=True)
    try:
        return await asyncio.to_thread(_fetch_filter_options)
    except SourceAuthenticationRequired as exc:
        raise HTTPException(401, str(exc) or '新蓝橙登录已失效，请先完成登录') from None
    except BillCollectionError as exc:
        raise HTTPException(502, str(exc)) from None


@router.get('/list')
async def list_rider_archive(
    request: Request,
    city_id: str = Query(default=''),
    project_code: str = Query(default=''),
    status: str = Query(default=''),
    keyword: str = Query(default=''),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    require_permission(request, 'reports', 'payroll', any_of=True)
    try:
        return await asyncio.to_thread(
            _fetch_rider_archive_page,
            page,
            page_size,
            city_id,
            project_code,
            status,
            keyword,
        )
    except SourceAuthenticationRequired as exc:
        raise HTTPException(401, str(exc) or '新蓝橙登录已失效，请先完成登录') from None
    except BillCollectionError as exc:
        raise HTTPException(502, str(exc)) from None


@router.post('/batch')
async def batch_query_rider_archive(payload: RiderArchiveBatchPayload, request: Request):
    require_permission(request, 'reports', 'payroll', any_of=True)
    try:
        return await asyncio.to_thread(
            _fetch_rider_archive_batch,
            payload.queries,
            payload.city_id,
            payload.project_code,
            payload.status,
        )
    except SourceAuthenticationRequired as exc:
        raise HTTPException(401, str(exc) or '新蓝橙登录已失效，请先完成登录') from None
    except BillCollectionError as exc:
        raise HTTPException(502, str(exc)) from None


@router.post('/export')
async def export_rider_archive(payload: RiderArchiveExportPayload, request: Request):
    require_permission(request, 'reports', 'payroll', any_of=True)
    try:
        if payload.mode == 'batch' or payload.queries:
            result = await asyncio.to_thread(
                _fetch_rider_archive_batch,
                payload.queries,
                payload.city_id,
                payload.project_code,
                payload.status,
            )
            content = build_batch_export_workbook(result['items'], result['unmatched_queries'])
            filename = f"骑手档案_名单查询_{dt.date.today().isoformat()}.xlsx"
        else:
            content, filename = await asyncio.to_thread(
                _export_filter_archive_bytes,
                payload.city_id,
                payload.city_name,
                payload.project_code,
                payload.project_name,
                payload.status,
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
            'Content-Disposition': f"attachment; filename=\"rider_archive.xlsx\"; filename*=UTF-8''{encoded}",
            'Cache-Control': 'no-store',
        },
    )
