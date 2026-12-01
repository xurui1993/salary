"""Read enabled Lanorange proxy (代领) cards for payroll unbound-list filtering.

Non-interactive: only reuses a saved Lanorange session. Any failure is reported
as a warning so payroll calculation continues without proxy filtering.
"""
import datetime as dt
import os
import threading
import zipfile
from pathlib import Path
from urllib.parse import urlencode

import pandas as pd

from parttime_source import ROOT

CACHE_ROOT = Path(ROOT) / 'backend' / '.local_downloads' / 'payroll_proxies'
LOCK = threading.RLock()
REQUIRED = {'城市名称', '代领月份', '流程状态', '启停用', '骑手身份证'}
STATUSES = {'审核通过', '审批中'}
EXPORT_PATH = 'info/riderSalaryReplace/export'
LIST_PATH = 'info/riderSalaryReplace/list'


def _months(start, end):
    first, last = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    values, cursor = [], first.replace(day=1)
    while cursor <= last:
        values.append(cursor.strftime('%Y-%m'))
        cursor = (cursor.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    return values


def _city_key(value):
    value = str(value or '').strip()
    return value[:-1] if value.endswith('市') else value


def _cache_path(month):
    return CACHE_ROOT / month / '薪资代领.xlsx'


def _fresh(path):
    try:
        return path.is_file() and dt.date.fromtimestamp(path.stat().st_mtime) == dt.date.today()
    except OSError:
        return False


def _export(session, params, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix('.download.part')
    try:
        from binding_source_auth import SOURCES
        url = 'https://' + SOURCES['lanorange']['host'] + '/prod-api/' + EXPORT_PATH
        data = urlencode(params, doseq=True)
        if data:
            data += '&'
        with session.post(url, data=data, stream=True, timeout=(10, 60), allow_redirects=False,
                          headers={'Content-Type': 'application/x-www-form-urlencoded',
                                   'Accept': 'application/json, text/plain, */*'}) as response:
            if response.status_code != 200:
                raise RuntimeError('蓝橙导出接口返回 HTTP %s' % response.status_code)
            size = 0
            with temporary.open('wb') as stream:
                for chunk in response.iter_content(256 * 1024):
                    size += len(chunk)
                    if size > 200 * 1024 * 1024:
                        raise RuntimeError('蓝橙代领导出文件超出限制')
                    stream.write(chunk)
        if not zipfile.is_zipfile(temporary):
            raise RuntimeError('蓝橙代领导出文件不完整')
        os.replace(temporary, output)
        return output
    finally:
        temporary.unlink(missing_ok=True)


def _cards(path, month, city, total=None):
    frame = pd.read_excel(path, dtype=object)
    if not REQUIRED.issubset(set(map(str, frame.columns))):
        raise RuntimeError('蓝橙代领文件缺少必要字段')
    if total is not None and len(frame) != total:
        raise RuntimeError('蓝橙代领导出行数与查询总数不一致')
    frame = frame.fillna('').copy()
    frame.columns = frame.columns.map(lambda value: str(value).strip())
    for column in REQUIRED:
        frame[column] = frame[column].astype(str).str.strip()
    if not frame['代领月份'].str[:7].eq(month).all():
        raise RuntimeError('蓝橙代领导出包含非目标月份资料')
    frame = frame.loc[frame['城市名称'].map(_city_key).eq(_city_key(city))
                      & frame['流程状态'].isin(STATUSES) & frame['启停用'].eq('启用')]
    return {value.upper() for value in frame['骑手身份证'] if value}


def _fetch_month(month, city):
    from binding_source_auth import client, identity
    from binding_sources_http import query
    session = client('lanorange')
    try:
        identity('lanorange', session)
        params = {'replaceMonth': month, 'pageNum': 1, 'pageSize': 10}
        before = query(session, 'lanorange', LIST_PATH, params)
        total = before.get('total')
        if type(total) is not int or total < 0:
            raise RuntimeError('蓝橙代领查询总数无效')
        path = _cache_path(month)
        _export(session, params, path)
        return _cards(path, month, city, total)
    finally:
        session.close()


def _load_month(month, city):
    path = _cache_path(month)
    with LOCK:
        if _fresh(path):
            try:
                return _cards(path, month, city)
            except Exception:
                pass
        return _fetch_month(month, city)


def proxy_cards(city, start, end):
    """Return enabled proxy identity cards by month for one city."""
    requested = _months(start, end)
    data = {'city': city, 'requested': requested, 'loaded': [], 'months': {}}
    warnings = []
    for month in requested:
        try:
            data['months'][month] = _load_month(month, city)
            data['loaded'].append(month)
        except Exception as error:
            message = '蓝橙未登录或登录已失效' if type(error).__name__ == 'SourceAuthenticationRequired' else ' '.join(str(error).split())[:120]
            warnings.append('%s 代领数据未读取（%s），该月未剔除代领骑手' % (month, message or '读取失败'))
    return data, warnings