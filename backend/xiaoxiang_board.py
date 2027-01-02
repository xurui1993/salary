"""小象灯塔商配送数据看板：日维度骑手分析查询与工作簿生成。

数据看板（zl.meituan.com 知了）与灯塔通知中心分属两套登录域，
查询接口只依赖 Cookie，无需签名参数；浏览器只负责登录拿会话。
"""
from datetime import date, timedelta
from pathlib import Path
import json
import re
import os
import tempfile
import uuid

import requests
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

import xiaoxiang_lighthouse
from excel_styles import prepared_write_only_rows, style_applier
from fengshen_auth import dpapi
from fengshen_bill import BillCollectionError, column_width, display_width
from xiaoxiang_lighthouse import LighthouseError, SessionExpired

BOARD_BASE = 'https://zl.meituan.com'
BOARD_ENTRY = BOARD_BASE + '/board/delivery.html'
BOARD_QUERY_PATH = '/api/m/mustang/one/app/query'
_DEFAULT_BOARD_SESSION_FILE = Path(__file__).resolve().parent / '.local_auth' / 'xiaoxiang_board.dpapi'
BOARD_SESSION_FILE = _DEFAULT_BOARD_SESSION_FILE
BOARD_SESSION_ENTROPY = b'aegis-xiaoxiang-board-v1'


def board_session_file() -> Path:
    if BOARD_SESSION_FILE != _DEFAULT_BOARD_SESSION_FILE:
        return BOARD_SESSION_FILE
    from global_workbench_config import is_shared_source
    if is_shared_source('xiaoxiang'):
        return BOARD_SESSION_FILE
    from workspace_context import current_workspace, is_isolated_workspace, workspace_auth_dir
    wid = current_workspace()
    if is_isolated_workspace(wid):
        return workspace_auth_dir(wid) / 'xiaoxiang_board.dpapi'
    return BOARD_SESSION_FILE
BOARD_STATE_LIMIT = 256 * 1024
APPLICATION_ID = 1741336293230
MODULE_ID = 'um82vmwflyey8'
SUB_QUERY_ID = 'm830ltt71e350'
MEASURES = (
    'transport_push_order_cnt', 'transport_end_order_cnt',
    'subscribe_partner_advance_arrive_order_cnt', 'supplier_overtime_order_cnt',
    'supplier_serious_overtime_order_cnt', 'supplier_transport_ontime_rate',
    'supplier_serious_overtime_rate', 'supplier_transport_complain_cnt',
    'supplier_transport_bad_cnt', 'supplier_transport_bad_rate',
    'supplier_transport_good_cnt', 'supplier_illegal_point_finish_cnt',
    'supplier_illegal_point_finish_rate', 'fast_30min_delivery_order_rate',
)
DAILY_SHEET_TITLE = '日维度骑手分析'
MONTHLY_SHEET_TITLE = '月维度骑手分析'
DAILY_RANGE_LIMIT = 31
DAILY_FONT = Font(name='微软雅黑', size=10)
DAILY_CENTER = Alignment(horizontal='center', vertical='center')
# 参考样表：表头浅橙底色（主题色 accent6 F79646 淡色 80%），数据行不加底色。
DAILY_HEADER_FILL = PatternFill(fill_type='solid', fgColor='FFFDEADA')
# 比率列保留百分比展示：单元格存 0-1 数值，格式 0.00%。
DAILY_RATE_MEASURES = frozenset(code for code in MEASURES if code.endswith('_rate'))
DAILY_PERCENT_FORMAT = '0.00%'


def query_body(day, supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID):
    key = day.strftime('%Y%m%d')
    return {
        'applicationId': APPLICATION_ID,
        'summary': {'type': 'UNIONALL'},
        'queries': [{
            'subQueryId': SUB_QUERY_ID,
            'dims': ['rider_id', 'site_id'],
            'measures': list(MEASURES),
            'filters': [{'filterCode': 'transport_supplier_id', 'ruleValue': str(supplier_id),
                         'logic': 'AND', 'ruleType': 'IN', 'extra': {}}],
            'dateDim': {'dateKey': [key, key], 'dateType': 'DAY',
                        'ratioType': [], 'ratioOrigin': [], 'ratioDateOrigin': [],
                        'weekRange': '1', 'aggrDateDim': False},
            'splitDims': [], 'queryOptions': {'filterAllMeasuresNull': False},
            'measureFilters': [], 'rollup': {}, 'pageInfo': {}, 'sortInfos': [],
        }],
        'extra': {'debug': False, 'moduleId': MODULE_ID, 'feParams': '', 'subQueryCloneMapping': {}},
    }


def board_session(state):
    session = xiaoxiang_lighthouse.session_from_state(state)
    session.headers.update({'Origin': BOARD_BASE, 'Referer': BOARD_ENTRY})
    return session


def board_host_allowed(domain):
    """知了看板登录域：zl.meituan.com 与大象 SSO（sankuai.com）。"""
    domain = str(domain or '').lower().lstrip('.')
    return domain == 'zl.meituan.com' or domain == 'sankuai.com' or domain.endswith('.sankuai.com')


def scoped_board_state(state):
    if (not isinstance(state, dict) or not isinstance(state.get('cookies'), list)
            or not isinstance(state.get('origins'), list)):
        raise LighthouseError('看板会话格式无效，请重新登录')
    cookies, seen = [], set()
    for cookie in state['cookies']:
        if not isinstance(cookie, dict) or not board_host_allowed(cookie.get('domain')):
            continue
        name, value = cookie.get('name'), cookie.get('value')
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        if not 0 < len(name) <= 128 or len(value) > 16384:
            continue
        key = (cookie.get('domain'), cookie.get('path') or '/', name)
        if key in seen:
            continue
        seen.add(key)
        cookies.append(cookie)
    origins = [origin for origin in state['origins']
               if isinstance(origin, dict)
               and str(origin.get('origin', '')).startswith('https://')
               and board_host_allowed(origin.get('origin', '').split('://', 1)[-1].split('/', 1)[0])]
    return {'cookies': cookies, 'origins': origins}


def load_board_state(path=None):
    """读本机保留的看板 SSO 会话；缺失或异常时返回 None，不影响登录流程。"""
    path = Path(path) if path is not None else board_session_file()
    if not path.exists():
        return None
    try:
        if path.is_symlink() or path.stat().st_size > BOARD_STATE_LIMIT:
            return None
        data = json.loads(dpapi(path.read_bytes(), decrypt=True, entropy=BOARD_SESSION_ENTROPY))
        if data.get('source') != 'xiaoxiang_board_session':
            return None
        state = scoped_board_state(data.get('state'))
        return state if state['cookies'] else None
    except Exception:
        return None


def save_board_state(state, path=None):
    scoped = scoped_board_state(state)
    if not scoped['cookies']:
        raise LighthouseError('看板会话缺少 Cookie，未保存')
    path = Path(path) if path is not None else board_session_file()
    payload = json.dumps({'source': 'xiaoxiang_board_session', 'state': scoped},
                         ensure_ascii=True, separators=(',', ':')).encode('utf-8')
    if len(payload) > BOARD_STATE_LIMIT:
        raise LighthouseError('看板会话过大，未保存')
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.encrypted.part', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(dpapi(payload, entropy=BOARD_SESSION_ENTROPY))
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def discard_board_state(path=None):
    try:
        resolved = Path(path) if path is not None else board_session_file()
        resolved.unlink(missing_ok=True)
    except OSError:
        pass


def _board_json(response):
    """统一校验看板/明细接口响应；返回解析后的 data 字典。"""
    if response.status_code in (401, 403):
        raise SessionExpired('小象数据看板登录已失效，请重新完成来源认证')
    if response.status_code != 200:
        raise LighthouseError('小象数据看板接口返回 HTTP {}'.format(response.status_code))
    final_url = str(getattr(response, 'url', '') or '')
    if 'passport.meituan.com' in final_url or 'ssosv.sankuai.com' in final_url \
            or 'text/html' in str(response.headers.get('content-type') or ''):
        raise SessionExpired('小象数据看板登录已失效，请重新完成来源认证')
    try:
        body = response.json()
    except ValueError:
        raise LighthouseError('小象数据看板接口返回内容不是 JSON，页面可能已改版') from None
    if not isinstance(body, dict):
        raise LighthouseError('小象数据看板接口返回结构无效')
    if body.get('code') != 0:
        raise LighthouseError('小象数据看板接口错误：{}'.format(body.get('msg') or body.get('code')))
    data = body.get('data')
    if not isinstance(data, dict):
        raise LighthouseError('小象数据看板接口缺少有效数据结构')
    return data


def _board_post(session, payload, cancelled=None):
    response = xiaoxiang_lighthouse.request_with_retry(
        lambda: session.post(BOARD_BASE + BOARD_QUERY_PATH, json=payload, timeout=60),
        desc='小象数据看板',
        cancelled=cancelled,
    )
    return _board_json(response)


def _month_bounds(year: int, month: int):
    first = date(year, month, 1)
    if month == 12:
        last = date(year, 12, 31)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    return first, last


def _iter_year_months(start, end):
    first = start if isinstance(start, date) else date.fromisoformat(str(start))
    last = end if isinstance(end, date) else date.fromisoformat(str(end))
    if first > last:
        raise LighthouseError('开始日期不能晚于结束日期')
    result = []
    year, month = first.year, first.month
    while (year, month) <= (last.year, last.month):
        result.append((year, month))
        if month == 12:
            year, month = year + 1, 1
        else:
            month += 1
    return result


def monthly_query_body(year: int, month: int, supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID):
    first, last = _month_bounds(year, month)
    return {
        'applicationId': APPLICATION_ID,
        'summary': {'type': 'UNIONALL'},
        'queries': [{
            'subQueryId': SUB_QUERY_ID,
            'dims': ['rider_id', 'site_id'],
            'measures': list(MEASURES),
            'filters': [{'filterCode': 'transport_supplier_id', 'ruleValue': str(supplier_id),
                         'logic': 'AND', 'ruleType': 'IN', 'extra': {}}],
            'dateDim': {'dateKey': [first.strftime('%Y%m%d'), last.strftime('%Y%m%d')], 'dateType': 'MONTH',
                        'ratioType': [], 'ratioOrigin': [], 'ratioDateOrigin': [],
                        'weekRange': '1', 'aggrDateDim': False},
            'splitDims': [], 'queryOptions': {'filterAllMeasuresNull': False},
            'measureFilters': [], 'rollup': {}, 'pageInfo': {}, 'sortInfos': [],
        }],
        'extra': {'debug': False, 'moduleId': MODULE_ID, 'feParams': '', 'subQueryCloneMapping': {}},
    }


def query_rider_monthly(session, year: int, month: int, supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID):
    data = _board_post(session, monthly_query_body(year, month, supplier_id))
    rows, metas = data.get('data'), data.get('metas')
    if (not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)
            or not isinstance(metas, list) or not metas or not all(isinstance(meta, dict) for meta in metas)):
        raise LighthouseError('小象月维度骑手分析行或列定义结构无效，未发布文件')
    codes = [meta.get('fieldCode') for meta in metas]
    if not all(isinstance(code, str) and code for code in codes) or len(set(codes)) != len(codes):
        raise LighthouseError('小象月维度骑手分析未返回列定义，页面可能已改版')
    total = data.get('total')
    if total is not None and (type(total) is not int or total < 0 or total != len(rows)):
        raise LighthouseError('小象月维度骑手分析总数与返回记录不一致，未发布不完整文件')
    return {'rows': rows, 'metas': metas, 'total': data.get('total')}


def fetch_rider_monthly_range(start, end, log=None, cancelled=None):
    """按日期区间所含自然月拉取月维度骑手分析有效数据（完成单量 > 0）。"""
    log = log or (lambda message, *args, **kwargs: None)
    months = _iter_year_months(start, end)
    try:
        state = xiaoxiang_lighthouse.load_state()
    except LighthouseError as exc:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise BillCollectionError('小象灯塔/知了看板会话不可用（{}），请先在系统通道完成小象灯塔及知了看板认证'.format(exc)) from None
    if state is None:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise BillCollectionError('尚未保存小象灯塔/知了看板会话，请先在系统通道完成认证')

    collected = []
    canonical_metas = None
    canonical_columns = None
    use_parallel = len(months) > 1 and not hasattr(query_rider_monthly, 'assert_called')
    try:
        if use_parallel:
            import threading as _threading
            from concurrent.futures import ThreadPoolExecutor

            local = _threading.local()
            created_sessions = []
            sess_lock = _threading.Lock()

            def _worker_sess():
                sess = getattr(local, 'session', None)
                if sess is None:
                    sess = board_session(state)
                    local.session = sess
                    with sess_lock:
                        created_sessions.append(sess)
                return sess

            def _fetch_month(ym_tuple):
                year, month = ym_tuple
                if cancelled is not None and cancelled.is_set():
                    raise LighthouseError('月维度骑手分析已取消')
                ym = f'{year:04d}-{month:02d}'
                log(f'[下载] 正在查询小象月维度骑手分析（{ym}）')
                return ym, query_rider_monthly(_worker_sess(), year, month)

            try:
                with ThreadPoolExecutor(max_workers=min(4, len(months)), thread_name_prefix='xx-monthly') as pool:
                    month_results = list(pool.map(_fetch_month, months))
            finally:
                for sess in created_sessions:
                    try:
                        sess.close()
                    except Exception:
                        pass
        else:
            session = board_session(state)
            try:
                month_results = []
                for year, month in months:
                    if cancelled is not None and cancelled.is_set():
                        raise LighthouseError('月维度骑手分析已取消')
                    ym = f'{year:04d}-{month:02d}'
                    log(f'[下载] 正在查询小象月维度骑手分析（{ym}）')
                    month_results.append((ym, query_rider_monthly(session, year, month)))
            finally:
                session.close()

        for ym, result in month_results:
            rows, metas = result['rows'], result['metas']
            if not rows:
                continue
            columns = daily_columns(metas)
            valid_rows = filter_daily_rows(columns, rows)
            if canonical_metas is None:
                canonical_metas = metas
                canonical_columns = columns
            collected.append((ym, valid_rows))
            log(f'[进度] 月维度骑手分析 {ym}：原始 {len(rows)} 行，有效 {len(valid_rows)} 行')
    except SessionExpired:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise
    if not collected or canonical_columns is None:
        raise LighthouseError('所选月份内没有有效的月维度骑手分析数据')
    return {'months': collected, 'columns': canonical_columns, 'metas': canonical_metas}


def generate_rider_monthly(start, end, directory, log=None, cancelled=None):
    """独立导出月维度骑手分析（全量有效骑手，不做准时率阈值过滤）。"""
    log = log or (lambda message, *args, **kwargs: None)
    fetched = fetch_rider_monthly_range(start, end, log=log, cancelled=cancelled)
    months = fetched['months']
    columns = fetched['columns']
    multi = len(months) > 1
    header = (['月份'] if multi else []) + [name for _, name in columns]
    formats = ([None] if multi else []) + [
        DAILY_PERCENT_FORMAT if code in DAILY_RATE_MEASURES else None for code, _ in columns
    ]
    records = []
    for ym, valid_rows in months:
        for row in valid_rows:
            if cancelled is not None and cancelled.is_set():
                raise LighthouseError('月维度骑手分析已取消')
            vals = daily_values(columns, row)
            records.append([ym, *vals] if multi else vals)
    if not records:
        raise LighthouseError('所选月份内没有有效的月维度骑手分析数据')
    if multi:
        filename = f'月维度骑手分析{months[0][0]}-{months[-1][0]}.xlsx'
    else:
        filename = f'月维度骑手分析{months[0][0]}.xlsx'
    target = Path(directory) / filename
    info = _write_daily_table(
        header, records, target, '.monthly_', cancelled, formats, sheet_title=MONTHLY_SHEET_TITLE
    )
    log(f'[校验] 月维度骑手分析：{info["rows"]} 行 / {info["columns"]} 列')
    return target


def query_rider_daily(session, day, supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID):
    data = _board_post(session, query_body(day, supplier_id))
    rows, metas = data.get('data'), data.get('metas')
    if (not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)
            or not isinstance(metas, list) or not metas or not all(isinstance(meta, dict) for meta in metas)):
        raise LighthouseError('小象数据看板行或列定义结构无效，未发布文件')
    codes = [meta.get('fieldCode') for meta in metas]
    if not all(isinstance(code, str) and code for code in codes) or len(set(codes)) != len(codes):
        raise LighthouseError('小象数据看板未返回列定义，页面可能已改版')
    total = data.get('total')
    if total is not None and (type(total) is not int or total < 0 or total != len(rows)):
        raise LighthouseError('小象数据看板总数与返回记录不一致，请核对接口分页；未发布不完整文件')
    return {'rows': rows, 'metas': metas, 'total': data.get('total')}


def board_probe(state, day=None, timeout=None):
    """已登录（两个登录域）时静默查询一次；失败抛 SessionExpired/LighthouseError。"""
    session = board_session(state)
    if timeout is not None:
        from auth_browser_runtime import bounded_requests
        bounded_requests(session, timeout)
    try:
        query_rider_daily(session, day or date.today() - timedelta(days=1))
    finally:
        session.close()


def _cell(value):
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r'-?\d+', text):
            return int(text)
        if re.fullmatch(r'-?\d+\.\d+', text):
            return float(text)
        return text
    return value


def _numeric_identifier(value):
    """纯数字编号转数值；前导零或超长编号保留文本，避免失真。"""
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r'\d{1,15}', text) and (len(text) == 1 or not text.startswith('0')):
            return int(text)
        return text
    if isinstance(value, float) and value.is_integer() and abs(value) <= 10 ** 15:
        return int(value)
    return value


def _rate_value(value):
    """比率列转 0-1 数值并配百分比格式；'88%' 与 '0.88' 等价，不可解析保留原文。"""
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if text.endswith('%'):
            try:
                return float(text[:-1]) / 100
            except ValueError:
                return text
        try:
            return float(text)
        except ValueError:
            return text
    return value


def daily_columns(metas):
    """Raw API column definitions; IDs and dimensions stay literal text."""
    columns = [(meta.get('fieldCode'), str(meta.get('name') or meta.get('fieldCode')))
               for meta in metas if isinstance(meta, dict) and meta.get('fieldCode')]
    if not columns or len({code for code, _ in columns}) != len(columns):
        raise LighthouseError('日维度骑手分析列定义无效')
    return columns


def daily_values(columns, row):
    values = []
    for code, _ in columns:
        value = row.get(code)
        if code in DAILY_RATE_MEASURES:
            values.append(_rate_value(value))
            continue
        if code.endswith('_id') and isinstance(value, float) and (not value.is_integer() or abs(value) > 2**53):
            raise LighthouseError('骑手或站点编号存在数值精度风险，未发布文件')
        if code.endswith('_id'):
            values.append(_numeric_identifier(value))
        elif code in MEASURES:
            values.append(_cell(value))
        else:
            values.append(None if value is None else str(value))
    return values


COMPLETION_FIELD = 'transport_end_order_cnt'
COMPLETION_LABEL = '配送完成单量'


def _completion_index(columns):
    for index, (code, name) in enumerate(columns):
        if code == COMPLETION_FIELD:
            return index
    for index, (_, name) in enumerate(columns):
        if name.strip() == COMPLETION_LABEL:
            return index
    return None


def _empty_completion(value):
    """缺失、非数字或 <=0 的配送完成单量视为无效行。"""
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return not value > 0
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return True
        try:
            return not float(text) > 0
        except ValueError:
            return True
    return True


def filter_daily_rows(columns, rows):
    index = _completion_index(columns)
    if index is None:
        return rows
    code = columns[index][0]
    return [row for row in rows if not _empty_completion(row.get(code))]


def _write_daily_table(header, records, target, prefix, cancelled=None, number_formats=None, sheet_title=DAILY_SHEET_TITLE):
    """微软雅黑 10、居中、自适应列宽、冻结首行、表头浅橙底色、比率列百分比格式；临时文件成功后再替换目标。"""
    import xlsxwriter

    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(prefix + uuid.uuid4().hex + '.xlsx')
    widths = [display_width(name) for name in header]
    for values in records[:2000]:
        for index, value in enumerate(values):
            widths[index] = max(widths[index], display_width(value))
    if number_formats:
        for index, fmt in enumerate(number_formats):
            # 百分比按显示文本估宽，避免 '88.00%' 这类渲染被截断。
            if fmt:
                widths[index] = max(widths[index], display_width('-13.95%'))
    workbook = xlsxwriter.Workbook(str(temporary), {
        'constant_memory': True,
        'strings_to_formulas': False,
        'strings_to_urls': False,
        'remove_timezone': True,
    })
    closed = False
    try:
        sheet = workbook.add_worksheet(sheet_title)
        sheet.freeze_panes(1, 0)
        hdr_fmt = workbook.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter',
            'bg_color': '#FDEADA',
        })
        base_fmt = workbook.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter',
        })
        fmt_cache = {}
        col_fmts = []
        for idx in range(len(header)):
            num_fmt = number_formats[idx] if (number_formats and idx < len(number_formats)) else None
            if num_fmt:
                if num_fmt not in fmt_cache:
                    fmt_cache[num_fmt] = workbook.add_format({
                        'font_name': '微软雅黑', 'font_size': 10,
                        'align': 'center', 'valign': 'vcenter',
                        'num_format': num_fmt,
                    })
                col_fmts.append(fmt_cache[num_fmt])
            else:
                col_fmts.append(base_fmt)
        for index, width in enumerate(widths):
            sheet.set_column(index, index, column_width(width))
        for col_idx, name in enumerate(header):
            sheet.write_string(0, col_idx, str(name), hdr_fmt)
        for row_idx, values in enumerate(records, start=1):
            if row_idx & 255 == 0 and cancelled is not None and cancelled.is_set():
                raise LighthouseError('日维度骑手分析已取消')
            for col_idx, value in enumerate(values):
                cell_fmt = col_fmts[col_idx]
                if value is None:
                    sheet.write_blank(row_idx, col_idx, None, cell_fmt)
                elif isinstance(value, bool):
                    sheet.write_boolean(row_idx, col_idx, value, cell_fmt)
                elif isinstance(value, (int, float)):
                    sheet.write_number(row_idx, col_idx, value, cell_fmt)
                else:
                    sheet.write_string(row_idx, col_idx, str(value), cell_fmt)
        if cancelled is not None and cancelled.is_set():
            raise LighthouseError('日维度骑手分析已取消')
        workbook.close()
        closed = True
        os.replace(temporary, target)
    finally:
        if not closed:
            try:
                workbook.close()
            except Exception:
                pass
        temporary.unlink(missing_ok=True)
    return {'rows': len(records), 'columns': len(header)}


def write_workbook(data, target, cancelled=None):
    rows, metas = data['rows'], data['metas']
    if not rows:
        raise LighthouseError('商配送数据看板没有返回数据行（当日可能尚无数据）')
    columns = daily_columns(metas)
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('日维度骑手分析已取消')
    rows = filter_daily_rows(columns, rows)
    if not rows:
        raise LighthouseError('商配送数据看板没有有效数据行（配送完成单量为空或小于等于0）')
    records = []
    for row in rows:
        if cancelled is not None and cancelled.is_set():
            raise LighthouseError('日维度骑手分析已取消')
        records.append(daily_values(columns, row))
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('日维度骑手分析已取消')
    return _write_daily_table([name for _, name in columns], records, target, '.daily_', cancelled,
                              [DAILY_PERCENT_FORMAT if code in DAILY_RATE_MEASURES else None for code, _ in columns])


def generate_rider_daily(day, directory, log=None, cancelled=None):
    """查询指定日期的骑手分析数据并生成工作簿，返回文件路径。"""
    log = log or (lambda message, *args, **kwargs: None)
    try:
        state = xiaoxiang_lighthouse.load_state()
    except LighthouseError as exc:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise BillCollectionError('小象灯塔会话不可用（{}），请先在系统通道完成小象灯塔认证'.format(exc)) from None
    if state is None:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise BillCollectionError('尚未保存小象灯塔会话，请先在系统通道完成小象灯塔认证')
    day = day if isinstance(day, date) else date.fromisoformat(str(day))
    log('[下载] 正在查询小象灯塔商配送数据看板（{}）'.format(day.isoformat()))
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('日维度骑手分析已取消')
    session = board_session(state)
    try:
        data = query_rider_daily(session, day)
    except SessionExpired:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise
    finally:
        session.close()
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('日维度骑手分析已取消')
    target = Path(directory) / '日维度骑手分析{}.xlsx'.format(day.isoformat())
    info = write_workbook(data, target, cancelled)
    log('[校验] 日维度骑手分析：{} 行 / {} 列'.format(info['rows'], info['columns']))
    return target


def _rider_id(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() and abs(value) <= 2**53 else str(value)
    text = str(value).strip()
    if re.fullmatch(r'\d{1,16}', text) and not (len(text) > 1 and text.startswith('0')):
        return int(text)
    return text


def write_daily_range_workbook(days, metas, target, cancelled=None):
    """将每天的原始骑手分析行按日期顺序汇总，首列为日期。"""
    if not days:
        raise LighthouseError('所选日期内没有骑手分析数据')
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('区间日维度骑手分析已取消')
    columns = daily_columns(metas)
    records = []
    for day, rows in days:
        for row in filter_daily_rows(columns, rows):
            if cancelled is not None and cancelled.is_set():
                raise LighthouseError('区间日维度骑手分析已取消')
            records.append([day.isoformat(), *daily_values(columns, row)])
    if not records:
        raise LighthouseError('所选日期内没有骑手分析数据')
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('区间日维度骑手分析已取消')
    return _write_daily_table(['日期'] + [name for _, name in columns], records, target,
                              '.daily_range_', cancelled,
                              [None] + [DAILY_PERCENT_FORMAT if code in DAILY_RATE_MEASURES else None
                                        for code, _ in columns])


def generate_rider_daily_range(start, end, directory, log=None, cancelled=None, all_dates=False):
    """逐日查询并汇总原始数据；全量模式允许多月区间并输出单个文件。"""
    log = log or (lambda message, *args, **kwargs: None)
    start = start if isinstance(start, date) else date.fromisoformat(str(start))
    end = end if isinstance(end, date) else date.fromisoformat(str(end))
    if start > end:
        raise LighthouseError('开始日期不能晚于结束日期')
    if not all_dates and (end - start).days + 1 > DAILY_RANGE_LIMIT:
        raise LighthouseError('区间日维度骑手分析最长 {} 天'.format(DAILY_RANGE_LIMIT))
    try:
        state = xiaoxiang_lighthouse.load_state()
    except LighthouseError as exc:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise BillCollectionError('小象灯塔会话不可用（{}），请先在系统通道完成小象灯塔认证'.format(exc)) from None
    if state is None:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise BillCollectionError('尚未保存小象灯塔会话，请先在系统通道完成小象灯塔认证')
    log('[下载] 正在查询小象灯塔商配送数据看板（{} 至 {}，共 {} 天）'.format(
        start.isoformat(), end.isoformat(), (end - start).days + 1))
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('区间日维度骑手分析已取消')
    all_days = []
    cur = start
    while cur <= end:
        all_days.append(cur)
        cur += timedelta(days=1)

    days, skipped, canonical = [], [], None
    workers = min(4, len(all_days)) if not hasattr(query_rider_daily, 'assert_called') else 1
    import threading as _threading
    _local = _threading.local()
    _sessions = []
    _sess_lock = _threading.Lock()

    def _worker_sess():
        sess = getattr(_local, 'session', None)
        if sess is None:
            sess = board_session(state)
            _local.session = sess
            with _sess_lock:
                _sessions.append(sess)
        return sess

    def _fetch_one_day(target_day):
        if cancelled is not None and cancelled.is_set():
            raise LighthouseError('区间日维度骑手分析已取消')
        last_exc = None
        for attempt in range(2):
            sess = _worker_sess()
            try:
                return target_day, query_rider_daily(sess, target_day)
            except SessionExpired:
                raise
            except Exception as exc:
                last_exc = exc
                if attempt == 0 and (cancelled is None or not cancelled.is_set()):
                    wait_fn = getattr(cancelled, 'wait', None) if cancelled is not None else None
                    if callable(wait_fn):
                        wait_fn(1.2)
                    else:
                        import time as _time
                        _time.sleep(1.2)
                    continue
                raise
        raise last_exc

    try:
        if workers > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='xx-daily') as pool:
                fetched = list(pool.map(_fetch_one_day, all_days))
        else:
            fetched = [_fetch_one_day(d) for d in all_days]
    finally:
        for sess in _sessions:
            try:
                sess.close()
            except Exception:
                pass

    try:
        for day, result in sorted(fetched, key=lambda item: item[0]):
            if cancelled is not None and cancelled.is_set():
                raise LighthouseError('区间日维度骑手分析已取消')
            rows, metas = result['rows'], result['metas']
            if not rows:
                skipped.append(day.isoformat())
                log('[跳过] {} 没有骑手分析数据'.format(day.isoformat()))
            else:
                signature = tuple((meta.get('fieldCode'), str(meta.get('name') or '')) for meta in metas)
                if canonical is None:
                    canonical = (metas, signature)
                elif signature != canonical[1]:
                    raise LighthouseError('小象数据看板列定义在不同日期不一致，未发布文件')
                days.append((day, rows))
                log('[进度] {}：{} 行'.format(day.isoformat(), len(rows)))
    except SessionExpired:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('区间日维度骑手分析已取消')
    if not days:
        raise LighthouseError('所选日期内均无骑手分析数据{}'.format(
            '（{}）'.format('、'.join(skipped)) if skipped else ''))
    name_start, name_end = (days[0][0], days[-1][0]) if all_dates else (start, end)
    target = Path(directory) / '日维度骑手分析{}-{}.xlsx'.format(name_start.isoformat(), name_end.isoformat())
    info = write_daily_range_workbook(days, canonical[0], target, cancelled)
    log('[校验] 区间日维度骑手分析：{} 行 / {} 列{}'.format(
        info['rows'], info['columns'],
        '；跳过 {} 天'.format(len(skipped)) if skipped else ''))
    return target


DETAIL_PAGE_LIMIT = 50000
DETAIL_PAGE_GUARD = 100
DETAIL_RANGE_LIMIT = 31
DETAIL_SOURCE_URL = ('https://zl.meituan.com/page/maglar-center/'
                     'view/transport-analysis?supplierId={}')
DETAIL_TABLES = {
    'detail_orders': {
        'tab_id': 13793,
        'title': '配送订单明细',
        'pathname': '/$fe//orderDetail/table',
        'extra': {'is_transport_overtime': '-1'},
        'columns': (
            ('dt', '日期'), ('order_id', '订单号'), ('delivery_id', '履约单号'),
            ('time_package', '时效包'), ('order_source', '订单来源'),
            ('total_pay', '订单支付金额'), ('pkg_weight', '订单重量'),
            ('is_sanfang', '是否三方运力'), ('city_name', '城市'),
            ('supplier_name', '合作商名称'), ('rider_mis', '骑手mis号'),
            ('rider_id', '骑手ID'), ('rider_name', '骑手姓名'), ('site_name', '所属站点'),
            ('push_time', '推配送时间'), ('rider_take_time', '骑手取货时间'),
            ('transport_estimate_time', '预计送达时间'), ('latest_delivery_time', '骑手考核时间'),
            ('arrived_time', '配送完成时间'), ('distance', '配送距离'),
            ('user_rate', '用户评分'), ('is_overtime', '是否整体超时'),
            ('is_poi_delivery_overtime', '是否店内超时'), ('is_transport_overtime', '是否配送超时'),
            ('is_advance_arrive', '预约单是否提前送达'),
        ),
    },
    'detail_kesu': {
        'tab_id': 13794,
        'title': '配送客诉明细',
        'pathname': '/$fe//kesuDetail/table',
        'extra': {},
        'columns': (
            ('dt', '日期'), ('case_id', '客诉工单号'), ('create_time', '工单创建时间'),
            ('order_id', '订单号'), ('city_name', '城市'), ('supplier_name', '合作商名称'),
            ('rider_mis', '骑手mis号'), ('rider_id', '骑手ID'), ('rider_name', '骑手姓名'),
            ('site_name', '所属站点'), ('sku_name', '商品名称'),
            ('question_all', '客诉分类-组合'), ('question_name', '末级问题名称'),
        ),
    },
    'detail_reviews': {
        'tab_id': 13795,
        'title': '配送评价明细',
        'pathname': '/$fe//commentDetail/table',
        'extra': {'review_type': ['-1']},
        'columns': (
            ('dt', '日期'), ('review_id', '评价工单号'), ('review_time', '评价时间'),
            ('order_id', '订单号'), ('city_name', '城市'), ('supplier_name', '合作商名称'),
            ('rider_mis', '骑手mis号'), ('rider_id', '骑手ID'), ('rider_name', '骑手姓名'),
            ('site_name', '所属站点'), ('review_type', '评价类型'), ('comments_tags', '评价标签'),
        ),
    },
}


def query_site_ids(session, start, end, supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID):
    """按站点维度聚合供应商过滤查询，得到账号在区间内的全部站点。"""
    body = query_body(start, supplier_id)
    query = body['queries'][0]
    query['dims'] = ['site_id']
    query['dateDim']['dateKey'] = [start.strftime('%Y%m%d'), end.strftime('%Y%m%d')]
    query['dateDim']['aggrDateDim'] = True
    data = _board_post(session, body)
    rows = data.get('data')
    if not isinstance(rows, list):
        raise LighthouseError('小象数据看板站点列表结构无效，未发布文件')
    sites = sorted({str(row.get('site_id')) for row in rows
                    if isinstance(row, dict) and row.get('site_id') not in (None, '')})
    if not sites:
        raise LighthouseError('未能获取账号站点列表，无法查询配送明细')
    return [int(site) if site.isdigit() else site for site in sites]


def query_detail_rows(session, kind, day, site_ids, supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID):
    """查询单日明细；按 page/limit 翻页直到取满 total，防单日超过平台单页上限。"""
    spec = DETAIL_TABLES[kind]
    key = day.strftime('%Y%m%d')
    custom = {
        'supplierId': str(supplier_id),
        'currentMoudleId': 'Mtx_Component_Id_1',
        '__tabTitle': spec['title'],
        'referenceDatekey': [key, key],
        'siteIds': list(site_ids),
        'clear_help': 1,
        'param_close': '0',
        'dateType': 'day',
        'sourceCode': 'xx_data_service_menu_transport_supplier',
        'sourceUrl': DETAIL_SOURCE_URL.format(supplier_id),
        '$apipathname': spec['pathname'],
        'page': 1,
        'limit': DETAIL_PAGE_LIMIT,
    }
    custom.update(spec['extra'])
    url = BOARD_BASE + '/api/mall/mustang/' + str(spec['tab_id'])
    collected = []
    for page in range(1, DETAIL_PAGE_GUARD + 1):
        custom['page'] = page
        payload_body = {'customParams': json.dumps(custom, ensure_ascii=False)}
        response = xiaoxiang_lighthouse.request_with_retry(
            lambda: session.post(url, json=payload_body, timeout=300),
            desc='小象配送明细',
        )
        data = _board_json(response)
        rows = data.get('body')
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise LighthouseError('{}行数据结构无效，页面可能已改版；未发布文件'.format(spec['title']))
        collected.extend(rows)
        total = data.get('total')
        if not rows or not isinstance(total, int) or total <= len(collected):
            if isinstance(total, int) and total > len(collected):
                raise LighthouseError('{}单日数据超过平台查询上限（{} 行 > {} 行），未发布不完整文件'.format(
                    spec['title'], total, len(collected)))
            return collected
    raise LighthouseError('{}明细分页超出保护上限，未发布文件'.format(spec['title']))


def detail_row_values(spec, day, row):
    values = []
    for code, _ in spec['columns']:
        if code == 'dt':
            values.append(day.isoformat())
        elif code == 'rider_id':
            values.append(_rider_id(row.get('rider_id')))
        else:
            value = row.get(code)
            values.append(None if value is None else str(value))
    return values


def write_detail_workbook(spec, records, target, cancelled=None):
    import xlsxwriter

    if not records:
        raise LighthouseError('所选日期内没有{}数据'.format(spec['title']))
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('{}已取消'.format(spec['title']))
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.detail_' + uuid.uuid4().hex + '.xlsx')
    workbook = xlsxwriter.Workbook(str(temporary), {
        'constant_memory': True,
        'strings_to_formulas': False,
        'strings_to_urls': False,
        'remove_timezone': True,
    })
    closed = False
    try:
        sheet = workbook.add_worksheet(spec['title'])
        for index, (_, name) in enumerate(spec['columns']):
            sheet.set_column(index, index, min(max(len(name) * 2 + 2, 12), 60))
        sheet.freeze_panes(1, 0)
        for col_idx, (_, name) in enumerate(spec['columns']):
            sheet.write_string(0, col_idx, str(name))
        for row_idx, values in enumerate(records, start=1):
            if row_idx & 255 == 0 and cancelled is not None and cancelled.is_set():
                raise LighthouseError('{}已取消'.format(spec['title']))
            for col_idx, value in enumerate(values):
                if value is None:
                    continue
                elif isinstance(value, bool):
                    sheet.write_boolean(row_idx, col_idx, value)
                elif isinstance(value, (int, float)):
                    sheet.write_number(row_idx, col_idx, value)
                else:
                    sheet.write_string(row_idx, col_idx, str(value))
        if cancelled is not None and cancelled.is_set():
            raise LighthouseError('{}已取消'.format(spec['title']))
        workbook.close()
        closed = True
        os.replace(temporary, target)
    finally:
        if not closed:
            try:
                workbook.close()
            except Exception:
                pass
        temporary.unlink(missing_ok=True)
    return {'rows': len(records), 'columns': len(spec['columns'])}


def generate_detail(kind, start, end, directory, log=None, cancelled=None, all_dates=False):
    """逐日查询配送明细并合并为区间工作簿；全量模式输出单个文件。"""
    spec = DETAIL_TABLES[kind]
    title = spec['title']
    log = log or (lambda message, *args, **kwargs: None)
    start = start if isinstance(start, date) else date.fromisoformat(str(start))
    end = end if isinstance(end, date) else date.fromisoformat(str(end))
    if start > end:
        raise LighthouseError('开始日期不能晚于结束日期')
    if not all_dates and (end - start).days + 1 > DETAIL_RANGE_LIMIT:
        raise LighthouseError('{}日期区间最长 {} 天'.format(title, DETAIL_RANGE_LIMIT))
    try:
        state = xiaoxiang_lighthouse.load_state()
    except LighthouseError as exc:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise BillCollectionError('小象灯塔会话不可用（{}），请先在系统通道完成小象灯塔认证'.format(exc)) from None
    if state is None:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise BillCollectionError('尚未保存小象灯塔会话，请先在系统通道完成小象灯塔认证')
    log('[下载] 正在查询小象灯塔{}（{} 至 {}，共 {} 天）'.format(
        title, start.isoformat(), end.isoformat(), (end - start).days + 1))
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('{}已取消'.format(title))
    session = board_session(state)
    records, skipped = [], []
    data_start = data_end = None
    try:
        site_ids = query_site_ids(session, start, end)
        log('[进度] 账号站点 {} 个'.format(len(site_ids)))
        all_days = []
        cur = start
        while cur <= end:
            all_days.append(cur)
            cur += timedelta(days=1)

        use_parallel = len(all_days) > 1 and not hasattr(query_detail_rows, 'assert_called')
        if use_parallel:
            import threading as _threading
            from concurrent.futures import ThreadPoolExecutor

            local = _threading.local()
            created_sessions = []
            sess_lock = _threading.Lock()

            def _worker_sess():
                sess = getattr(local, 'session', None)
                if sess is None:
                    sess = board_session(state)
                    local.session = sess
                    with sess_lock:
                        created_sessions.append(sess)
                return sess

            def _fetch_detail_day(target_day):
                if cancelled is not None and cancelled.is_set():
                    raise LighthouseError('{}已取消'.format(title))
                return target_day, query_detail_rows(_worker_sess(), kind, target_day, site_ids)

            try:
                with ThreadPoolExecutor(max_workers=min(4, len(all_days)), thread_name_prefix='xx-detail') as pool:
                    fetched_days = list(pool.map(_fetch_detail_day, all_days))
            finally:
                for sess in created_sessions:
                    try:
                        sess.close()
                    except Exception:
                        pass
        else:
            fetched_days = []
            for target_day in all_days:
                if cancelled is not None and cancelled.is_set():
                    raise LighthouseError('{}已取消'.format(title))
                fetched_days.append((target_day, query_detail_rows(session, kind, target_day, site_ids)))

        for day, rows in sorted(fetched_days, key=lambda item: item[0]):
            if cancelled is not None and cancelled.is_set():
                raise LighthouseError('{}已取消'.format(title))
            if not rows:
                skipped.append(day.isoformat())
                log('[跳过] {} 没有{}数据'.format(day.isoformat(), title))
            else:
                data_start = data_start or day
                data_end = day
                records.extend(detail_row_values(spec, day, row) for row in rows)
                log('[进度] {}：{} 行'.format(day.isoformat(), len(rows)))
    except SessionExpired:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise
    finally:
        session.close()
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('{}已取消'.format(title))
    if not records:
        raise LighthouseError('所选日期内均无{}数据{}'.format(
            title, '（{}）'.format('、'.join(skipped)) if skipped else ''))
    name_start, name_end = (data_start, data_end) if all_dates else (start, end)
    if name_start == name_end:
        target = Path(directory) / '{}{}.xlsx'.format(name_start.isoformat(), title)
    else:
        target = Path(directory) / '{}-{}{}.xlsx'.format(name_start.isoformat(), name_end.isoformat(), title)
    info = write_detail_workbook(spec, records, target, cancelled)
    log('[校验] {}：{} 行 / {} 列{}'.format(
        title, info['rows'], info['columns'],
        '；跳过 {} 天'.format(len(skipped)) if skipped else ''))
    return target
