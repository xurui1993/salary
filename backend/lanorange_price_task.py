"""新蓝橙「任务价格」跨城市单页工作台、自定义周结模板与智能批量导入/改价/确认。

已核实平台前端接口契约（mdr.lanchengsz.cn/part-time-price/task）：
- GET    /admin/part-time-price/task/group/page         分页查询城市级价格任务组
- GET    /admin/part-time-price/task/group/details      查询城市任务组下的站点明细
- POST   /admin/part-time-price/task/group/create       按项目+城市批量创建价格任务（状态：未确认）
- POST   /admin/part-time-price/task/group/add-station  向已有城市任务组补录站点任务
- POST   /admin/part-time-price/task/group/confirm      确认城市任务组（生成价格提审）
- POST   /admin/part-time-price/task/group/delete       删除城市任务组
- PUT    /admin/part-time-price/task/{id}               修订单条站点任务单价上限/日结日期
- DELETE /admin/part-time-price/task/{id}               删除单条站点任务
"""
from __future__ import annotations

import calendar
from concurrent.futures import ThreadPoolExecutor, as_completed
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
GROUP_ADD_STATION_PATH = '/admin/part-time-price/task/group/add-station'
GROUP_CONFIRM_PATH = '/admin/part-time-price/task/group/confirm'
GROUP_DELETE_PATH = '/admin/part-time-price/task/group/delete'
TASK_ITEM_PATH_TEMPLATE = '/admin/part-time-price/task/{task_id}'

VALID_CYCLES = ('周结', '半月结', '月结', '日结')
VALID_CYCLE_SET = frozenset(VALID_CYCLES)
TASK_STATUS_OPTIONS = (
    {'value': 0, 'label': '未确认'},
    {'value': 1, 'label': '部分确认'},
    {'value': 2, 'label': '已确认'},
)

TEMPLATE_HEADERS = (
    '月份',
    '项目名称',
    '城市名称',
    '站点名称',
    '结算周期',
    '单价上限',
    '周结周期',
    '日结日期（选填）',
)


def _noop_log(*_args, **_kwargs):
    pass


def _mdr_request_json(session, method: str, path: str, body: dict | None = None):
    method_upper = method.upper()
    kwargs = {'timeout': TIMEOUT, 'allow_redirects': False}
    if body is not None:
        kwargs['json'] = body
    response = session.request(method_upper, mdr_base(path), **kwargs)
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


def _mdr_post_json(session, path: str, body: dict):
    return _mdr_request_json(session, 'POST', path, body)


def _handle_error(exc: Exception):
    if isinstance(exc, HTTPException):
        raise exc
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


def _prev_month(month: str) -> str:
    _month_days(month)
    year, mon = int(month[:4]), int(month[5:7])
    if mon == 1:
        return f'{year - 1:04d}-12'
    return f'{year:04d}-{mon - 1:02d}'


def format_month_cn(month: str) -> str:
    _month_days(month)
    return f'{int(month[:4])}年{int(month[5:7])}月'


def parse_month_text(raw_value) -> tuple[str | None, str | None]:
    """解析常见月份格式：2027年1月、2027-01、2027/1、date/datetime 对象等。"""
    if raw_value is None:
        return None, None
    if isinstance(raw_value, (dt.datetime, dt.date)):
        return f'{raw_value.year:04d}-{raw_value.month:02d}', None
    text = str(raw_value).strip()
    if not text:
        return None, None
    m = re.fullmatch(r'(\d{4})\s*年\s*(\d{1,2})\s*月?', text)
    if not m:
        m = re.fullmatch(r'(\d{4})[-/.](\d{1,2})(?:[-/.]\d{1,2})?', text)
    if not m:
        return None, f'月份「{text}」格式无效（支持如 2027年1月 或 2027-01）'
    year, mon = int(m.group(1)), int(m.group(2))
    if not (2000 <= year <= 2100 and 1 <= mon <= 12):
        return None, f'月份「{text}」超出合理范围'
    return f'{year:04d}-{mon:02d}', None


def default_week_segments(month: str) -> list[dict[str, str]]:
    days = _month_days(month)
    bounds = ((1, 7), (8, 15), (16, 22), (23, days))
    return [
        {'start': f'{month}-{s:02d}', 'end': f'{month}-{e:02d}'}
        for s, e in bounds
    ]


def format_week_segments_short(segments: list[dict[str, str]]) -> str:
    """格式化为人类易读且与业务习惯一致的简写：1.1-1.10；1.11-1.17；1.18-1.24；1.25-1.31。"""
    parts: list[str] = []
    for seg in segments:
        s = str(seg.get('start') or '').strip()
        e = str(seg.get('end') or '').strip()
        if len(s) >= 10 and len(e) >= 10:
            sm, sd = int(s[5:7]), int(s[8:10])
            em, ed = int(e[5:7]), int(e[8:10])
            parts.append(f'{sm}.{sd}-{em}.{ed}')
    return '；'.join(parts)


def validate_week_segments(month: str, segments: list[dict] | None) -> list[dict[str, str]]:
    """校验周结周期：允许自定义段数（1~6 段），必须连续无间隔覆盖目标月份全月。"""
    total_days = _month_days(month)
    if not segments:
        return default_week_segments(month)
    if not (1 <= len(segments) <= 6):
        raise HTTPException(status_code=400, detail='周结周期段数须在 1 到 6 段之间')
    prefix = f'{month}-'
    expected_day = 1
    normalized: list[dict[str, str]] = []
    for seg in segments:
        start = str((seg or {}).get('start') or '').strip()
        end = str((seg or {}).get('end') or '').strip()
        if not start.startswith(prefix) or not end.startswith(prefix):
            raise HTTPException(status_code=400, detail=f'周结周期日期必须落在结算月份 {month} 内')
        try:
            s_day = int(start[8:10])
            e_day = int(end[8:10])
        except ValueError:
            raise HTTPException(status_code=400, detail='周结周期日期格式无效') from None
        if s_day != expected_day or s_day > e_day or e_day > total_days:
            raise HTTPException(status_code=400, detail='周结周期日期不能有间隔或重叠，必须连续覆盖整月')
        normalized.append({'start': f'{month}-{s_day:02d}', 'end': f'{month}-{e_day:02d}'})
        expected_day = e_day + 1
    if expected_day - 1 != total_days:
        raise HTTPException(status_code=400, detail=f'周结周期必须覆盖到月末（{month}-{total_days:02d}）')
    return normalized


def _parse_single_day_token(token: str, target_year: int, target_month: int, total_days: int) -> tuple[int | None, str | None]:
    t = token.strip()
    if not t:
        return None, '存在空白日期'
    # YYYY-MM-DD or YYYY/MM/DD or YYYY.MM.DD
    m_full = re.fullmatch(r'(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})', t)
    if m_full:
        y, mo, d = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
        if y != target_year or mo != target_month:
            return None, f'日期「{t}」不在结算月份 {target_year:04d}-{target_month:02d} 内'
        if not (1 <= d <= total_days):
            return None, f'日期「{t}」超出当月天数'
        return d, None
    # M.D or M/D or M-D or M月D日
    m_md = re.fullmatch(r'(\d{1,2})\s*[-./月]\s*(\d{1,2})\s*日?', t)
    if m_md:
        mo, d = int(m_md.group(1)), int(m_md.group(2))
        if mo != target_month:
            return None, f'日期「{t}」月份与结算月份 {target_month}月不一致'
        if not (1 <= d <= total_days):
            return None, f'日期「{t}」超出当月天数'
        return d, None
    # Pure day number: 1, 10, 31
    if re.fullmatch(r'\d{1,2}', t):
        d = int(t)
        if not (1 <= d <= total_days):
            return None, f'日号「{t}」超出当月天数'
        return d, None
    return None, f'无法识别日期「{t}」'


def parse_week_segments_text(raw_value, month: str) -> tuple[list[dict[str, str]], str | None]:
    """解析自定义周结周期文本。

    支持示例：
    - 1.1-1.10；1.11-1.17；1.18-1.24；1.25-1.31
    - 1.1~1.10, 1.11~1.17, 1.18~1.24, 1.25~1.31
    - 2027-01-01至2027-01-10; 2027-01-11至2027-01-17; ...
    - 1-10; 11-17; 18-24; 25-31
    """
    text = str(raw_value or '').strip()
    if not text:
        return [], None
    total_days = _month_days(month)
    target_year, target_month = int(month[:4]), int(month[5:7])

    chunks = [c.strip() for c in re.split(r'[;；,，、\n]+', text) if c.strip()]
    if not chunks:
        return [], None
    if not (1 <= len(chunks) <= 6):
        return [], f'周结周期段数（{len(chunks)} 段）须在 1 到 6 段之间'

    segments: list[dict[str, str]] = []
    for chunk in chunks:
        # 优先按显式区间词（至/到/~/～/—/–）切分，避免误切 YYYY-MM-DD 或 MM-DD 中的连字符
        explicit_parts = re.split(r'\s*(?:[~～—–]|至|到)\s*', chunk, maxsplit=1)
        if len(explicit_parts) == 2:
            left, right = explicit_parts[0], explicit_parts[1]
        else:
            m_pair = re.fullmatch(
                r'(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[./月]\d{1,2}日?|\d{1,2}-\d{1,2}|\d{1,2})\s*-\s*(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[./月]\d{1,2}日?|\d{1,2}-\d{1,2}|\d{1,2})',
                chunk,
            )
            if not m_pair:
                return [], f'周结周期分段「{chunk}」格式无效（示例：1.1-1.10 或 12-01至12-06）'
            left, right = m_pair.group(1), m_pair.group(2)

        s_day, s_err = _parse_single_day_token(left, target_year, target_month, total_days)
        if s_err or s_day is None:
            return [], f'周结周期「{chunk}」：{s_err}'
        e_day, e_err = _parse_single_day_token(right, target_year, target_month, total_days)
        if e_err or e_day is None:
            return [], f'周结周期「{chunk}」：{e_err}'
        segments.append({
            'start': f'{month}-{s_day:02d}',
            'end': f'{month}-{e_day:02d}',
        })

    try:
        validated = validate_week_segments(month, segments)
    except HTTPException as exc:
        return [], str(exc.detail)
    return validated, None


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


def _fetch_all_groups_for_month(
    session,
    month: str,
    *,
    project_code: str = '',
    city_id: str = '',
    cycles: str = '',
    status: str = '',
) -> list[dict]:
    """拉取目标月份（含可选筛选）的全部城市任务组。"""
    groups: list[dict] = []
    page_num = 1
    page_size = 100
    while page_num <= 30:
        params: list[tuple[str, str]] = [
            ('month', month),
            ('pageNum', str(page_num)),
            ('pageSize', str(page_size)),
        ]
        if project_code.strip():
            params.append(('projectCode', project_code.strip()))
        if city_id.strip():
            params.append(('cityIds', city_id.strip()))
        if cycles.strip():
            params.append(('cycles', cycles.strip()))
        if status.strip() in ('0', '1', '2'):
            params.append(('status', status.strip()))

        data = mdr_json(session, GROUP_PAGE_PATH, params, _noop_log)
        rows = data.get('list') or data.get('records') or data.get('rows') or [] if isinstance(data, dict) else []
        for row in rows:
            if isinstance(row, dict):
                groups.append(row)
        total = int(data.get('total') or 0) if isinstance(data, dict) else len(rows)
        if not rows or page_num * page_size >= total:
            break
        page_num += 1
    return groups


def _fetch_details_for_groups(session, groups: list[dict]) -> dict[tuple[str, str], list[dict]]:
    """并发拉取多个城市任务组的站点明细，提升多城市加载速度。"""
    if not groups:
        return {}
    results: dict[tuple[str, str], list[dict]] = {}

    def _one(group: dict):
        p_code = str(group.get('projectCode') or '').strip()
        c_id = str(group.get('cityId') or '').strip()
        m_val = str(group.get('priceMonth') or '').strip()
        data = mdr_json(
            session,
            GROUP_DETAILS_PATH,
            [('month', m_val), ('projectCode', p_code), ('cityId', c_id)],
            _noop_log,
        )
        rows = data if isinstance(data, list) else mdr_dir._rows(data)
        return (p_code, c_id), [r for r in rows if isinstance(r, dict)]

    max_workers = min(6, max(1, len(groups)))
    if max_workers == 1:
        k, v = _one(groups[0])
        results[k] = v
        return results

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_one, g) for g in groups]
        for fut in as_completed(futures):
            k, v = fut.result()
            results[k] = v
    return results


def _normalize_daily_dates_list(raw_dates) -> list[str]:
    if not raw_dates:
        return []
    if isinstance(raw_dates, list):
        return sorted({str(d).strip() for d in raw_dates if str(d).strip()})
    if isinstance(raw_dates, str):
        return sorted({p.strip() for p in re.split(r'[、,，;\s]+', raw_dates) if p.strip()})
    return []


# ---------------------------------------------------------------------------
# Pydantic 请求模型
# ---------------------------------------------------------------------------

class TemplateRequest(BaseModel):
    mode: str = 'blank'  # blank | current | prev_month
    month: str = ''
    week_segments: list[dict[str, str]] = Field(default_factory=list)
    week_segments_text: str = ''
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


class BatchUpdateItem(BaseModel):
    task_id: str | int
    price_cap: str
    daily_dates: list[str] = Field(default_factory=list)
    project_name: str = ''
    city_name: str = ''
    point_name: str = ''
    settlement_cycle: str = ''
    old_price_cap: str = ''


class BatchUpdateRequest(BaseModel):
    items: list[BatchUpdateItem]


class BatchConfirmGroup(BaseModel):
    month: str
    project_code: str
    project_name: str = ''
    city_id: str
    city_name: str = ''


class BatchConfirmRequest(BaseModel):
    groups: list[BatchConfirmGroup]


class DeleteItemRequest(BaseModel):
    task_id: str | int


class DeleteGroupRequest(BaseModel):
    month: str
    project_code: str
    city_id: str


class ApplyImportRequest(BaseModel):
    month: str
    week_segments: list[dict[str, str]] = Field(default_factory=list)
    create_groups: list[BatchCreateGroup] = Field(default_factory=list)
    add_station_groups: list[BatchCreateGroup] = Field(default_factory=list)
    update_items: list[BatchUpdateItem] = Field(default_factory=list)
    auto_confirm: bool = False


# ---------------------------------------------------------------------------
# 查询与目录接口
# ---------------------------------------------------------------------------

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


@router.get('/flat-details')
def get_flat_price_task_details(
    request: Request,
    month: str = '',
    project_code: str = '',
    city_id: str = '',
    cycles: str = '',
    status: str = '',
    keyword: str = '',
):
    """跨城市平铺拉取当月所有价格任务明细，同时返回城市汇总，支撑单页批量改价工作台。"""
    require_permission(request, 'reports', 'payroll', any_of=True)
    target_month = month.strip() or dt.date.today().strftime('%Y-%m')
    _month_days(target_month)

    try:
        with authenticated('lanorange_mdr', _noop_log, threading.Event()) as session:
            groups = _fetch_all_groups_for_month(
                session,
                target_month,
                project_code=project_code,
                city_id=city_id,
                cycles=cycles,
                status=status,
            )
            details_map = _fetch_details_for_groups(session, groups)
    except Exception as exc:
        _handle_error(exc)

    kw = keyword.strip().lower()
    cycle_filter = cycles.strip()
    flat_items: list[dict] = []
    confirmed_items = 0
    unconfirmed_items = 0
    discovered_week_text = ''

    for g in groups:
        p_code = str(g.get('projectCode') or '').strip()
        p_name = str(g.get('projectName') or '').strip()
        c_id = str(g.get('cityId') or '').strip()
        c_name = str(g.get('cityName') or '').strip()
        g_status = g.get('status')
        g_status_name = str(g.get('statusName') or '')
        items = details_map.get((p_code, c_id)) or []
        for item in items:
            point_name = str(item.get('pointName') or '').strip()
            point_code = str(item.get('pointCode') or '').strip()
            cyc = str(item.get('settlementCycle') or '').strip()
            if cycle_filter and cyc != cycle_filter:
                continue
            if kw and not any(
                kw in field.lower()
                for field in (point_name, point_code, c_name, p_name, cyc)
            ):
                continue
            item_status = item.get('status')
            if item_status in (1, 2):
                confirmed_items += 1
            else:
                unconfirmed_items += 1
            week_text = str(item.get('weekSegmentsText') or '').strip()
            if week_text and not discovered_week_text:
                discovered_week_text = week_text
            price_val = item.get('priceCap')
            price_dec, _ = _parse_price_cap(price_val)
            flat_items.append({
                'id': item.get('id'),
                'priceMonth': target_month,
                'projectCode': p_code,
                'projectName': p_name,
                'cityId': c_id,
                'cityName': c_name,
                'groupStatus': g_status,
                'groupStatusName': g_status_name,
                'pointCode': point_code,
                'pointName': point_name,
                'settlementCycle': cyc,
                'priceCap': f'{price_dec:.2f}' if price_dec is not None else '',
                'status': item_status,
                'statusName': str(item.get('statusName') or ''),
                'dailyDates': _normalize_daily_dates_list(item.get('dailyDates')),
                'dailyDatesText': str(item.get('dailyDatesText') or ''),
                'weekSegmentsText': week_text,
                'createdAt': str(item.get('createdAt') or g.get('createdAt') or ''),
                'confirmedAt': str(item.get('confirmedAt') or ''),
            })

    flat_items.sort(key=lambda r: (r['projectName'], r['cityName'], r['pointName'], r['settlementCycle']))
    return {
        'month': target_month,
        'week_segments_text': discovered_week_text,
        'summary': {
            'group_count': len(groups),
            'total_items': len(flat_items),
            'confirmed_items': confirmed_items,
            'unconfirmed_items': unconfirmed_items,
            'unconfirmed_groups': sum(1 for g in groups if g.get('status') != 2),
        },
        'groups': groups,
        'items': flat_items,
    }


# ---------------------------------------------------------------------------
# 8 列模板导出（空白 / 本月已有 / 带入上月）
# ---------------------------------------------------------------------------

@router.post('/template')
def download_price_task_template(body: TemplateRequest, request: Request):
    """生成 8 列 Excel 模板，支持：空白系统站点(blank)、本月当前配置(current)、复用上月配置(prev_month)。"""
    require_permission(request, 'reports', 'payroll', any_of=True)
    mode = (body.mode or 'blank').strip().lower()
    if mode not in ('blank', 'current', 'prev_month'):
        raise HTTPException(status_code=400, detail=f'不支持的导出模式：{mode}')
    if body.default_cycle and body.default_cycle not in VALID_CYCLE_SET:
        raise HTTPException(status_code=400, detail=f'不支持的默认结算周期：{body.default_cycle}')

    target_month = body.month.strip() or dt.date.today().strftime('%Y-%m')
    _month_days(target_month)

    if body.week_segments_text.strip():
        segs, seg_err = parse_week_segments_text(body.week_segments_text, target_month)
        if seg_err:
            raise HTTPException(status_code=400, detail=seg_err)
        validated_segments = segs
    else:
        validated_segments = validate_week_segments(target_month, body.week_segments or None)

    month_cn = format_month_cn(target_month)
    week_short = format_week_segments_short(validated_segments)

    project_filter = {c.strip() for c in body.project_codes if c and c.strip()}
    city_filter = {c.strip() for c in body.city_ids if c and c.strip()}

    data_rows: list[list] = []
    project_map: dict[str, str] = {}

    if mode in ('current', 'prev_month'):
        source_month = target_month if mode == 'current' else _prev_month(target_month)
        try:
            with authenticated('lanorange_mdr', _noop_log, threading.Event()) as session:
                groups = _fetch_all_groups_for_month(session, source_month)
                filtered_groups = [
                    g for g in groups
                    if (not project_filter or str(g.get('projectCode') or '') in project_filter)
                    and (not city_filter or str(g.get('cityId') or '') in city_filter)
                ]
                details_map = _fetch_details_for_groups(session, filtered_groups)
        except Exception as exc:
            _handle_error(exc)

        for g in filtered_groups:
            p_code = str(g.get('projectCode') or '').strip()
            p_name = str(g.get('projectName') or '').strip()
            c_id = str(g.get('cityId') or '').strip()
            c_name = str(g.get('cityName') or '').strip()
            project_map[p_code] = p_name
            items = details_map.get((p_code, c_id)) or []
            # 同一站点同单价上限同日结日期的多个周期合并在一行，贴近业务截图
            merged: dict[tuple[str, str, str], dict] = {}
            for item in items:
                pt_name = str(item.get('pointName') or '').strip()
                cyc = str(item.get('settlementCycle') or '').strip()
                price_dec, _ = _parse_price_cap(item.get('priceCap'))
                price_num = _decimal_to_json_number(price_dec) if price_dec is not None else ''
                daily_list = _normalize_daily_dates_list(item.get('dailyDates'))
                daily_text = '、'.join(daily_list) if mode == 'current' else ''
                m_key = (pt_name, str(price_num), daily_text)
                bucket = merged.setdefault(m_key, {
                    'point_name': pt_name,
                    'cycles': [],
                    'price': price_num,
                    'daily_text': daily_text,
                })
                if cyc and cyc not in bucket['cycles']:
                    bucket['cycles'].append(cyc)

            for bucket in sorted(merged.values(), key=lambda b: b['point_name']):
                has_weekly = '周结' in bucket['cycles']
                data_rows.append([
                    month_cn,
                    p_name,
                    c_name,
                    bucket['point_name'],
                    '、'.join(bucket['cycles']),
                    bucket['price'],
                    week_short if has_weekly else '',
                    bucket['daily_text'],
                ])

        if not data_rows:
            raise HTTPException(
                status_code=400,
                detail=f'来源月份 {source_month} 在当前筛选范围内没有已建价格任务记录',
            )
    else:
        try:
            projects, cities, stations = _fetch_directory_catalog()
        except Exception as exc:
            _handle_error(exc)
        project_map = {p['code']: p['name'] for p in projects}
        selected_projects = [p for p in projects if not project_filter or p['code'] in project_filter]
        pairs: list[tuple[str, str, str, str]] = []
        for proj in selected_projects:
            p_code, p_name = proj['code'], proj['name']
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

        for p_code, p_name, c_id, c_name in pairs:
            for pt in points_map.get((p_code, c_id)) or []:
                is_first = len(data_rows) == 0
                data_rows.append([
                    month_cn,
                    p_name,
                    c_name,
                    pt['pointName'],
                    body.default_cycle or '',
                    '',
                    week_short if is_first else '',
                    '',
                ])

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

    for r_offset, row_vals in enumerate(data_rows, start=2):
        ws.append(row_vals)
        ws.row_dimensions[r_offset].height = 20
        for c_idx in range(1, len(TEMPLATE_HEADERS) + 1):
            cell = ws.cell(row=r_offset, column=c_idx)
            cell.font = body_font
            cell.alignment = center_align
            cell.border = border

    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = f'A1:{get_column_letter(len(TEMPLATE_HEADERS))}{max(1, len(data_rows) + 1)}'
    col_widths = (14, 15, 13, 28, 16, 13, 38, 22)
    for idx, width in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(idx)].width = width

    guide = wb.create_sheet('填写说明')
    guide_rows = [
        ['字段名', '填写说明'],
        ['月份', '支持「2027年1月」或「2027-01」；留空则使用页面选择的结算月份。同表内所有行必须属于同一月份。'],
        ['项目名称 / 城市名称 / 站点名称', '按新蓝橙系统目录精确匹配，请勿随意改动名称。'],
        ['结算周期', '支持：周结、半月结、月结、日结；同站点同单价多个周期可用顿号/逗号分隔（如：周结、月结）。'],
        ['单价上限', '大于 0 的数字，最多两位小数（人民币元）。空白行（周期和单价都为空）导入时自动忽略。'],
        ['周结周期', '全局统一一套，只需在第 1 行填写，后续行留空自动沿用（每行都填也支持，但各行须一致）。格式示例：1.1-1.10；1.11-1.17；1.18-1.24；1.25-1.31（支持自定义切分与段数，须连续覆盖整月）。'],
        ['日结日期（选填）', '仅结算周期含「日结」时填写，多个日期用逗号分隔，支持 YYYY-MM-DD 或日号（如 1,2,3）。'],
        ['智能导入说明', '系统会自动对比平台当月现状：未建城市归入「新建」，已有城市新增站点归入「补录」，已有站点单价变化归入「修改单价（显示原价→新价）」，无变化自动跳过。'],
    ]
    for r_i, g_row in enumerate(guide_rows, 1):
        guide.append(g_row)
        guide.row_dimensions[r_i].height = 24
        for c_i in range(1, 3):
            cell = guide.cell(row=r_i, column=c_i)
            cell.font = header_font if r_i == 1 else body_font
            cell.fill = header_fill if r_i == 1 else PatternFill(fill_type=None)
            cell.alignment = Alignment(horizontal='left', vertical='center', wrap_text=True)
            cell.border = border
    guide.column_dimensions['A'].width = 28
    guide.column_dimensions['B'].width = 82

    fd, tmp_path = tempfile.mkstemp(prefix='price_task_tpl_', suffix='.xlsx')
    os.close(fd)
    wb.save(tmp_path)

    mode_label = {'blank': '空白模板', 'current': '当前任务', 'prev_month': '复用上月'}[mode]
    proj_tag = '_'.join(project_map.get(c, c) for c in sorted(project_filter)) if project_filter else '全项目'
    filename = f'蓝橙价格任务_{target_month}_{mode_label}_{proj_tag}.xlsx'
    encoded = quote(filename)
    return FileResponse(
        path=tmp_path,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': f"attachment; filename*=UTF-8''{encoded}"},
        background=BackgroundTask(lambda p=tmp_path: Path(p).unlink(missing_ok=True)),
    )


# ---------------------------------------------------------------------------
# 智能解析预检（自动拆分：新建城市 / 补录站点 / 修改单价 / 无变化跳过）
# ---------------------------------------------------------------------------

@router.post('/preview')
async def preview_price_task_import(
    request: Request,
    file: UploadFile = File(...),
    month: str = Form(''),
    week_segments: str = Form(''),
    week_segments_text: str = Form(''),
):
    """解析上传的 Excel（兼容 8 列新模板 / 7 列截图 / 旧 6 列），对比平台现状拆分新建/补录/改价。"""
    require_permission(request, 'reports', 'payroll', any_of=True, allow_multipart=True)
    form_month = month.strip()
    if form_month:
        _month_days(form_month)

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

    col_month = _find_col(('月份', '结算月份'))
    col_project = _find_col(('项目名称', '项目'))
    col_city = _find_col(('城市名称', '城市'))
    col_station = _find_col(('站点名称', '站点'))
    col_cycle = _find_col(('结算周期', '周期'))
    col_price = _find_col(('单价上限', '兼职单价', '单价'))
    col_week = _find_col(('周结周期', '周结日期'))
    col_daily = _find_col(('日结日期（选填）', '日结日期（仅日结填）', '日结日期'))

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

    city_index: dict[tuple[str, str], dict] = {}
    for city in cities:
        c_key = _normalize_city_key(city.get('name', ''))
        if not c_key:
            continue
        c_projs = city.get('projects') or [p['code'] for p in projects]
        for p_code in c_projs:
            city_index[(p_code, c_key)] = city

    # 扫描行，识别目标月份与周结周期文本
    parsed_rows = []
    blank_skipped_rows = 0
    needed_pairs: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    excel_months: set[str] = set()
    excel_week_raws: list[tuple[int, str]] = []

    for excel_row_no, values in enumerate(raw_data_rows, start=2):
        def _cell(idx: int | None):
            if idx is None or idx >= len(values):
                return ''
            val = values[idx]
            return '' if val is None else val

        month_raw = _cell(col_month)
        proj_text = str(_cell(col_project)).strip()
        city_text = str(_cell(col_city)).strip()
        station_text = str(_cell(col_station)).strip()
        cycle_raw = _cell(col_cycle)
        price_raw = _cell(col_price)
        week_raw = str(_cell(col_week)).strip()
        daily_raw = _cell(col_daily)

        if not any((proj_text, city_text, station_text, str(cycle_raw).strip(), str(price_raw).strip())):
            blank_skipped_rows += 1
            continue
        if not str(cycle_raw).strip() and not str(price_raw).strip():
            blank_skipped_rows += 1
            continue

        row_month, row_month_err = parse_month_text(month_raw)
        if row_month:
            excel_months.add(row_month)
        if week_raw:
            excel_week_raws.append((excel_row_no, week_raw))

        proj = project_by_name.get(proj_text) or project_by_code.get(proj_text)
        city = city_index.get((proj['code'], _normalize_city_key(city_text))) if proj else None
        if proj and city:
            pair = (proj['code'], str(city['id']))
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                needed_pairs.append(pair)

        parsed_rows.append({
            'row_no': excel_row_no,
            'month_raw': month_raw,
            'row_month': row_month,
            'row_month_err': row_month_err,
            'project_text': proj_text,
            'city_text': city_text,
            'station_text': station_text,
            'cycle_raw': str(cycle_raw).strip(),
            'price_raw': str(price_raw).strip(),
            'week_raw': week_raw,
            'daily_raw': str(daily_raw).strip(),
            'project': proj,
            'city': city,
        })

    if not parsed_rows:
        raise HTTPException(
            status_code=400,
            detail=f'未检测到有效数据行（共扫描 {len(raw_data_rows)} 行，跳过未填写周期与单价的行 {blank_skipped_rows} 行）',
        )

    if len(excel_months) > 1:
        raise HTTPException(
            status_code=400,
            detail=f'Excel 中存在多个不同月份（{"、".join(sorted(excel_months))}），每次导入仅支持单一月份',
        )
    resolved_month = next(iter(excel_months)) if excel_months else (form_month or dt.date.today().strftime('%Y-%m'))
    _month_days(resolved_month)

    # 解析全局周结周期：优先使用 Excel 周结周期列（第 1 个非空值生效，若多行填写则校验完全一致），否则回退表单参数
    resolved_week_segments: list[dict[str, str]]
    week_source = 'default'
    if excel_week_raws:
        first_row_no, first_week_text = excel_week_raws[0]
        first_segs, first_err = parse_week_segments_text(first_week_text, resolved_month)
        if first_err:
            raise HTTPException(status_code=400, detail=f'第 {first_row_no} 行周结周期无效：{first_err}')
        for r_no, w_text in excel_week_raws[1:]:
            other_segs, other_err = parse_week_segments_text(w_text, resolved_month)
            if other_err:
                raise HTTPException(status_code=400, detail=f'第 {r_no} 行周结周期无效：{other_err}')
            if other_segs != first_segs:
                raise HTTPException(
                    status_code=400,
                    detail=f'第 {r_no} 行周结周期（{w_text}）与第 {first_row_no} 行（{first_week_text}）不一致，同月周结周期须全局统一',
                )
        resolved_week_segments = first_segs
        week_source = 'excel'
    elif week_segments_text.strip():
        segs, seg_err = parse_week_segments_text(week_segments_text, resolved_month)
        if seg_err:
            raise HTTPException(status_code=400, detail=seg_err)
        resolved_week_segments = segs
        week_source = 'form'
    elif week_segments.strip():
        try:
            parsed_segs = json.loads(week_segments)
        except ValueError:
            raise HTTPException(status_code=400, detail='周结周期参数 JSON 格式无效') from None
        resolved_week_segments = validate_week_segments(resolved_month, parsed_segs)
        week_source = 'form'
    else:
        resolved_week_segments = default_week_segments(resolved_month)

    # 拉取系统站点 + 目标月份平台已有任务组与站点明细
    try:
        with authenticated('lanorange_mdr', _noop_log, threading.Event()) as session:
            points_map = _fetch_points_for_pairs(session, needed_pairs)
            existing_group_list = _fetch_all_groups_for_month(session, resolved_month)
            existing_groups: dict[tuple[str, str], dict] = {
                (str(g.get('projectCode') or '').strip(), str(g.get('cityId') or '').strip()): g
                for g in existing_group_list
                if g.get('projectCode') and g.get('cityId')
            }
            # 仅拉取本次 Excel 涉及到的已存在城市组的站点明细
            involved_existing_groups = [
                existing_groups[pair] for pair in needed_pairs if pair in existing_groups
            ]
            existing_details_map = _fetch_details_for_groups(session, involved_existing_groups)
    except Exception as exc:
        _handle_error(exc)

    # 建立已有站点明细索引：(projectCode, cityId, pointCode, cycle) -> detail item
    existing_item_index: dict[tuple[str, str, str, str], dict] = {}
    for (p_code, c_id), detail_list in existing_details_map.items():
        for d_item in detail_list:
            pt_code = str(d_item.get('pointCode') or '').strip()
            cyc = str(d_item.get('settlementCycle') or '').strip()
            if pt_code and cyc:
                existing_item_index[(p_code, c_id, pt_code, cyc)] = d_item

    preview_rows = []
    create_groups_map: dict[tuple[str, str], dict] = {}
    add_station_groups_map: dict[tuple[str, str], dict] = {}
    update_items: list[dict] = []
    unchanged_count = 0
    dup_tracker: set[tuple[str, str, str, str]] = set()
    valid_rows_count = 0
    error_rows_count = 0

    for item in parsed_rows:
        errors: list[str] = []
        if item['row_month_err']:
            errors.append(item['row_month_err'])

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
            daily_dates, daily_err = _parse_daily_dates(item['daily_raw'], resolved_month)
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

        preview_rows.append({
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
        })

        if not (row_valid and proj and city and matched_point and price_dec is not None):
            continue

        g_key = (proj['code'], str(city['id']))
        existing_group = existing_groups.get(g_key)
        if existing_group is None:
            # 1) 城市本月未建 -> 归入新建城市分组
            group = create_groups_map.setdefault(g_key, {
                'key': f'create|{proj["code"]}|{city["id"]}',
                'project_code': proj['code'],
                'project_name': proj['name'],
                'city_id': str(city['id']),
                'city_name': city['name'],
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
        else:
            # 2) 城市本月已建 -> 逐周期对比已有明细：区分「改价」「无变化」「补录站点」
            missing_cycles: list[str] = []
            for cyc in cycles:
                ex_item = existing_item_index.get((proj['code'], str(city['id']), matched_point['pointCode'], cyc))
                if ex_item is None:
                    missing_cycles.append(cyc)
                    continue
                old_dec, _ = _parse_price_cap(ex_item.get('priceCap'))
                old_daily = _normalize_daily_dates_list(ex_item.get('dailyDates'))
                new_daily = daily_dates if cyc == '日结' else []
                price_changed = (old_dec != price_dec)
                daily_changed = (cyc == '日结' and old_daily != new_daily)
                if price_changed or daily_changed:
                    update_items.append({
                        'key': f'update|{ex_item.get("id")}',
                        'task_id': ex_item.get('id'),
                        'row_no': item['row_no'],
                        'project_code': proj['code'],
                        'project_name': proj['name'],
                        'city_id': str(city['id']),
                        'city_name': city['name'],
                        'point_code': matched_point['pointCode'],
                        'point_name': matched_point['pointName'],
                        'settlement_cycle': cyc,
                        'old_price_cap': f'{old_dec:.2f}' if old_dec is not None else '',
                        'price_cap': f'{price_dec:.2f}',
                        'old_daily_dates': old_daily,
                        'daily_dates': new_daily,
                        'status_name': str(ex_item.get('statusName') or ''),
                    })
                else:
                    unchanged_count += 1

            if missing_cycles:
                add_group = add_station_groups_map.setdefault(g_key, {
                    'key': f'add|{proj["code"]}|{city["id"]}',
                    'project_code': proj['code'],
                    'project_name': proj['name'],
                    'city_id': str(city['id']),
                    'city_name': city['name'],
                    'has_weekly': False,
                    'station_count': 0,
                    'rows': [],
                })
                if '周结' in missing_cycles:
                    add_group['has_weekly'] = True
                add_group['station_count'] += 1
                add_group['rows'].append({
                    'row_no': item['row_no'],
                    'point_codes': [matched_point['pointCode']],
                    'point_name': matched_point['pointName'],
                    'cycles': missing_cycles,
                    'price_cap': f'{price_dec:.2f}',
                    'daily_dates': daily_dates if '日结' in missing_cycles else [],
                })

    create_groups = list(create_groups_map.values())
    add_station_groups = list(add_station_groups_map.values())
    return {
        'month': resolved_month,
        'week_segments': resolved_week_segments,
        'week_segments_text': format_week_segments_short(resolved_week_segments),
        'week_source': week_source,
        'summary': {
            'total_rows': len(raw_data_rows),
            'blank_skipped_rows': blank_skipped_rows,
            'effective_rows': len(parsed_rows),
            'valid_rows': valid_rows_count,
            'error_rows': error_rows_count,
            'create_group_count': len(create_groups),
            'add_station_group_count': len(add_station_groups),
            'update_item_count': len(update_items),
            'unchanged_count': unchanged_count,
        },
        'create_groups': create_groups,
        'add_station_groups': add_station_groups,
        'update_items': update_items,
        'rows': preview_rows,
    }


# ---------------------------------------------------------------------------
# 批量执行写操作：新建 / 补录 / 改价 / 统一应用导入 / 确认 / 删除
# ---------------------------------------------------------------------------

def _execute_create_groups(session, month: str, validated_segments: list[dict[str, str]], groups: list[BatchCreateGroup]):
    results = []
    ok_count = 0
    fail_count = 0
    for group in groups:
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
            fail_count += 1
            results.append({
                'action': 'create',
                'label': f'{group.project_name} · {group.city_name}（{len(group.rows)} 站）',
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
            ok_count += 1
            results.append({
                'action': 'create',
                'project_code': group.project_code,
                'project_name': group.project_name,
                'city_id': group.city_id,
                'city_name': group.city_name,
                'station_count': len(group.rows),
                'label': f'{group.project_name} · {group.city_name}（{len(group.rows)} 站）',
                'ok': True,
                'message': '新建成功（状态：未确认）',
            })
        except SourceAuthenticationRequired:
            raise
        except Exception as exc:
            fail_count += 1
            results.append({
                'action': 'create',
                'project_code': group.project_code,
                'project_name': group.project_name,
                'city_id': group.city_id,
                'city_name': group.city_name,
                'station_count': len(group.rows),
                'label': f'{group.project_name} · {group.city_name}（{len(group.rows)} 站）',
                'ok': False,
                'message': str(exc),
            })
    return ok_count, fail_count, results


def _execute_add_station_groups(session, month: str, validated_segments: list[dict[str, str]], groups: list[BatchCreateGroup]):
    results = []
    ok_count = 0
    fail_count = 0
    for group in groups:
        for row in group.rows:
            price_dec, price_err = _parse_price_cap(row.price_cap)
            label = f'{group.project_name} · {group.city_name}（补录 {len(row.point_codes)} 站 / {"、".join(row.cycles)}）'
            if price_err or price_dec is None:
                fail_count += 1
                results.append({'action': 'add_station', 'label': label, 'ok': False, 'message': price_err or '单价上限无效'})
                continue
            payload = {
                'month': month,
                'projectCode': group.project_code,
                'cityId': group.city_id,
                'pointCodes': row.point_codes,
                'cycles': row.cycles,
                'priceCap': _decimal_to_json_number(price_dec),
                'dailyDates': row.daily_dates if '日结' in row.cycles else [],
            }
            if '周结' in row.cycles:
                payload['weekSegments'] = validated_segments
            try:
                _mdr_post_json(session, GROUP_ADD_STATION_PATH, payload)
                ok_count += 1
                results.append({
                    'action': 'add_station',
                    'project_code': group.project_code,
                    'project_name': group.project_name,
                    'city_id': group.city_id,
                    'city_name': group.city_name,
                    'station_count': len(row.point_codes),
                    'label': label,
                    'ok': True,
                    'message': '补录成功（状态：未确认）',
                })
            except SourceAuthenticationRequired:
                raise
            except Exception as exc:
                fail_count += 1
                results.append({
                    'action': 'add_station',
                    'project_code': group.project_code,
                    'project_name': group.project_name,
                    'city_id': group.city_id,
                    'city_name': group.city_name,
                    'station_count': len(row.point_codes),
                    'label': label,
                    'ok': False,
                    'message': str(exc),
                })
    return ok_count, fail_count, results


def _execute_update_items(session, items: list[BatchUpdateItem]):
    results = []
    ok_count = 0
    fail_count = 0
    for item in items:
        price_dec, price_err = _parse_price_cap(item.price_cap)
        label = (
            f'{item.city_name} · {item.point_name}（{item.settlement_cycle}）'
            if item.point_name
            else f'任务 #{item.task_id}'
        )
        if price_err or price_dec is None:
            fail_count += 1
            results.append({'action': 'update', 'task_id': item.task_id, 'label': label, 'ok': False, 'message': price_err or '单价上限无效'})
            continue
        payload = {
            'priceCap': _decimal_to_json_number(price_dec),
            'dailyDates': item.daily_dates if item.settlement_cycle == '日结' else [],
        }
        try:
            _mdr_request_json(session, 'PUT', TASK_ITEM_PATH_TEMPLATE.format(task_id=item.task_id), payload)
            ok_count += 1
            diff_msg = f'¥{item.old_price_cap} → ¥{price_dec:.2f}' if item.old_price_cap else f'已更新为 ¥{price_dec:.2f}'
            results.append({'action': 'update', 'task_id': item.task_id, 'label': label, 'ok': True, 'message': diff_msg})
        except SourceAuthenticationRequired:
            raise
        except Exception as exc:
            fail_count += 1
            results.append({'action': 'update', 'task_id': item.task_id, 'label': label, 'ok': False, 'message': str(exc)})
    return ok_count, fail_count, results


@router.post('/batch-create')
def batch_create_price_tasks(body: BatchCreateRequest, request: Request):
    require_permission(request, 'reports', 'payroll', any_of=True)
    month = body.month.strip()
    validated_segments = validate_week_segments(month, body.week_segments or None)
    if not body.groups:
        raise HTTPException(status_code=400, detail='没有可提交的城市任务分组')
    try:
        with authenticated('lanorange_mdr', _noop_log, threading.Event()) as session:
            ok_count, fail_count, results = _execute_create_groups(session, month, validated_segments, body.groups)
    except Exception as exc:
        _handle_error(exc)
    return {
        'month': month,
        'total_groups': len(body.groups),
        'success_count': ok_count,
        'failed_count': fail_count,
        'results': results,
    }


@router.post('/batch-update')
def batch_update_price_tasks(body: BatchUpdateRequest, request: Request):
    """跨城市批量修改站点单价上限（支持已确认状态修订）。"""
    require_permission(request, 'reports', 'payroll', any_of=True)
    if not body.items:
        raise HTTPException(status_code=400, detail='没有需要保存的单价修改项')
    try:
        with authenticated('lanorange_mdr', _noop_log, threading.Event()) as session:
            ok_count, fail_count, results = _execute_update_items(session, body.items)
    except Exception as exc:
        _handle_error(exc)
    return {
        'total_items': len(body.items),
        'success_count': ok_count,
        'failed_count': fail_count,
        'results': results,
    }


@router.post('/apply-import')
def apply_price_task_import(body: ApplyImportRequest, request: Request):
    """一次性应用 Excel 智能预览确认的新建城市、补录站点、修改单价三类操作，可选自动确认。"""
    require_permission(request, 'reports', 'payroll', any_of=True)
    month = body.month.strip()
    validated_segments = validate_week_segments(month, body.week_segments or None)
    if not (body.create_groups or body.add_station_groups or body.update_items):
        raise HTTPException(status_code=400, detail='请至少勾选一项要执行的变更')

    confirm_results = []
    confirm_ok = 0
    confirm_fail = 0
    pending_confirm_groups: list[dict] = []

    try:
        with authenticated('lanorange_mdr', _noop_log, threading.Event()) as session:
            c_ok, c_fail, c_res = _execute_create_groups(session, month, validated_segments, body.create_groups)
            a_ok, a_fail, a_res = _execute_add_station_groups(session, month, validated_segments, body.add_station_groups)
            u_ok, u_fail, u_res = _execute_update_items(session, body.update_items)

            # 收集本次新建/补录成功的唯一城市，用于自动确认或前端 Step 3 一键确认
            seen_cities: set[tuple[str, str]] = set()
            touched_cities: list[dict] = []
            for r in c_res + a_res:
                if not r.get('ok'):
                    continue
                p_code = str(r.get('project_code') or '').strip()
                c_id = str(r.get('city_id') or '').strip()
                if p_code and c_id and (p_code, c_id) not in seen_cities:
                    seen_cities.add((p_code, c_id))
                    touched_cities.append({
                        'month': month,
                        'project_code': p_code,
                        'project_name': r.get('project_name') or p_code,
                        'city_id': c_id,
                        'city_name': r.get('city_name') or c_id,
                        'station_count': r.get('station_count') or 0,
                    })

            if body.auto_confirm and touched_cities:
                for tc in touched_cities:
                    label = f'{tc["project_name"]} · {tc["city_name"]}（自动确认）'
                    try:
                        _mdr_post_json(
                            session,
                            GROUP_CONFIRM_PATH,
                            {'month': month, 'projectCode': tc['project_code'], 'cityId': tc['city_id']},
                        )
                        confirm_ok += 1
                        confirm_results.append({'action': 'confirm', 'label': label, 'ok': True, 'message': '已自动确认，生成价格提审'})
                    except SourceAuthenticationRequired:
                        raise
                    except Exception as exc:
                        confirm_fail += 1
                        pending_confirm_groups.append(tc)
                        confirm_results.append({'action': 'confirm', 'label': label, 'ok': False, 'message': str(exc)})
            else:
                pending_confirm_groups = touched_cities
    except Exception as exc:
        _handle_error(exc)

    all_results = c_res + a_res + u_res + confirm_results
    return {
        'month': month,
        'auto_confirm': body.auto_confirm,
        'total_actions': len(all_results),
        'success_count': c_ok + a_ok + u_ok + confirm_ok,
        'failed_count': c_fail + a_fail + u_fail + confirm_fail,
        'confirmed_count': confirm_ok,
        'pending_confirm_groups': pending_confirm_groups,
        'results': all_results,
    }


@router.post('/batch-confirm')
def batch_confirm_price_tasks(body: BatchConfirmRequest, request: Request):
    """确认一个或多个城市价格任务组（生成价格提审）。"""
    require_permission(request, 'reports', 'payroll', any_of=True)
    if not body.groups:
        raise HTTPException(status_code=400, detail='请至少选择一个待确认的城市任务组')

    results = []
    ok_count = 0
    fail_count = 0
    try:
        with authenticated('lanorange_mdr', _noop_log, threading.Event()) as session:
            for g in body.groups:
                label = f'{g.project_name or g.project_code} · {g.city_name or g.city_id}（{g.month}）'
                try:
                    _mdr_post_json(
                        session,
                        GROUP_CONFIRM_PATH,
                        {'month': g.month.strip(), 'projectCode': g.project_code.strip(), 'cityId': g.city_id.strip()},
                    )
                    ok_count += 1
                    results.append({'label': label, 'ok': True, 'message': '确认成功，已生成价格提审'})
                except SourceAuthenticationRequired:
                    raise
                except Exception as exc:
                    fail_count += 1
                    results.append({'label': label, 'ok': False, 'message': str(exc)})
    except Exception as exc:
        _handle_error(exc)

    return {
        'total_groups': len(body.groups),
        'success_count': ok_count,
        'failed_count': fail_count,
        'results': results,
    }


@router.post('/delete-item')
def delete_price_task_item(body: DeleteItemRequest, request: Request):
    require_permission(request, 'reports', 'payroll', any_of=True)
    try:
        with authenticated('lanorange_mdr', _noop_log, threading.Event()) as session:
            _mdr_request_json(session, 'DELETE', TASK_ITEM_PATH_TEMPLATE.format(task_id=body.task_id))
    except Exception as exc:
        _handle_error(exc)
    return {'ok': True, 'task_id': body.task_id}


@router.post('/delete-group')
def delete_price_task_group(body: DeleteGroupRequest, request: Request):
    require_permission(request, 'reports', 'payroll', any_of=True)
    try:
        with authenticated('lanorange_mdr', _noop_log, threading.Event()) as session:
            _mdr_post_json(
                session,
                GROUP_DELETE_PATH,
                {'month': body.month.strip(), 'projectCode': body.project_code.strip(), 'cityId': body.city_id.strip()},
            )
    except Exception as exc:
        _handle_error(exc)
    return {'ok': True}
