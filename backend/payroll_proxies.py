"""Read enabled New Lanorange proxy (佣金代领) cards for payroll unbound-list filtering.

Non-interactive: only reuses a saved New Lanorange (lanorange_mdr) session.
Any failure is reported as a warning so payroll calculation continues without proxy filtering.
"""
import datetime as dt
import threading
from pathlib import Path

import pandas as pd

from parttime_source import ROOT

CACHE_ROOT = Path(ROOT) / 'backend' / '.local_downloads' / 'payroll_proxies'
LOCK = threading.RLock()
REQUIRED = {'城市名称', '代领月份', '流程状态', '启停用', '骑手身份证号'}
STATUSES = {'审批通过', '审批中'}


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
    return CACHE_ROOT / month / '佣金代领.xlsx'


def _fresh(path):
    try:
        return path.is_file() and dt.date.fromtimestamp(path.stat().st_mtime) == dt.date.today()
    except OSError:
        return False


def _cards_and_rids(path, month, city, total=None):
    frame = pd.read_excel(path, dtype=object)
    frame.columns = frame.columns.map(lambda value: str(value).strip())
    if not REQUIRED.issubset(set(frame.columns)):
        raise RuntimeError('新蓝橙佣金代领文件缺少必要字段')
    if total is not None and len(frame) != total:
        raise RuntimeError('新蓝橙佣金代领导出行数与查询总数不一致')
    frame = frame.fillna('').copy()
    for column in REQUIRED:
        frame[column] = frame[column].astype(str).str.strip()
    if len(frame) > 0 and not frame['代领月份'].str[:7].eq(month).all():
        raise RuntimeError('新蓝橙佣金代领导出包含非目标月份资料')
    frame = frame.loc[frame['城市名称'].map(_city_key).eq(_city_key(city))
                      & frame['流程状态'].isin(STATUSES) & frame['启停用'].eq('启用')]
    cards = {value.upper() for value in frame['骑手身份证号'] if value}
    rids = set()
    rid_col = next((col for col in ('骑手ID', '风神骑手ID', '员工ID') if col in frame.columns), None)
    if rid_col:
        for val in frame[rid_col]:
            cleaned = str(val or '').strip().strip("'\"").upper()
            if cleaned.endswith('.0'):
                cleaned = cleaned[:-2]
            if cleaned:
                rids.add(cleaned)
    return cards, rids


def _cards(path, month, city, total=None):
    cards, _rids = _cards_and_rids(path, month, city, total)
    return cards


def _fetch_month(month, city):
    from binding_source_auth import client, identity
    from lanorange_mdr_download import _json as mdr_json, _export as mdr_export, _extract_total as mdr_total
    session = client('lanorange_mdr')
    try:
        identity('lanorange_mdr', session)
        params = [('proxyMonth', month)]
        before = mdr_json(session, '/admin/rider/commission-proxy/page',
                          params + [('pageNum', '1'), ('pageSize', '10')], lambda *_args: None)
        total = mdr_total(before)
        if type(total) is not int or total < 0:
            raise RuntimeError('新蓝橙佣金代领查询总数无效')
        path = _cache_path(month)
        path.parent.mkdir(parents=True, exist_ok=True)
        mdr_export(session, '/admin/rider/commission-proxy/export', params, path, threading.Event())
        return _cards_and_rids(path, month, city, total)
    finally:
        session.close()


def _load_month(month, city):
    path = _cache_path(month)
    with LOCK:
        if _fresh(path):
            try:
                return _cards_and_rids(path, month, city)
            except Exception:
                pass
        return _fetch_month(month, city)


def proxy_cards(city, start, end):
    """Return enabled proxy identity cards and rider IDs by month for one city."""
    requested = _months(start, end)
    data = {'city': city, 'requested': requested, 'loaded': [], 'months': {}, 'rider_ids': {}}
    warnings = []
    for month in requested:
        try:
            loaded = _load_month(month, city)
            if isinstance(loaded, tuple) and len(loaded) == 2:
                cards, rids = loaded
            else:
                cards, rids = loaded, set()
            data['months'][month] = cards
            data['rider_ids'][month] = rids
            data['loaded'].append(month)
        except Exception as error:
            message = '新蓝橙未登录或登录已失效' if type(error).__name__ == 'SourceAuthenticationRequired' else ' '.join(str(error).split())[:120]
            warnings.append('%s 代领数据未读取（%s），该月未剔除代领骑手' % (month, message or '读取失败'))
    return data, warnings
