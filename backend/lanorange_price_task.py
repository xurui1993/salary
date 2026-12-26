"""新蓝橙「任务价格」查询、系统站点模板生成与 Excel 批量创建价格任务。

已核实平台前端接口契约（mdr.lanchengsz.cn/part-time-price/task）：
- GET  /admin/part-time-price/task/group/page     分页查询城市级价格任务组
- GET  /admin/part-time-price/task/group/details  查询城市任务组下的站点明细
- POST /admin/part-time-price/task/group/create   按项目+城市批量创建价格任务（状态：未确认）
"""
from __future__ import annotations

import calendar
import datetime as dt
from decimal import Decimal, InvalidOperation
import io
import json
import os
from pathlib import Path
import re
import tempfile
import threading
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from binding_source_auth import SourceAuthenticationRequired
from binding_sources_http import authenticated
from download_accounts import require_permission
from fengshen_bill import BillCollectionError
import lanorange_mdr_directory as mdr_dir
from lanorange_mdr_download import TIMEOUT, _base as mdr_base, _json as mdr_json

router = APIRouter(prefix='/api/parttime/price-task')

GROUP_PAGE_PATH = '/admin/part-time-price/task/group/page'
GROUP_DETAILS_PATH = '/admin/part-time-price/task/group/details'
GROUP_CREATE_PATH = '/admin/part-time-price/task/group/create'

VALID_CYCLES = ('周结', '半月结', '月结', '日结')
VALID_CYCLE_SET = frozenset(VALID_CYCLES)
TASK_STATUS_OPTIONS = (
    {'value': 0, 'label': '未确认'},
    {'value': 1, 'label': '部分确认'},
    {'value': 2, 'label': '已确认'},
)

TEMPLATE_HEADERS = (
    '项目名称',
    '城市名称',
    '站点名称',
    '结算周期',
    '单价上限',
    '日结日期（仅日结填）',
)


def _noop_log(*_args, **_kwargs):
    pass


def _mdr_post_json(session, path: str, body: dict):
    response = session.post(mdr_base(path), json=body, timeout=TIMEOUT, allow_redirects=False)
    if response.status_code in (401, 403):
        raise SourceAuthenticationRequired('新蓝橙登录已失效，请重新登录认证')
    if response.status_code != 200:
        raise BillCollectionError(f'新蓝橙提交失败（HTTP {response.status_code}）')
    try:
        payload = response.json()
    except ValueError:
        raise BillCollectionError('新蓝橙提交返回内容无法解析，请检查平台状态') from None
    if not isinstance(payload, dict):
        raise BillCollectionError('新蓝橙提交响应结构异常')
    code = str(payload.get('code'))
    if code == '401':
        raise SourceAuthenticationRequired('新蓝橙登录已失效，请重新登录认证')
    if code not in ('200', '0'):
        message = str(payload.get('msg') or payload.get('message') or '提交失败')
        raise BillCollectionError(message[:200])
    return payload.get('data')


def _handle_error(exc: Exception):
    if isinstance(exc, SourceAuthenticationRequired):
        raise HTTPException(status_code=401, detail=str(exc)) from None
    if isinstance(exc, BillCollectionError):
        raise HTTPException(status_code=400, detail=str(exc)) from None
    raise HTTPException(status_code=502, detail=f'新蓝橙接口调用失败：{exc}') from None


def _month_days(month: str) -> int:
    if not re.fullmatch(r'\d{4}-\d{2}', month or ''):
        raise HTTPException(status_code=400, detail='结算月份格式须为 YYYY-MM')
    year, mon = int(month[:4]), int(month[5:7])
    if not (1 <= mon <= 12):
        raise HTTPException(status_code=400, detail='结算月份无效')
    return calendar.monthrange(year, mon)[1]


def default_week_segments(month: str) -> list[dict[str, str]]:
    days = _month_days(month)
    bounds = ((1, 7), (8, 15), (16, 22), (23, days))
    return [
        {'start': f'{month}-{s:02d}', 'end': f'{month}-{e:02d}'}
        for s, e in bounds
    ]


def validate_week_segments(month: str, segments: list[dict] | None) -> list[dict[str, str]]:
    total_days = _month_days(month)
    if not segments:
        return default_week_segments(month)
    if len(segments) != 4:
        raise HTTPException(status_code=400, detail='周结周期必须为 4 个周期')
    prefix = f'{month}-'
    expected_day = 1
    normalized: list[dict[str, str]] = []
    for seg in segments:
        start = str((seg or {}).get('start') or '').strip()
        end = str((seg or {}).get('end') or '').strip()
        if not start.startswith(prefix) or not end.startswith(prefix):
            raise HTTPException(status_code=400, detail='周结周期日期必须落在当前结算月份内')
        try:
            s_day = int(start[8:10])
            e_day = int(end[8:10])
        except ValueError:
            raise HTTPException(status_code=400, detail='周结周期日期格式无效') from None
        if s_day != expected_day or s_day > e_day or e_day > total_days:
            raise HTTPException(status_code=400, detail='周结周期日期不能有间隔，必须连续覆盖整月')
        normalized.append({'start': f'{month}-{s_day:02d}', 'end': f'{month}-{e_day:02d}'})
        expected_day = e_day + 1
    if expected_day - 1 != total_days:
        raise HTTPException(status_code=400, detail='周结周期必须覆盖到月末')
    return normalized


def _normalize_city_key(name: str) -> str:
    return str(name or '').strip().removesuffix('市').strip()


def _parse_cycles(raw_value) -> list[str]:
    text = str(raw_value or '').strip()
    if not text:
        return []
    parts = [p.strip() for p in re.split(r'[、,，/\s;；]+', text) if p.strip()]
    deduped: list[str] = []
    for p in parts:
        if p not in deduped:
            deduped.append(p)
    return deduped


def _parse_daily_dates(raw_value, month: str) -> tuple[list[str], str | None]:
    text = str(raw_value or '').strip()
    if not text:
        return [], None
    total_days = _month_days(month)
    parts = [p.strip() for p in re.split(r'[、,，;\s;；]+', text) if p.strip()]
    dates: list[str] = []
    for part in parts:
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', part):
            if not part.startswith(f'{month}-'):
                return [], f'日结日期「{part}」不在结算月份 {month} 内'
            day_num = int(part[8:10])
            if not (1 <= day_num <= total_days):
                return [], f'日结日期「{part}」超出当月天数'
            iso = part
        elif re.fullmatch(r'\d{1,2}', part):
            day_num = int(part)
            if not (1 <= day_num <= total_days):
                return [], f'日结日期「{part}」超出当月天数'
            iso = f'{month}-{day_num:02d}'
        else:
            return [], f'日结日期「{part}」格式无效（请填 YYYY-MM-DD 或日号）'
        if iso not in dates:
            dates.append(iso)
    return sorted(dates), None


def _parse_price_cap(raw_value) -> tuple[Decimal | None, str | None]:
    if raw_value is None:
        return None, None
    text = str(raw_value).strip().replace('￥', '').replace('¥', '').replace(',', '')
    if not text:
        return None, None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None, f'单价上限「{raw_value}」不是有效数字'
    if dec <= Decimal('0'):
        return None, f'单价上限「{raw_value}」必须大于 0'
    # 最多两位小数
    if dec.as_tuple().exponent < -2:
        scaled = dec * Decimal('100')
        if scaled != scaled.to_integral_value():
            return None, f'单价上限「{raw_value}」最多保留两位小数'
    return dec.quantize(Decimal('0.01')), None


def _decimal_to_json_number(val: Decimal) -> int | float:
    if val == val.to_integral_value():
        return int(val)
    return float(val)


def _fetch_directory_catalog():
    """读取新蓝橙真实项目、城市与站点目录。"""
    cancelled = threading.Event()
    data = mdr_dir.load(_noop_log, cancelled)
    projects = data.get('projects') or []
    raw_cities = data.get('cities') or []
    cities = [
        {
            'id': str(c.get('id') or ''),
            'name': str(c.get('name') or ''),
            'projects': list(c.get('project_codes') or ([c['project_code']] if c.get('project_code') else [])),
        }
        for c in raw_cities
        if isinstance(c, dict)
    ]
    stations = data.get('stations') or []
    return projects, cities, stations


def _fetch_points_for_pairs(session, pairs: list[tuple[str, str]]) -> dict[tuple[str, str], list[dict]]:
    """批量拉取 (projectCode, cityId) 下的系统真实站点清单。"""
    result: dict[tuple[str, str], list[dict]] = {}
    for project_code, city_id in pairs:
        key = (project_code, city_id)
        if key in result:
            continue
        rows = mdr_json(
            session,
            '/admin/base/point/list',
            [('cityId', city_id), ('projectCode', project_code)],
            _noop_log,
        )
        points = []
        seen = set()
        for row in mdr_dir._rows(rows):
            if not isinstance(row, dict):
                continue
            code = mdr_dir._point_code(row)
            name = mdr_dir._point_name(row)
            if code and name and code not in seen:
                seen.add(code)
                points.append({'pointCode': code, 'pointName': name})
        points.sort(key=lambda item: item['pointName'])
        result[key] = points
    return result


def _fetch_existing_groups_for_month(session, month: str) -> dict[tuple[str, str], dict]:
    """查询目标月份平台已存在的任务组，用于预览防重。"""
    existing: dict[tuple[str, str], dict] = {}
    page_num = 1
    page_size = 100
    while page_num <= 20:
        data = mdr_json(
            session,
            GROUP_PAGE_PATH,
            [('month', month), ('pageNum', str(page_num)), ('pageSize', str(page_size))],
            _noop_log,
        )
        rows = data.get('list') or data.get('records') or data.get('rows') or [] if isinstance(data, dict) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            p_code = str(row.get('projectCode') or '').strip()
            c_id = str(row.get('cityId') or '').strip()
            if p_code and c_id:
                existing[(p_code, c_id)] = {
                    'id': row.get('id'),
                    'status': row.get('status'),
                    'statusName': row.get('statusName') or '',
                    'settlementCycles': row.get('settlementCycles') or '',
                    'detailCount': row.get('detailCount') or 0,
                    'createdAt': row.get('createdAt') or '',
                }
        total = int(data.get('total') or 0) if isinstance(data, dict) else len(rows)
        if not rows or page_num * page_size >= total:
            break
        page_num += 1
    return existing


class TemplateRequest(BaseModel):
    project_codes: list[str] = Field(default_factory=list)
    city_ids: list[str] = Field(default_factory=list)
    default_cycle: str = ''


class BatchCreateRow(BaseModel):
    point_codes: list[str]
    cycles: list[str]
    price_cap: str
    daily_dates: list[str] = Field(default_factory=list)


class BatchCreateGroup(BaseModel):
    project_code: str
    project_name: str = ''
    city_id: str
    city_name: str = ''
    rows: list[BatchCreateRow]


class BatchCreateRequest(BaseModel):
    month: str
    week_segments: list[dict[str, str]] = Field(default_factory=list)
    groups: list[BatchCreateGroup]


@router.get('/options')
def get_price_task_options(request: Request):
    require_permission(request, 'reports', 'payroll', any_of=True)
    try:
        projects, cities, _ = _fetch_directory_catalog()
    except Exception as exc:
        _handle_error(exc)
    return {
        'projects': projects,
        'cities': cities,
        'settlement_cycles': list(VALID_CYCLES),
        'statuses': list(TASK_STATUS_OPTIONS),
    }


@router.get('/list')
def list_price_tasks(
    request: Request,
    month: str = '',
    project_code: str = '',
    city_id: str = '',
    cycles: str = '',
    status: str = '',
    page_num: int = 1,
    page_size: int = 20,
):
    require_permission(request, 'reports', 'payroll', any_of=True)
    params: list[tuple[str, str]] = [
        ('pageNum', str(max(1, page_num))),
        ('pageSize', str(min(100, max(1, page_size)))),
    ]
    if month.strip():
        params.append(('month', month.strip()))
    if project_code.strip():
        params.append(('projectCode', project_code.strip()))
    if city_id.strip():
        params.append(('cityIds', city_id.strip()))
    if cycles.strip():
        params.append(('cycles', cycles.strip()))
    if status.strip() in ('0', '1', '2'):
        params.append(('status', status.strip()))
    try:
        with authenticated('lanorange_mdr', _noop_log, threading.Event()) as session:
            data = mdr_json(session, GROUP_PAGE_PATH, params, _noop_log)
    except Exception as exc:
        _handle_error(exc)
    rows = data.get('list') or data.get('records') or data.get('rows') or [] if isinstance(data, dict) else []
    total = int(data.get('total') or len(rows)) if isinstance(data, dict) else len(rows)
    return {
        'list': rows,
        'total': total,
        'page_num': max(1, page_num),
        'page_size': min(100, max(1, page_size)),
    }


@router.get('/details')
def get_price_task_details(
    request: Request,
    month: str,
    project_code: str,
    city_id: str,
):
    require_permission(request, 'reports', 'payroll', any_of=True)
    try:
        with authenticated('lanorange_mdr', _noop_log, threading.Event()) as session:
            data = mdr_json(
                session,
                GROUP_DETAILS_PATH,
                [('month', month.strip()), ('projectCode', project_code.strip()), ('cityId', city_id.strip())],
                _noop_log,
            )
    except Exception as exc:
        _handle_error(exc)
    rows = data if isinstance(data, list) else mdr_dir._rows(data)
    return {'items': rows, 'total': len(rows)}


@router.post('/template')
def download_price_task_template(body: TemplateRequest, request: Request):
    """按新蓝橙系统真实项目/城市/站点动态生成 Excel 导入模板。"""
    require_permission(request, 'reports', 'payroll', any_of=True)
    if body.default_cycle and body.default_cycle not in VALID_CYCLE_SET:
        raise HTTPException(status_code=400, detail=f'不支持的默认结算周期：{body.default_cycle}')
    try:
        projects, cities, stations = _fetch_directory_catalog()
    except Exception as exc:
        _handle_error(exc)

    project_filter = {c.strip() for c in body.project_codes if c and c.strip()}
    city_filter = {c.strip() for c in body.city_ids if c and c.strip()}
    project_map = {p['code']: p['name'] for p in projects}
    selected_projects = [p for p in projects if not project_filter or p['code'] in project_filter]

    pairs: list[tuple[str, str, str, str]] = []
    for proj in selected_projects:
        p_code = proj['code']
        p_name = proj['name']
        for city in cities:
            c_id = str(city.get('id') or '')
            c_name = str(city.get('name') or '')
            c_projs = city.get('projects') or []
            if city_filter and c_id not in city_filter:
                continue
            if c_projs and p_code not in c_projs:
                continue
            pairs.append((p_code, p_name, c_id, c_name))

    if not pairs:
        raise HTTPException(status_code=400, detail='所选项目和城市范围内没有匹配的系统目录')

    # 优先复用目录缓存中已拉取好的真实站点，缺失项再兜底按需拉取
    points_map: dict[tuple[str, str], list[dict]] = {}
    for st in stations:
        if not isinstance(st, dict):
            continue
        p_code = str(st.get('project_code') or '').strip()
        c_id = str(st.get('city_id') or '').strip()
        pt_code = str(st.get('id') or '').strip()
        pt_name = str(st.get('name') or '').strip()
        if p_code and c_id and pt_code and pt_name:
            points_map.setdefault((p_code, c_id), []).append({'pointCode': pt_code, 'pointName': pt_name})
    missing_pairs = [(p, c) for p, _, c, _ in pairs if (p, c) not in points_map]
    if missing_pairs:
        try:
            with authenticated('lanorange_mdr', _noop_log, threading.Event()) as session:
                points_map.update(_fetch_points_for_pairs(session, missing_pairs))
        except Exception as exc:
            _handle_error(exc)

    wb = Workbook()
    ws = wb.active
    ws.title = '任务价格导入'

    header_fill = PatternFill(fill_type='solid', start_color='F8CBAD', end_color='F8CBAD')
    header_font = Font(name='微软雅黑', size=10, bold=True, color='1F2937')
    body_font = Font(name='微软雅黑', size=10, color='1F2937')
    center_align = Alignment(horizontal='center', vertical='center')
    thin = Side(style='thin', color='D1D5DB')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.append(list(TEMPLATE_HEADERS))
    ws.row_dimensions[1].height = 24
    for col_idx in range(1, len(TEMPLATE_HEADERS) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = center_align
        cell.border = border

    row_count = 0
    for p_code, p_name, c_id, c_name in pairs:
        pts = points_map.get((p_code, c_id)) or []
        for pt in pts:
            ws.append([p_name, c_name, pt['pointName'], body.default_cycle or '', '', ''])
            row_count += 1
            r_idx = row_count + 1
            ws.row_dimensions[r_idx].height = 20
            for c_idx in range(1, len(TEMPLATE_HEADERS) + 1):
                cell = ws.cell(row=r_idx, column=c_idx)
                cell.font = body_font
                cell.alignment = center_align
                cell.border = border

    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = f'A1:{get_column_letter(len(TEMPLATE_HEADERS))}{max(1, row_count + 1)}'
    col_widths = (16, 14, 28, 16, 14, 24)
    for idx, width in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(idx)].width = width

    guide = wb.create_sheet('填写说明')
    guide_rows = [
        ['字段名', '填写说明'],
        ['项目名称 / 城市名称 / 站点名称', '已从新蓝橙系统实时拉取，请勿随意修改名称；导入时按系统目录精确匹配。'],
        ['结算周期', '支持：周结、半月结、月结、日结；同站点同上限若配多个周期，可用顿号或逗号分隔（如：周结、半月结）。'],
        ['单价上限', '填写大于 0 的数字，最多两位小数（人民币元）。留空的行在导入时自动忽略，方便只填写本次要创建的站点。'],
        ['日结日期（仅日结填）', '仅结算周期含「日结」时填写，多个日期用逗号分隔，支持 YYYY-MM-DD 或日号（如 1,2,3）。'],
    ]
    for r_i, g_row in enumerate(guide_rows, 1):
        guide.append(g_row)
        guide.row_dimensions[r_i].height = 22
        for c_i in range(1, 3):
            cell = guide.cell(row=r_i, column=c_i)
            cell.font = header_font if r_i == 1 else body_font
            cell.fill = header_fill if r_i == 1 else PatternFill(fill_type=None)
            cell.alignment = Alignment(horizontal='left', vertical='center', wrap_text=True)
            cell.border = border
    guide.column_dimensions['A'].width = 28
    guide.column_dimensions['B'].width = 76

    fd, tmp_path = tempfile.mkstemp(prefix='price_task_tpl_', suffix='.xlsx')
    os.close(fd)
    wb.save(tmp_path)

    proj_tag = '_'.join(project_map.get(c, c) for c in sorted(project_filter)) if project_filter else '全项目'
    today_tag = dt.date.today().strftime('%Y%m%d')
    filename = f'新蓝橙任务价格导入模板_{proj_tag}_{today_tag}.xlsx'
    encoded = quote(filename)
    return FileResponse(
        path=tmp_path,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': f"attachment; filename*=UTF-8''{encoded}"},
        background=BackgroundTask(lambda p=tmp_path: Path(p).unlink(missing_ok=True)),
    )


@router.post('/preview')
async def preview_price_task_import(
    request: Request,
    file: UploadFile = File(...),
    month: str = Form(...),
    week_segments: str = Form(''),
):
    """解析上传的 Excel，严格匹配新蓝橙系统项目/城市/站点并检查当月防重。"""
    require_permission(request, 'reports', 'payroll', any_of=True)
    month = month.strip()
    _month_days(month)

    parsed_segments = None
    if week_segments.strip():
        try:
            parsed_segments = json.loads(week_segments)
        except ValueError:
            raise HTTPException(status_code=400, detail='周结周期参数 JSON 格式无效') from None
    validated_segments = validate_week_segments(month, parsed_segments)

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail='上传文件为空')
    if len(content) > 20 * 1024 * 1024:
        raise HTTPException(status_code=400, detail='上传文件超过 20MB 限制')

    try:
        wb = load_workbook(io.BytesIO(content), data_only=True, read_only=True)
        ws = wb.active
        rows_iter = ws.iter_rows(values_only=True)
        raw_headers = next(rows_iter, None)
        if not raw_headers:
            raise HTTPException(status_code=400, detail='Excel 文件为空，未读取到表头')
        headers = [str(h or '').strip() for h in raw_headers]
        raw_data_rows = list(rows_iter)
        wb.close()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f'Excel 文件解析失败：{exc}') from None

    def _find_col(candidates: tuple[str, ...]) -> int | None:
        for idx, h in enumerate(headers):
            if h in candidates:
                return idx
        for idx, h in enumerate(headers):
            for cand in candidates:
                if cand in h:
                    return idx
        return None

    col_project = _find_col(('项目名称', '项目'))
    col_city = _find_col(('城市名称', '城市'))
    col_station = _find_col(('站点名称', '站点'))
    col_cycle = _find_col(('结算周期', '周期'))
    col_price = _find_col(('单价上限', '兼职单价', '单价'))
    col_daily = _find_col(('日结日期（仅日结填）', '日结日期'))

    missing_cols = [
        name for name, idx in (
            ('项目名称', col_project),
            ('城市名称', col_city),
            ('站点名称', col_station),
            ('结算周期', col_cycle),
            ('单价上限', col_price),
        )
        if idx is None
    ]
    if missing_cols:
        raise HTTPException(status_code=400, detail=f'模板缺少必要列：{"、".join(missing_cols)}')

    try:
        projects, cities, _ = _fetch_directory_catalog()
    except Exception as exc:
        _handle_error(exc)

    project_by_name = {p['name'].strip(): p for p in projects}
    project_by_code = {p['code'].strip(): p for p in projects}

    # 构建 (projectCode, normalized_city_name) -> city 映射
    city_index: dict[tuple[str, str], dict] = {}
    for city in cities:
        c_key = _normalize_city_key(city.get('name', ''))
        if not c_key:
            continue
        c_projs = city.get('projects') or [p['code'] for p in projects]
        for p_code in c_projs:
            city_index[(p_code, c_key)] = city

    # 先扫一遍识别出需要拉取站点的 (projectCode, cityId) 组合
    parsed_rows = []
    blank_skipped_rows = 0
    needed_pairs: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()

    for excel_row_no, values in enumerate(raw_data_rows, start=2):
        def _cell(idx: int | None):
            if idx is None or idx >= len(values):
                return ''
            val = values[idx]
            return '' if val is None else val

        proj_text = str(_cell(col_project)).strip()
        city_text = str(_cell(col_city)).strip()
        station_text = str(_cell(col_station)).strip()
        cycle_raw = _cell(col_cycle)
        price_raw = _cell(col_price)
        daily_raw = _cell(col_daily)

        if not any((proj_text, city_text, station_text, str(cycle_raw).strip(), str(price_raw).strip())):
            blank_skipped_rows += 1
            continue
        # 若单价上限与结算周期都留空，视为模板中未启用站点行，自动跳过
        if not str(cycle_raw).strip() and not str(price_raw).strip():
            blank_skipped_rows += 1
            continue

        proj = project_by_name.get(proj_text) or project_by_code.get(proj_text)
        city = city_index.get((proj['code'], _normalize_city_key(city_text))) if proj else None
        if proj and city:
            pair = (proj['code'], str(city['id']))
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                needed_pairs.append(pair)

        parsed_rows.append({
            'row_no': excel_row_no,
            'project_text': proj_text,
            'city_text': city_text,
            'station_text': station_text,
            'cycle_raw': str(cycle_raw).strip(),
            'price_raw': str(price_raw).strip(),
            'daily_raw': str(daily_raw).strip(),
            'project': proj,
            'city': city,
        })

    if not parsed_rows:
        raise HTTPException(
            status_code=400,
            detail=f'未检测到有效数据行（共扫描 {len(raw_data_rows)} 行，跳过未填写周期与单价的行 {blank_skipped_rows} 行）',
        )

    try:
        with authenticated('lanorange_mdr', _noop_log, threading.Event()) as session:
            points_map = _fetch_points_for_pairs(session, needed_pairs)
            existing_groups = _fetch_existing_groups_for_month(session, month)
    except Exception as exc:
        _handle_error(exc)

    # 逐行严格校验并按 (projectCode, cityId) 分组
    preview_rows = []
    groups_map: dict[tuple[str, str], dict] = {}
    dup_tracker: set[tuple[str, str, str, str]] = set()
    valid_rows_count = 0
    error_rows_count = 0

    for item in parsed_rows:
        errors: list[str] = []
        proj = item['project']
        city = item['city']
        matched_point = None

        if not proj:
            errors.append(f'项目「{item["project_text"]}」未匹配系统目录')
        if proj and not city:
            errors.append(f'城市「{item["city_text"]}」在项目「{proj["name"]}」下未匹配系统目录')

        if proj and city:
            pts = points_map.get((proj['code'], str(city['id']))) or []
            by_name = {pt['pointName']: pt for pt in pts}
            by_code = {pt['pointCode']: pt for pt in pts}
            matched_point = by_name.get(item['station_text']) or by_code.get(item['station_text'])
            if not matched_point:
                errors.append(f'站点「{item["station_text"]}」在「{proj["name"]}/{city["name"]}」下未匹配系统目录')

        cycles = _parse_cycles(item['cycle_raw'])
        if not cycles:
            errors.append('结算周期不能为空')
        else:
            invalid_cycles = [c for c in cycles if c not in VALID_CYCLE_SET]
            if invalid_cycles:
                errors.append(f'不支持的结算周期：{"、".join(invalid_cycles)}')

        price_dec, price_err = _parse_price_cap(item['price_raw'])
        if price_err:
            errors.append(price_err)
        elif price_dec is None:
            errors.append('单价上限不能为空')

        daily_dates: list[str] = []
        if '日结' in cycles:
            daily_dates, daily_err = _parse_daily_dates(item['daily_raw'], month)
            if daily_err:
                errors.append(daily_err)
            elif not daily_dates:
                errors.append('结算周期含「日结」，必须填写日结日期')

        if not errors and proj and city and matched_point:
            for cyc in cycles:
                dup_key = (proj['code'], str(city['id']), matched_point['pointCode'], cyc)
                if dup_key in dup_tracker:
                    errors.append(f'表格内重复配置：站点「{matched_point["pointName"]}」的「{cyc}」')
                else:
                    dup_tracker.add(dup_key)

        row_valid = len(errors) == 0
        if row_valid:
            valid_rows_count += 1
        else:
            error_rows_count += 1

        preview_row = {
            'row_no': item['row_no'],
            'project_name': proj['name'] if proj else item['project_text'],
            'project_code': proj['code'] if proj else '',
            'city_name': city['name'] if city else item['city_text'],
            'city_id': str(city['id']) if city else '',
            'point_name': matched_point['pointName'] if matched_point else item['station_text'],
            'point_code': matched_point['pointCode'] if matched_point else '',
            'cycles': cycles,
            'price_cap': f'{price_dec:.2f}' if price_dec is not None else item['price_raw'],
            'daily_dates': daily_dates,
            'status': 'valid' if row_valid else 'error',
            'errors': errors,
        }
        preview_rows.append(preview_row)

        if row_valid and proj and city and matched_point and price_dec is not None:
            g_key = (proj['code'], str(city['id']))
            existing_info = existing_groups.get(g_key)
            group = groups_map.setdefault(g_key, {
                'key': f'{proj["code"]}|{city["id"]}',
                'project_code': proj['code'],
                'project_name': proj['name'],
                'city_id': str(city['id']),
                'city_name': city['name'],
                'exists_in_platform': existing_info is not None,
                'existing_info': existing_info,
                'has_weekly': False,
                'station_count': 0,
                'rows': [],
            })
            if '周结' in cycles:
                group['has_weekly'] = True
            group['station_count'] += 1
            group['rows'].append({
                'row_no': item['row_no'],
                'point_codes': [matched_point['pointCode']],
                'point_name': matched_point['pointName'],
                'cycles': cycles,
                'price_cap': f'{price_dec:.2f}',
                'daily_dates': daily_dates,
            })

    groups = list(groups_map.values())
    return {
        'month': month,
        'week_segments': validated_segments,
        'summary': {
            'total_rows': len(raw_data_rows),
            'blank_skipped_rows': blank_skipped_rows,
            'effective_rows': len(parsed_rows),
            'valid_rows': valid_rows_count,
            'error_rows': error_rows_count,
            'group_count': len(groups),
            'existing_group_count': sum(1 for g in groups if g['exists_in_platform']),
        },
        'groups': groups,
        'rows': preview_rows,
    }


@router.post('/batch-create')
def batch_create_price_tasks(body: BatchCreateRequest, request: Request):
    """将预览确认后的项目+城市分组逐一提交到新蓝橙创建价格任务。"""
    require_permission(request, 'reports', 'payroll', any_of=True)
    month = body.month.strip()
    validated_segments = validate_week_segments(month, body.week_segments)
    if not body.groups:
        raise HTTPException(status_code=400, detail='没有可提交的城市任务分组')

    results = []
    success_count = 0
    failed_count = 0

    try:
        with authenticated('lanorange_mdr', _noop_log, threading.Event()) as session:
            for group in body.groups:
                has_weekly = any('周结' in row.cycles for row in group.rows)
                payload_rows = []
                row_error = None
                for row in group.rows:
                    price_dec, price_err = _parse_price_cap(row.price_cap)
                    if price_err or price_dec is None:
                        row_error = price_err or '单价上限无效'
                        break
                    payload_rows.append({
                        'pointCodes': row.point_codes,
                        'cycles': row.cycles,
                        'priceCap': _decimal_to_json_number(price_dec),
                        'dailyDates': row.daily_dates if '日结' in row.cycles else [],
                    })
                if row_error:
                    failed_count += 1
                    results.append({
                        'project_code': group.project_code,
                        'project_name': group.project_name,
                        'city_id': group.city_id,
                        'city_name': group.city_name,
                        'station_count': len(group.rows),
                        'ok': False,
                        'message': row_error,
                    })
                    continue

                payload = {
                    'month': month,
                    'projectCode': group.project_code,
                    'cityId': group.city_id,
                    'rows': payload_rows,
                }
                if has_weekly:
                    payload['weekSegments'] = validated_segments

                try:
                    _mdr_post_json(session, GROUP_CREATE_PATH, payload)
                    success_count += 1
                    results.append({
                        'project_code': group.project_code,
                        'project_name': group.project_name,
                        'city_id': group.city_id,
                        'city_name': group.city_name,
                        'station_count': len(group.rows),
                        'ok': True,
                        'message': '创建成功（状态：未确认）',
                    })
                except SourceAuthenticationRequired:
                    raise
                except Exception as exc:
                    failed_count += 1
                    results.append({
                        'project_code': group.project_code,
                        'project_name': group.project_name,
                        'city_id': group.city_id,
                        'city_name': group.city_name,
                        'station_count': len(group.rows),
                        'ok': False,
                        'message': str(exc),
                    })
    except Exception as exc:
        _handle_error(exc)

    return {
        'month': month,
        'total_groups': len(body.groups),
        'success_count': success_count,
        'failed_count': failed_count,
        'results': results,
    }
