"""小象灯塔平台活动：站点维度/人维度导出。

平台导出按钮带 mtgsig 防爬签名，只能由页面 JS 生成，因此触发环节走
无头浏览器（复用已保存的灯塔登录态）；导出结果是「下载」类通知，
按通知标题轮询最新一条，取 S3 直链下载后按日维度样式重建工作簿。
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import re
import time
import uuid

import requests
from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.utils import get_column_letter

import xiaoxiang_lighthouse
from excel_styles import prepared_write_only_rows, style_applier
from fengshen_bill import column_width, display_width
from xiaoxiang_board import (DAILY_CENTER, DAILY_FONT, DAILY_HEADER_FILL, _cell,
                             _numeric_identifier)
from xiaoxiang_lighthouse import LighthouseError, SessionExpired

BEIJING = timezone(timedelta(hours=8), 'Asia/Shanghai')
ACTIVITY_PAGE = '/evaluation/platformActivities.html'
ACTIVITY_TAB = '活动进度详情'
NOTICE_POLL_TIMEOUT = 240
NOTICE_POLL_INTERVAL = 3
TRIGGER_TIMEOUT = 90
HEADER_SCAN_GUARD = 3
ROW_GUARD = 300000

SITE_DATASET = 'xiaoxiang_activity_site'
PERSON_DATASET = 'xiaoxiang_activity_person'

_TARGETS = {
    SITE_DATASET: {
        'button': '下载站点维度详情',
        'endpoint': 'download/act/signup/site',
        'notice_title': '骑手活动-站维度数据',
        'file_prefix': '平台活动站维度',
        'sheet_title': '骑手活动-站维度数据',
        'id_columns': frozenset({'活动ID', '站点ID', '商ID'}),
        'number_columns': frozenset({
            '站已报名人数', '活动已报名人数', '限制报名人数',
            '站预估奖励金额（元）', '站-推荐人奖励（元）', '站-被推荐人奖励（元）',
            '站-推荐人总数', '站-被推荐人数（本站）',
        }),
        'required': ('活动ID', '活动名称', '站点名称', '站点ID'),
    },
    PERSON_DATASET: {
        'button': '下载人维度详情',
        'endpoint': 'download/act/signup/batch',
        'notice_title': '活动报名记录下载',
        'file_prefix': '平台活动人维度',
        'sheet_title': '活动报名骑手名单',
        'id_columns': frozenset({
            '活动ID', '站点ID', '城市ID', '商ID', '骑手ID',
            '被推荐人/推荐人ID', '被推荐人/推荐人所在站ID',
        }),
        'number_columns': frozenset({
            '站点已报名人数', '活动已报名人数', '限制报名人数',
            '站点预估奖励金额（元）', '站-推荐人奖励（元）', '站-被推荐人奖励（元）',
            '站-推荐人总数', '站-被推荐人数（本站）', '预估奖励金额（元/人）',
            '活动内有效完单量', '1期-奖励（元）', '2期-奖励（元）', '3期-奖励（元）',
        }),
        'required': ('活动ID', '活动名称', '骑手ID', '骑手Mis'),
    },
}


def _check(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('平台活动已取消')


def _session_state():
    try:
        state = xiaoxiang_lighthouse.load_state()
    except LighthouseError as exc:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise LighthouseError('小象灯塔会话不可用（{}），请先在系统通道完成小象灯塔认证'.format(exc)) from None
    if state is None:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise LighthouseError('尚未保存小象灯塔会话，请先在系统通道完成小象灯塔认证')
    return state


def _wait_text(page, text, cancelled, timeout=TRIGGER_TIMEOUT, where='页面元素'):
    deadline = time.monotonic() + timeout
    script = ("t => [...document.querySelectorAll('*')]"
              ".some(e => e.children.length === 0 && e.textContent.trim() === t)")
    while time.monotonic() < deadline:
        _check(cancelled)
        if page.evaluate(script, text):
            return
        page.wait_for_timeout(500)
    raise LighthouseError('平台活动{}未加载（{}），页面可能已改版'.format(where, text))


def _click_text(page, text, cancelled):
    _wait_text(page, text, cancelled)
    _check(cancelled)
    clicked = page.evaluate(
        """t => {
            const els = [...document.querySelectorAll('*')]
                .filter(e => e.children.length === 0 && e.textContent.trim() === t);
            if (!els.length) return false;
            const el = els[els.length - 1];
            (el.closest('button,a,li,div') || el).click();
            return true;
        }""", text)
    if not clicked:
        raise LighthouseError('平台活动页面未找到按钮：{}'.format(text))


def _trigger_export(kind, state, log, cancelled):
    from playwright.sync_api import sync_playwright
    from auth_browser_runtime import launch_auth_browser
    spec = _TARGETS[kind]
    log('[下载] 正在触发平台活动导出（{}）'.format(spec['file_prefix']))
    with sync_playwright() as pw:
        browser = launch_auth_browser(pw, headless=True)
        try:
            context = browser.new_context(storage_state=state, viewport={'width': 1500, 'height': 950},
                                          locale='zh-CN')
            page = context.new_page()
            try:
                page.goto(xiaoxiang_lighthouse.BASE + ACTIVITY_PAGE,
                          wait_until='domcontentloaded', timeout=60000)
                if 'passport.meituan.com' in page.url:
                    raise SessionExpired('小象灯塔登录已失效，请重新登录')
                page.wait_for_timeout(4000)
                _click_text(page, ACTIVITY_TAB, cancelled)
                page.wait_for_timeout(2000)
                _wait_text(page, spec['button'], cancelled, where='下载按钮')
            except SessionExpired:
                raise
            except LighthouseError:
                raise
            except Exception as exc:
                if 'passport.meituan.com' in page.url:
                    raise SessionExpired('小象灯塔登录已失效，请重新登录') from None
                raise LighthouseError('平台活动页面操作失败（{}），请稍后重试'.format(
                    type(exc).__name__)) from None
            outcome = {}

            def on_response(response):
                if spec['endpoint'] in response.url:
                    try:
                        outcome['body'] = response.json()
                    except ValueError:
                        outcome['body'] = None
                    outcome['status'] = response.status

            page.on('response', on_response)
            _click_text(page, spec['button'], cancelled)
            deadline = time.monotonic() + TRIGGER_TIMEOUT
            while time.monotonic() < deadline and 'body' not in outcome:
                _check(cancelled)
                page.wait_for_timeout(500)
            if 'passport.meituan.com' in page.url:
                raise SessionExpired('小象灯塔登录已失效，请重新登录')
            if 'body' not in outcome:
                raise LighthouseError('平台活动导出请求未发送成功，请稍后重试')
            body = outcome['body'] or {}
            if isinstance(body, dict) and body.get('code') not in (0, None):
                detail = (body.get('error') or {}).get('msg') or body.get('message') or body.get('code')
                raise LighthouseError('平台活动导出失败：{}'.format(detail))
        finally:
            browser.close()


def _pick_notice(records, title, since_ms):
    matched = [record for record in records
               if isinstance(record, dict)
               and str(record.get('title') or '').strip() == title
               and isinstance(record.get('fileUrl'), str) and record.get('fileUrl')
               and isinstance(record.get('publishTime'), (int, float))
               and record.get('publishTime') >= since_ms - 5000]
    if not matched:
        return None
    return max(matched, key=lambda record: (record.get('publishTime'), record.get('id') or 0))


def _wait_notice(session, title, since_ms, log, cancelled):
    deadline = time.monotonic() + NOTICE_POLL_TIMEOUT
    while time.monotonic() < deadline:
        _check(cancelled)
        data = xiaoxiang_lighthouse._post(
            session, xiaoxiang_lighthouse.LIST_PATH,
            {'supplierId': xiaoxiang_lighthouse.SUPPLIER_ID,
             'paging': {'offset': 0, 'limit': 20}},
            cancelled=cancelled)
        record = _pick_notice(data.get('noticeRecordList') or [], title, since_ms)
        if record is not None:
            log('[进度] 已生成导出通知：{}（{}）'.format(title, record.get('id')))
            return record
        if cancelled is not None:
            cancelled.wait(NOTICE_POLL_INTERVAL)
        else:
            time.sleep(NOTICE_POLL_INTERVAL)
    raise LighthouseError('平台活动导出通知生成超时（{}），请稍后重试'.format(title))


def _download_source(url, target, cancelled=None):
    target = Path(target)
    xiaoxiang_lighthouse.download_with_retry(
        url, target, desc='平台活动导出文件下载', cancelled=cancelled,
    )
    return target


def _read_source(path, spec):
    raw_rows = None
    try:
        from python_calamine import CalamineWorkbook
        wb = CalamineWorkbook.from_path(str(path))
        if wb.sheet_names:
            raw_rows = wb.get_sheet_by_index(0).to_python()
    except Exception:
        raw_rows = None

    if raw_rows is not None:
        header, header_index = None, -1
        for index in range(min(HEADER_SCAN_GUARD, len(raw_rows))):
            values = [str(value).strip() if value is not None else '' for value in raw_rows[index]]
            if '活动ID' in values and all(name in values for name in spec['required']):
                header, header_index = values, index
                break
        if header is None:
            raise LighthouseError('平台活动导出文件缺少关键列（{}）'.format('、'.join(spec['required'])))
        while header and not header[-1]:
            header.pop()
        n_cols = len(header)
        rows = []
        for row in raw_rows[header_index + 1:]:
            if len(rows) >= ROW_GUARD:
                raise LighthouseError('平台活动导出文件行数超出保护上限，未发布文件')
            if not any(value not in (None, '') for value in row):
                continue
            rows.append(list(row[:n_cols]))
        return header, rows

    book = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = book[book.sheetnames[0]]
        sheet.reset_dimensions()
        iterator = sheet.iter_rows(values_only=True)
        header, header_index = None, -1
        for index in range(HEADER_SCAN_GUARD):
            row = next(iterator, None)
            if row is None:
                break
            values = [str(value).strip() if value is not None else '' for value in row]
            if '活动ID' in values and all(name in values for name in spec['required']):
                header, header_index = values, index
                break
        if header is None:
            raise LighthouseError('平台活动导出文件缺少关键列（{}）'.format('、'.join(spec['required'])))
        while header and not header[-1]:
            header.pop()
        rows = []
        for row in iterator:
            if len(rows) >= ROW_GUARD:
                raise LighthouseError('平台活动导出文件行数超出保护上限，未发布文件')
            if not any(value not in (None, '') for value in row):
                continue
            rows.append(list(row[:len(header)]))
        return header, rows
    finally:
        book.close()


_DECIMAL_ID = re.compile(r'-?\d{1,15}\.0+')


def _id_value(value):
    """编号统一转整数；文本形式的 11460.0 也还原，前导零编号保持文本。"""
    if isinstance(value, str):
        text = value.strip()
        if _DECIMAL_ID.fullmatch(text) and not (len(text.split('.')[0]) > 1 and text.startswith('0')):
            return int(text.split('.')[0])
        return _numeric_identifier(value)
    return _numeric_identifier(value)


def _value(header, spec, value):
    if value is None:
        return None
    if header in spec['id_columns']:
        return _id_value(value)
    if header in spec['number_columns']:
        if isinstance(value, str) and not value.strip():
            return None
        return _cell(value)
    if isinstance(value, str):
        return value.strip()
    return value


def _write_workbook(header, records, target, sheet_title, cancelled):
    import xlsxwriter

    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.activity_' + uuid.uuid4().hex + '.xlsx')
    widths = [display_width(name) for name in header]
    for values in records[:2000]:
        for index, value in enumerate(values):
            widths[index] = max(widths[index], display_width(value))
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
        cell_fmt = workbook.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter',
        })
        for index, width in enumerate(widths):
            sheet.set_column(index, index, column_width(width))
        for col_idx, name in enumerate(header):
            sheet.write_string(0, col_idx, str(name), hdr_fmt)
        for row_idx, values in enumerate(records, start=1):
            if row_idx & 255 == 0:
                _check(cancelled)
            for col_idx, value in enumerate(values):
                if value is None:
                    sheet.write_blank(row_idx, col_idx, None, cell_fmt)
                elif isinstance(value, bool):
                    sheet.write_boolean(row_idx, col_idx, value, cell_fmt)
                elif isinstance(value, (int, float)):
                    sheet.write_number(row_idx, col_idx, value, cell_fmt)
                else:
                    sheet.write_string(row_idx, col_idx, str(value), cell_fmt)
        _check(cancelled)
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


def _output_name(spec, published):
    moment = datetime.fromtimestamp(published / 1000, BEIJING) if isinstance(published, (int, float)) \
        else datetime.now(BEIJING)
    return '{}_{}.xlsx'.format(spec['file_prefix'], moment.strftime('%Y%m%d-%H%M'))


def generate_activity_export(kind, directory, log=None, cancelled=None):
    """触发平台活动导出，下载通知附件并按日维度样式重建工作簿。"""
    spec = _TARGETS[kind]
    log = log or (lambda message, *args, **kwargs: None)
    state = _session_state()
    _check(cancelled)
    started = time.time() * 1000
    _trigger_export(kind, state, log, cancelled)
    _check(cancelled)
    session = xiaoxiang_lighthouse.session_from_state(state)
    try:
        record = _wait_notice(session, spec['notice_title'], started, log, cancelled)
    except SessionExpired:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise
    finally:
        session.close()
    _check(cancelled)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    source = directory / ('.activity_source_' + uuid.uuid4().hex + '.xlsx')
    try:
        _download_source(record['fileUrl'], source, cancelled=cancelled)
        _check(cancelled)
        header, rows = _read_source(source, spec)
        if not rows:
            raise LighthouseError('平台活动导出文件没有数据行（可能尚无活动）')
        _check(cancelled)
        records = []
        for row in rows:
            _check(cancelled)
            records.append([_value(name, spec, row[index] if index < len(row) else None)
                            for index, name in enumerate(header)])
        target = directory / _output_name(spec, record.get('publishTime'))
        info = _write_workbook(header, records, target, spec['sheet_title'], cancelled)
    finally:
        source.unlink(missing_ok=True)
    log('[校验] {}：{} 行 / {} 列'.format(spec['file_prefix'], info['rows'], info['columns']))
    return target