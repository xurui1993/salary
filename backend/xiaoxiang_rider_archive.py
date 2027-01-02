"""小象灯塔骑手档案快照导出（maicaipeisong.meituan.com /riders 界面无导出按钮）。

在职列表接口返回打码手机号/身份证，明文由 sens/query 按 sensRiderIds 批量获取（上限 50 人/批）。
近 60 天已离职骑手从 rider/resign/list 拉取去重后，经 apply/query 精确匹配 applyId，
再由 sens/query(applyId) 获取明文手机号与身份证号（拿不到明文时留空，不写打码值）。
手机号与身份证只写入成品工作簿；日志与异常信息不得包含明文。
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import os
import re
import tempfile
import threading
import time
import uuid

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.utils import get_column_letter
import requests

import xiaoxiang_lighthouse
from excel_styles import prepared_write_only_rows, style_applier
from fengshen_auth import dpapi
from fengshen_bill import BillCollectionError, column_width, display_width
from xiaoxiang_board import DAILY_CENTER, DAILY_FONT, DAILY_HEADER_FILL
from xiaoxiang_lighthouse import LighthouseError, SessionExpired

BEIJING = timezone(timedelta(hours=8), 'Asia/Shanghai')
LIST_PATH = '/api/s/peisong/query/rider/list'
RESIGN_LIST_PATH = '/api/s/peisong/rider/resign/list'
APPLY_QUERY_PATH = '/api/s/peisong/apply/query'
SENS_PATH = '/api/s/peisong/rider/sens/query'
ATTR_PATH = '/api/s/peisong/supplier/rider/attr/list/query'
DEPT_LIST_PATH = '/api/s/peisong/supplier/dept/list'
LIST_PAGE_LIMIT = 200
LIST_FULL_LIMIT = 5000
LIST_PAGE_GUARD = 50
SENS_BATCH_LIMIT = 50
ACTIVE_SENS_WORKERS = 6
RESIGN_LOOKBACK_DAYS = 90
RESIGN_STATUS_RESIGNED = 100
RESIGN_SENS_WORKERS = 14
RESIGN_CACHE_ENTROPY = b'aegis-xiaoxiang-resigned-sens-v1'
RESIGN_CACHE_TTL_DAYS = 180
RESIGN_CACHE_LIMIT = 4 * 1024 * 1024
_CACHE_LOCK = threading.Lock()
_MIS_COOKIE = 'moa_token'
_MIS_FIELD = re.compile(r'"mis"\s*:\s*"([^"]+)"')

ATTR_NAMES = {0: '全职', 10: '时段兼职', 20: '普通全天兼职', 30: '高价兼职'}
DUTY_NAMES = {1: '在职', 100: '已离职'}
GENDER_NAMES = {1: '男', 2: '女'}
# 按参考样表 28 列 + 末尾新增「在职状态」「离职时间」共 30 列；身份证号/手机号/配送模式/时间列保留文本。
COLUMNS = (
    ('work_site_name', '所属站点'), ('id', '骑手ID'), ('name', '姓名'),
    ('identity_id', '身份证号'), ('mobile', '手机号'), ('gender', '性别'),
    ('attr_name', '人员属性'), ('employee_time', '开始服务时间'), ('entry_time', '入职时间'),
    ('health_expired_date', '健康证到期日'), ('zombie_days', '连续未卸单天数'),
    ('yt_types', '配送模式'), ('experienced', '是否有经验'), ('rc_level', '骑手等级'),
    ('new_old_rider_tag', '新老骑手标签'), ('can_work', '是否可接单'),
    ('work_status_app', 'App工作状态'), ('qr_dispatch_status', '调度状态'),
    ('trans_site_status', '转站状态'), ('trans_site_target', '转站目标'),
    ('wallet_id', '钱袋宝ID'), ('wallet_status', '钱袋宝状态'),
    ('wallet_bind_card_status', '发薪卡状态'), ('fire_eye', '火眼状态'),
    ('leader_label', '组长标签'), ('uid', 'UID'),
    ('ctime', '资料创建时间'), ('utime', '资料更新时间'),
    ('duty_name', '在职状态'), ('resignation_time', '离职时间'),
)
ARCHIVE_TEXT_CODES = frozenset({
    'work_site_name', 'name', 'identity_id', 'mobile', 'gender', 'attr_name',
    'employee_time', 'entry_time', 'health_expired_date', 'yt_types', 'ctime', 'utime',
    'duty_name', 'resignation_time',
})


def operator_mis(state):
    """当前登录人 mis 保存在 moa_token cookie 的 base64 JSON 体里，接口 operator 必填。"""
    import base64
    for cookie in xiaoxiang_lighthouse.scoped_state(state or {})['cookies']:
        if cookie.get('name') != _MIS_COOKIE:
            continue
        value = cookie.get('value') or ''
        match = _MIS_FIELD.search(value)
        if not match:
            try:
                decoded = base64.urlsafe_b64decode(value + '=' * (-len(value) % 4)).decode('utf-8', 'ignore')
            except Exception:
                decoded = ''
            match = _MIS_FIELD.search(decoded)
        if match:
            return match.group(1)
    raise LighthouseError('无法识别小象灯塔当前登录账号，请重新认证')


def _api_post(session, path, payload, title, cancelled=None):
    response = xiaoxiang_lighthouse.request_with_retry(
        lambda: session.post(xiaoxiang_lighthouse.BASE + path, json=payload, timeout=120),
        desc='小象灯塔骑手',
        cancelled=cancelled,
    )
    if response.status_code in (401, 403):
        raise SessionExpired('小象灯塔登录已失效，请重新登录')
    if response.status_code != 200:
        raise LighthouseError('小象灯塔骑手接口返回 HTTP {}'.format(response.status_code))
    if 'passport.meituan.com' in str(getattr(response, 'url', '') or '') \
            or 'text/html' in str(response.headers.get('content-type') or ''):
        raise SessionExpired('小象灯塔登录已失效，请重新登录')
    try:
        body = response.json()
    except ValueError:
        raise LighthouseError('{}接口返回内容不是 JSON，页面可能已改版'.format(title)) from None
    code = body.get('code')
    if code == 5:
        raise SessionExpired('小象灯塔登录已失效，请重新登录')
    if code != 0:
        raise LighthouseError('{}接口错误：{}'.format(title, body.get('msg') or code))
    return body.get('data') or {}


def _list_body(offset, supplier_id, operator, need_pagination=False, limit=LIST_FULL_LIMIT, site_ids=None):
    body = {'role': None, 'attr': None, 'dutyStatus': None, 'riderId': None, 'name': None,
            'mobile': None, 'qrDispatchStatus': None, 'needBindSites': True,
            'walletStatus': None, 'walletBindCardStatus': None,
            'needImg': False, 'needImageInfo': True,
            'paging': {'needPagination': need_pagination, 'offset': offset, 'limit': limit},
            'supplierId': str(supplier_id), 'checkSupplierAccess': True, 'operator': operator}
    if site_ids is not None:
        body['siteIds'] = list(site_ids)
    return body


def _dedupe_by_id(rows):
    seen = {}
    ordered = []
    for row in rows:
        rid = row.get('id')
        if isinstance(rid, int):
            if rid in seen:
                continue
            seen[rid] = True
        ordered.append(row)
    return ordered


def _query_supplier_site_ids(session, supplier_id, operator):
    try:
        data = _api_post(session, DEPT_LIST_PATH, {
            'supplierId': str(supplier_id), 'checkSupplierAccess': True, 'operator': operator,
        }, '站点列表')
    except SessionExpired:
        raise
    except LighthouseError:
        return []
    if not isinstance(data, list):
        return []
    site_ids = []
    seen = set()
    for item in data:
        if isinstance(item, dict) and isinstance(item.get('siteId'), int) and item['siteId'] not in seen:
            seen.add(item['siteId'])
            site_ids.append(item['siteId'])
    return site_ids


def query_rider_rows(session, supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID, operator=None):
    """全量在职骑手列表：默认无分页一次拉全量，按 id 去重并校验唯一人数等于 total，防止分页漂移漏人。"""
    operator = operator or ''
    data = _api_post(
        session, LIST_PATH,
        _list_body(0, supplier_id, operator, need_pagination=False, limit=LIST_FULL_LIMIT),
        '骑手列表',
    )
    page = data.get('list')
    if not isinstance(page, list) or not all(isinstance(row, dict) for row in page):
        raise LighthouseError('骑手列表数据结构无效，页面可能已改版；未发布文件')
    total = data.get('total')
    deduped = _dedupe_by_id(page)
    if not isinstance(total, int) or len(deduped) >= total:
        return deduped

    # 若单次无分页被服务端截断，先续拉分页
    rows = list(page)
    offset = len(page)
    for _ in range(LIST_PAGE_GUARD):
        next_data = _api_post(
            session, LIST_PATH,
            _list_body(offset, supplier_id, operator, need_pagination=True, limit=LIST_PAGE_LIMIT),
            '骑手列表',
        )
        next_page = next_data.get('list')
        if not isinstance(next_page, list) or not all(isinstance(row, dict) for row in next_page):
            raise LighthouseError('骑手列表数据结构无效，页面可能已改版；未发布文件')
        if isinstance(next_data.get('total'), int):
            total = next_data['total']
        rows.extend(next_page)
        deduped = _dedupe_by_id(rows)
        if len(deduped) >= total:
            return deduped
        if not next_page or len(rows) >= total:
            break
        offset += len(next_page)
    else:
        raise LighthouseError('骑手列表分页超出保护上限，未发布文件')

    # 若分页后因排序漂移仍有重复导致唯一数不足 total，按站点分批无分页补齐
    if len(deduped) < total:
        site_ids = _query_supplier_site_ids(session, supplier_id, operator)
        if site_ids:
            by_site_rows = list(deduped)
            for sid in site_ids:
                s_data = _api_post(
                    session, LIST_PATH,
                    _list_body(0, supplier_id, operator, need_pagination=False, limit=LIST_FULL_LIMIT, site_ids=[sid]),
                    '骑手列表',
                )
                s_page = s_data.get('list')
                if isinstance(s_page, list):
                    by_site_rows.extend(r for r in s_page if isinstance(r, dict))
            deduped = _dedupe_by_id(by_site_rows)

    if len(deduped) < total:
        raise LighthouseError('骑手列表获取不完整（唯一 {} / {} 人），未发布文件'.format(len(deduped), total))
    return deduped


def _clone_session(session, referer=None):
    """若为真实 requests.Session 则克隆独立实例用于并发线程；若为测试 Mock 则原样复用且不额外关闭。"""
    if not isinstance(session, requests.Session):
        return session, False
    cloned = requests.Session()
    cloned.headers.update(session.headers)
    if referer:
        cloned.headers['Referer'] = referer
    for cookie in session.cookies:
        cloned.cookies.set(cookie.name, cookie.value, domain=cookie.domain, path=cookie.path)
    return cloned, True


def query_sens_infos(session, rider_ids, supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID,
                     operator=None, cancelled=None):
    """批量明文手机号与身份证号；平台单批上限 50 人，真实会话多批自动并发。"""
    operator = operator or ''
    batches = [rider_ids[start:start + SENS_BATCH_LIMIT]
               for start in range(0, len(rider_ids), SENS_BATCH_LIMIT)]
    if not batches:
        return {}

    def _fetch_batch(sess, batch):
        if cancelled is not None and cancelled.is_set():
            raise LighthouseError('骑手档案已取消')
        payload = {'sensRiderIds': batch, 'registerId': None, 'needMobile': True, 'needIdentityId': True,
                   'supplierId': str(supplier_id), 'checkSupplierAccess': True, 'operator': operator}
        data = _api_post(sess, SENS_PATH, payload, '骑手联系方式')
        infos = data.get('riderSensInfos')
        if not isinstance(infos, list):
            raise LighthouseError('骑手联系方式数据结构无效，页面可能已改版；未发布文件')
        return infos

    result = {}
    if len(batches) == 1 or not isinstance(session, requests.Session):
        for batch in batches:
            for info in _fetch_batch(session, batch):
                if isinstance(info, dict) and isinstance(info.get('id'), int):
                    result[info['id']] = info
        return result

    local = threading.local()
    created = []
    lock = threading.Lock()

    def _worker_sess():
        sess = getattr(local, 'session', None)
        if sess is None:
            sess, _ = _clone_session(session)
            local.session = sess
            with lock:
                created.append(sess)
        return sess

    workers = max(1, min(ACTIVE_SENS_WORKERS, len(batches)))
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_fetch_batch, _worker_sess(), batch) for batch in batches]
            for fut in as_completed(futures):
                for info in fut.result():
                    if isinstance(info, dict) and isinstance(info.get('id'), int):
                        result[info['id']] = info
    finally:
        for sess in created:
            try:
                sess.close()
            except Exception:
                pass
    return result


def _resign_record_key(row):
    resign_id = row.get('riderResignId')
    if isinstance(resign_id, int):
        return ('resign_id', resign_id)
    return ('rider_time', row.get('riderId'), row.get('resignTime'), row.get('ctime'))


def _dedupe_resign_records(rows):
    seen = set()
    ordered = []
    for row in rows:
        key = _resign_record_key(row)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(row)
    return ordered


def query_resigned_rows(session, supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID, operator=None,
                        lookback_days=RESIGN_LOOKBACK_DAYS, now=None):
    """查询近 N 天已离职骑手列表（status=100）：默认无分页一次拉全量，按记录去重校验完整性后按 riderId 保留最新离职记录。"""
    operator = operator or ''
    moment = now or datetime.now(BEIJING)
    end_ms = int(moment.timestamp() * 1000)
    start_ms = int((moment - timedelta(days=lookback_days)).timestamp() * 1000)

    def _payload(offset, need_pagination, limit):
        return {
            'siteIds': None, 'attrs': None, 'roleIds': None, 'identityId': None,
            'ctimeRange': None, 'statusList': [RESIGN_STATUS_RESIGNED], 'riderName': None,
            'expectResignTimeRange': None,
            'resignTimeRange': {'startTime': start_ms, 'endTime': end_ms},
            'paging': {'needPagination': need_pagination, 'offset': offset, 'limit': limit},
            'supplierId': str(supplier_id), 'checkSupplierAccess': True, 'operator': operator,
        }

    data = _api_post(session, RESIGN_LIST_PATH, _payload(0, False, LIST_FULL_LIMIT), '离职骑手列表')
    page = data.get('riderResignInfos')
    if not isinstance(page, list) or not all(isinstance(row, dict) for row in page):
        raise LighthouseError('离职骑手列表数据结构无效，页面可能已改版；未发布文件')
    total = data.get('total')
    unique_records = _dedupe_resign_records(page)

    if isinstance(total, int) and len(unique_records) < total:
        rows = list(page)
        offset = len(page)
        for _ in range(LIST_PAGE_GUARD):
            next_data = _api_post(session, RESIGN_LIST_PATH, _payload(offset, True, LIST_PAGE_LIMIT), '离职骑手列表')
            next_page = next_data.get('riderResignInfos')
            if not isinstance(next_page, list) or not all(isinstance(row, dict) for row in next_page):
                raise LighthouseError('离职骑手列表数据结构无效，页面可能已改版；未发布文件')
            if isinstance(next_data.get('total'), int):
                total = next_data['total']
            rows.extend(next_page)
            unique_records = _dedupe_resign_records(rows)
            if len(unique_records) >= total:
                break
            if not next_page or len(rows) >= total:
                break
            offset += len(next_page)
        else:
            raise LighthouseError('离职骑手列表分页超出保护上限，未发布文件')
        if len(unique_records) < total:
            raise LighthouseError('离职骑手列表获取不完整（唯一 {} / {} 条），未发布文件'.format(len(unique_records), total))

    deduped = {}
    for row in unique_records:
        rid = row.get('riderId')
        if not isinstance(rid, int):
            continue
        prev = deduped.get(rid)
        if prev is None or (row.get('resignTime') or 0) > (prev.get('resignTime') or 0):
            deduped[rid] = row
    return list(deduped.values()), len(unique_records)


def _is_clear_text(value):
    text = str(value or '').strip()
    return bool(text) and ('*' not in text)


def _mask_matches(plaintext, masked):
    if not _is_clear_text(plaintext):
        return False
    plain = str(plaintext).strip()
    mask = str(masked or '').strip()
    if not mask:
        return True
    if len(plain) != len(mask):
        return False
    return all(m == '*' or m == c for c, m in zip(plain, mask))


def _find_exact_apply_id(session, resign_row, supplier_id, operator):
    """通过骑手录入列表精确匹配单据 ID：
    1. mis 完全一致；
    2. 姓名 + 打码身份证 + 打码手机 完全一致；
    3. 姓名 + 18位打码身份证 完全一致（兼容入职后更换手机号场景，最终明文仍做掩码强校验）。
    """
    name = str(resign_row.get('name') or '').strip()
    if not name:
        return None
    resign_mis = str(resign_row.get('mis') or '').strip()
    resign_masked_id = str(resign_row.get('identityId') or '').strip()
    resign_masked_mob = str(resign_row.get('mobile') or '').strip()

    candidates = []
    offset = 0
    for _ in range(5):
        payload = {
            'role': None, 'attr': None, 'identityId': None, 'name': name,
            'status': None, 'startCtime': None, 'endCtime': None,
            'paging': {'needPagination': True, 'offset': offset, 'limit': 50},
            'supplierId': str(supplier_id), 'checkSupplierAccess': True, 'operator': operator,
        }
        data = _api_post(session, APPLY_QUERY_PATH, payload, '骑手录入记录')
        page = data.get('list') or []
        if not isinstance(page, list):
            break
        candidates.extend(r for r in page if isinstance(r, dict))
        total = data.get('total')
        if not page or (isinstance(total, int) and len(candidates) >= total):
            break
        offset += len(page)

    if resign_mis:
        for rec in candidates:
            if str(rec.get('mis') or '').strip() == resign_mis and isinstance(rec.get('id'), int):
                return rec['id']

    if resign_masked_id:
        for rec in candidates:
            if str(rec.get('identityId') or '').strip() != resign_masked_id:
                continue
            rec_mob = str(rec.get('mobile') or '').strip()
            if resign_masked_mob and rec_mob and rec_mob != resign_masked_mob:
                continue
            if isinstance(rec.get('id'), int):
                return rec['id']
        for rec in candidates:
            if str(rec.get('identityId') or '').strip() == resign_masked_id and isinstance(rec.get('id'), int):
                return rec['id']

    return None


def _query_single_resigned_sens(session, resign_row, supplier_id, operator):
    apply_id = _find_exact_apply_id(session, resign_row, supplier_id, operator)
    if apply_id is None:
        return {}
    payload = {
        'applyId': apply_id, 'sensRiderIds': None, 'registerId': None,
        'needMobile': True, 'needIdentityId': True,
        'supplierId': str(supplier_id), 'checkSupplierAccess': True, 'operator': operator,
    }
    data = _api_post(session, SENS_PATH, payload, '离职骑手联系方式')
    infos = data.get('riderSensInfos')
    if not isinstance(infos, list) or not infos or not isinstance(infos[0], dict):
        return {}
    info = infos[0]
    clear_id = str(info.get('identityId') or '').strip()
    clear_mob = str(info.get('mobile') or '').strip()
    result = {}
    if _mask_matches(clear_id, resign_row.get('identityId')):
        result['identityId'] = clear_id
    if _mask_matches(clear_mob, resign_row.get('mobile')):
        result['mobile'] = clear_mob
    return result


def resigned_sens_cache_file() -> Path:
    """离职骑手明文加密缓存文件路径（与灯塔会话同目录，跟随工作区隔离）。"""
    return xiaoxiang_lighthouse.session_file().with_name('xiaoxiang_resigned_sens_cache.dpapi')


def load_resigned_sens_cache(path=None) -> dict:
    """读取并解密离职骑手明文缓存；文件不存在或解密失败时安全返回空字典。"""
    target = Path(path) if path is not None else resigned_sens_cache_file()
    if not target.exists():
        return {}
    try:
        if target.is_symlink() or target.stat().st_size > RESIGN_CACHE_LIMIT:
            return {}
        data = json.loads(dpapi(target.read_bytes(), decrypt=True, entropy=RESIGN_CACHE_ENTROPY))
        if not isinstance(data, dict) or data.get('source') != 'xiaoxiang_resigned_sens_v1':
            return {}
        entries = data.get('entries')
        return entries if isinstance(entries, dict) else {}
    except Exception:
        return {}


def save_resigned_sens_cache(entries: dict, path=None) -> bool:
    """将离职骑手明文缓存用 DPAPI 加密后原子落盘（自动清理超期条目）。"""
    target = Path(path) if path is not None else resigned_sens_cache_file()
    cutoff = int(time.time()) - RESIGN_CACHE_TTL_DAYS * 86400
    pruned = {
        k: v for k, v in entries.items()
        if isinstance(v, dict) and (v.get('ts') or 0) >= cutoff and _is_clear_text(v.get('id'))
    }
    payload = json.dumps(
        {'source': 'xiaoxiang_resigned_sens_v1', 'entries': pruned},
        ensure_ascii=True, separators=(',', ':'),
    ).encode('utf-8')
    if len(payload) > RESIGN_CACHE_LIMIT:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, suffix='.encrypted.part', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(dpapi(payload, entropy=RESIGN_CACHE_ENTROPY))
        os.replace(temporary, target)
        return True
    except Exception:
        return False
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _cache_entry_matches(entry, resign_row):
    """校验缓存条目与当前离职记录的打码身份证及手机号是否一致。"""
    if not isinstance(entry, dict):
        return None
    rmask_id = str(resign_row.get('identityId') or '').strip()
    rmask_mob = str(resign_row.get('mobile') or '').strip()
    clear_id = str(entry.get('id') or '').strip()
    clear_mob = str(entry.get('mob') or '').strip()
    if entry.get('mi') != rmask_id or not _mask_matches(clear_id, rmask_id):
        return None
    if rmask_mob and entry.get('mm') != rmask_mob:
        return None
    out = {'identityId': clear_id}
    if clear_mob and _mask_matches(clear_mob, rmask_mob):
        out['mobile'] = clear_mob
    return out


def query_resigned_sens_infos(state, resign_rows, supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID,
                              operator=None, cancelled=None, session=None,
                              use_cache=None, cache_path=None):
    """并发补查离职骑手明文身份证与手机号；优先命中本地 DPAPI 加密缓存，拿不到明文时不回退打码值。"""
    operator = operator or ''
    total = len(resign_rows)
    if total == 0:
        return {}, {'total': 0, 'resolved_id': 0, 'missing_id': 0, 'resolved_mobile': 0,
                    'cache_hits': 0, 'fetched': 0}

    enable_cache = (session is None) if use_cache is None else bool(use_cache)
    cache_entries = {}
    if enable_cache:
        with _CACHE_LOCK:
            cache_entries = load_resigned_sens_cache(cache_path)

    results = {}
    to_fetch = []
    cache_hits = 0
    now_ts = int(time.time())
    for row in resign_rows:
        rid = row.get('riderId')
        if not isinstance(rid, int):
            continue
        if enable_cache:
            ckey = '{}:{}'.format(supplier_id, rid)
            hit = _cache_entry_matches(cache_entries.get(ckey), row)
            if hit is not None:
                results[rid] = hit
                cache_entries[ckey]['ts'] = now_ts
                cache_hits += 1
                continue
        to_fetch.append(row)

    newly_fetched = {}
    if to_fetch:
        if session is not None:
            for row in to_fetch:
                if cancelled is not None and cancelled.is_set():
                    raise LighthouseError('骑手档案已取消')
                rid = row.get('riderId')
                if isinstance(rid, int):
                    info = _query_single_resigned_sens(session, row, supplier_id, operator)
                    results[rid] = info
                    newly_fetched[rid] = (row, info)
        else:
            local = threading.local()
            created_sessions = []
            sessions_lock = threading.Lock()

            def _worker_session():
                sess = getattr(local, 'session', None)
                if sess is None:
                    sess = xiaoxiang_lighthouse.session_from_state(state)
                    sess.headers.update({'Origin': xiaoxiang_lighthouse.BASE,
                                         'Referer': xiaoxiang_lighthouse.BASE + '/riders/riderApply.html'})
                    local.session = sess
                    with sessions_lock:
                        created_sessions.append(sess)
                return sess

            def _task(row):
                if cancelled is not None and cancelled.is_set():
                    raise LighthouseError('骑手档案已取消')
                rid = row.get('riderId')
                if not isinstance(rid, int):
                    return None, row, {}
                return rid, row, _query_single_resigned_sens(_worker_session(), row, supplier_id, operator)

            workers = max(1, min(RESIGN_SENS_WORKERS, len(to_fetch)))
            try:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(_task, row) for row in to_fetch]
                    for fut in as_completed(futures):
                        rid, row, info = fut.result()
                        if rid is not None:
                            results[rid] = info
                            newly_fetched[rid] = (row, info)
            finally:
                for sess in created_sessions:
                    try:
                        sess.close()
                    except Exception:
                        pass

    if enable_cache and (newly_fetched or cache_hits):
        dirty = False
        for rid, (row, info) in newly_fetched.items():
            if _is_clear_text(info.get('identityId')):
                ckey = '{}:{}'.format(supplier_id, rid)
                cache_entries[ckey] = {
                    'mi': str(row.get('identityId') or '').strip(),
                    'mm': str(row.get('mobile') or '').strip(),
                    'id': info['identityId'],
                    'mob': info.get('mobile') or '',
                    'ts': now_ts,
                }
                dirty = True
        if dirty:
            with _CACHE_LOCK:
                merged = load_resigned_sens_cache(cache_path)
                merged.update(cache_entries)
                save_resigned_sens_cache(merged, cache_path)

    resolved_id = sum(1 for v in results.values() if v.get('identityId'))
    resolved_mobile = sum(1 for v in results.values() if v.get('mobile'))
    stats = {
        'total': total,
        'resolved_id': resolved_id,
        'missing_id': total - resolved_id,
        'resolved_mobile': resolved_mobile,
        'cache_hits': cache_hits,
        'fetched': len(to_fetch),
    }
    return results, stats


def resigned_row_to_rider_row(resign_row):
    """将 rider/resign/list 记录映射为与 rider_row_values 兼容的结构（不保留打码手机号/身份证）。"""
    site_info = resign_row.get('workSiteInfo') if isinstance(resign_row.get('workSiteInfo'), dict) else {}
    return {
        'id': resign_row.get('riderId'),
        'name': resign_row.get('name'),
        'mobile': None,
        'identityId': None,
        'mis': resign_row.get('mis'),
        'gender': None,
        'role': resign_row.get('role'),
        'attr': resign_row.get('attr'),
        'dutyStatus': RESIGN_STATUS_RESIGNED,
        'workSiteName': site_info.get('siteName'),
        'supplierName': resign_row.get('supplierName'),
        'employeeTime': resign_row.get('employedTime'),
        'entryTime': resign_row.get('entryTime'),
        'resignationTime': resign_row.get('resignTime'),
        'ctime': resign_row.get('ctime'),
        'utime': resign_row.get('utime'),
    }


def query_attr_names(session, supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID, operator=None):
    """人员属性字典；接口失败回落内置映射，会话过期必须向上传播。"""
    try:
        data = _api_post(session, ATTR_PATH, {'supplierId': str(supplier_id),
                                              'checkSupplierAccess': True, 'operator': operator or ''},
                         '人员属性')
    except SessionExpired:
        raise
    except LighthouseError:
        return dict(ATTR_NAMES)
    names = dict(ATTR_NAMES)
    for item in (data.get('riderAttrList') or []):
        if isinstance(item, dict) and isinstance(item.get('attrId'), int) and item.get('attrName'):
            names[item['attrId']] = str(item['attrName'])
    return names


def _ms_time(value, date_only=False):
    if not isinstance(value, int) or value <= 0:
        return None
    moment = datetime.fromtimestamp(value / 1000, BEIJING)
    return moment.strftime('%Y-%m-%d' if date_only else '%Y-%m-%d %H:%M:%S')


def _names(values, *keys):
    if not isinstance(values, list):
        return None
    parts = []
    for item in values:
        if isinstance(item, dict):
            part = next((str(item[key]) for key in keys if item.get(key)), None)
            parts.append(part or json.dumps(item, ensure_ascii=False))
        else:
            parts.append(str(item))
    return '、'.join(parts) or None


def rider_row_values(row, sens, attr_names):
    image = row.get('imageInfo') if isinstance(row.get('imageInfo'), dict) else {}
    sens = sens if isinstance(sens, dict) else {}
    attr = row.get('attr')
    values = {
        'id': row.get('id') if isinstance(row.get('id'), int) else None,
        'name': row.get('name'),
        'mobile': sens.get('mobile') or row.get('mobile'),
        'identity_id': sens.get('identityId') or row.get('identityId'),
        'mis': row.get('mis'),
        'gender': GENDER_NAMES.get(row.get('gender'), str(row.get('gender')) if row.get('gender') is not None else None),
        'role': row.get('role'),
        'attr_name': attr_names.get(attr, str(attr) if attr is not None else None),
        'duty_name': DUTY_NAMES.get(row.get('dutyStatus'), str(row.get('dutyStatus')) if row.get('dutyStatus') is not None else None),
        'work_site_name': row.get('workSiteName'),
        'city_name': row.get('cityName'),
        'bind_sites': _names(row.get('bindSiteInfos'), 'siteName'),
        'leader_names': _names(row.get('leaderInfos'), 'name', 'leaderName', 'mis'),
        'supplier_name': row.get('supplierName'),
        'recruit_channel': row.get('recruitChannel'),
        'labor_outsourcer': row.get('laborOutsourcer') or None,
        'employee_time': _ms_time(row.get('employeeTime')),
        'entry_time': _ms_time(row.get('entryTime')),
        'resignation_time': _ms_time(row.get('resignationTime')),
        'health_expired_date': _ms_time(row.get('healthExpiredTime'), date_only=True),
        'zombie_days': row.get('zombieDays') if isinstance(row.get('zombieDays'), int) else None,
        'yt_types': _names(row.get('ytTypeList')),
        'experienced': row.get('experienced'),
        'rc_level': row.get('rcLevel'),
        'new_old_rider_tag': row.get('newOldRiderTag'),
        'can_work': row.get('canWork'),
        'work_status_app': row.get('workStatusApp'),
        'qr_dispatch_status': row.get('qrDispatchStatus'),
        'trans_site_status': row.get('transSiteStatus'),
        'trans_site_target': row.get('transSiteTarget'),
        'wallet_id': row.get('walletId'),
        'wallet_status': row.get('walletStatus'),
        'wallet_bind_card_status': row.get('walletBindCardStatus'),
        'fire_eye': row.get('fireEye'),
        'leader_label': row.get('leaderLabel'),
        'uid': row.get('uid'),
        'avatar_url': row.get('imgUrl') or image.get('avatarImg') or None,
        'identity_front_url': image.get('identityFrontImg') or None,
        'identity_back_url': image.get('identityBackImg') or None,
        'hold_identity_front_url': image.get('holdIdentityFrontImg') or None,
        'hold_identity_back_url': image.get('holdIdentityBackImg') or None,
        'health_identity_url': image.get('healthIdentityUrl') or None,
        'extend_images': _names(image.get('extendImages')),
        'ctime': _ms_time(row.get('ctime')),
        'utime': _ms_time(row.get('utime')),
    }
    return [
        _numeric_code(values.get(code)) if code not in ARCHIVE_TEXT_CODES else values.get(code)
        for code, _ in COLUMNS
    ]


def _numeric_code(value):
    """状态/编号类字段：纯数字文本转数值，其余原样。"""
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r'-?\d{1,15}', text):
            return int(text)
    return value


def write_archive_workbook(records, target, cancelled=None):
    """微软雅黑 10、居中、自适应列宽、冻结首行、表头浅橙底色；口径与参考样表一致。"""
    import xlsxwriter

    if not records:
        raise LighthouseError('账号内没有可导出的骑手档案')
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('骑手档案已取消')
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.rider_archive_' + uuid.uuid4().hex + '.xlsx')
    header = [name for _, name in COLUMNS]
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
        sheet = workbook.add_worksheet('骑手档案')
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
        zero_fmt = workbook.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter',
            'num_format': '0',
        })
        col_fmts = [zero_fmt if code == 'wallet_id' else base_fmt for code, _ in COLUMNS]
        for index, width in enumerate(widths):
            sheet.set_column(index, index, column_width(width))
        for col_idx, name in enumerate(header):
            sheet.write_string(0, col_idx, str(name), hdr_fmt)
        for row_idx, values in enumerate(records, start=1):
            if row_idx & 255 == 0 and cancelled is not None and cancelled.is_set():
                raise LighthouseError('骑手档案已取消')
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
            raise LighthouseError('骑手档案已取消')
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
    return {'rows': len(records), 'columns': len(COLUMNS)}


def generate_rider_archive(directory, log=None, cancelled=None,
                           supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID):
    """导出全部站点骑手档案快照（明文手机号/身份证），返回工作簿路径。"""
    title = '骑手档案'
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
    operator = operator_mis(state)
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('{}已取消'.format(title))
    session = xiaoxiang_lighthouse.session_from_state(state)
    session.headers.update({'Origin': xiaoxiang_lighthouse.BASE,
                            'Referer': xiaoxiang_lighthouse.BASE + '/riders/list.html'})
    log('[下载] 正在查询小象灯塔{}（全部站点在职 + 近{}天已离职快照）'.format(title, RESIGN_LOOKBACK_DAYS))
    try:
        # 阶段 1：并行拉取在职列表、近 N 天离职列表、人员属性字典
        def _fetch_resigned():
            sub_sess, owned = _clone_session(session, xiaoxiang_lighthouse.BASE + '/riders/resign.html')
            try:
                return query_resigned_rows(sub_sess, supplier_id, operator, lookback_days=RESIGN_LOOKBACK_DAYS)
            finally:
                if owned:
                    sub_sess.close()

        def _fetch_attrs():
            sub_sess, owned = _clone_session(session)
            try:
                return query_attr_names(sub_sess, supplier_id, operator)
            finally:
                if owned:
                    sub_sess.close()

        with ThreadPoolExecutor(max_workers=3) as pool:
            f_active = pool.submit(query_rider_rows, session, supplier_id, operator)
            f_resigned = pool.submit(_fetch_resigned)
            f_attrs = pool.submit(_fetch_attrs)
            rows = f_active.result()
            resigned_unique, resigned_total_raw = f_resigned.result()
            attr_names = f_attrs.result()

        log('[进度] 在职骑手 {} 人'.format(len(rows)))
        ids = [row['id'] for row in rows if isinstance(row.get('id'), int)]
        active_ids = set(ids)
        resigned_to_resolve = [r for r in resigned_unique if r.get('riderId') not in active_ids]

        # 阶段 2：并行拉取在职明文联系方式与离职明文联系方式（离职优先命中 DPAPI 加密缓存）
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_sens = pool.submit(query_sens_infos, session, ids, supplier_id, operator)
            f_resigned_sens = pool.submit(
                query_resigned_sens_infos, state, resigned_to_resolve, supplier_id, operator, cancelled
            )
            sens = f_sens.result()
            resigned_sens, resign_stats = f_resigned_sens.result()

        log('[进度] 在职明文联系方式 {} 人'.format(len(sens)))
        log('[进度] 近{}天已离职记录 {} 条（去重 {} 人，剔除重入职后需补查 {} 人，缓存命中 {} 人，联网补查 {} 人，明文身份证成功 {} 人，缺失 {} 人）'.format(
            RESIGN_LOOKBACK_DAYS, resigned_total_raw, len(resigned_unique),
            resign_stats['total'], resign_stats.get('cache_hits', 0), resign_stats.get('fetched', 0),
            resign_stats['resolved_id'], resign_stats['missing_id']
        ))
    except SessionExpired:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise
    finally:
        session.close()
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('{}已取消'.format(title))
    records = [rider_row_values(row, sens.get(row.get('id')), attr_names) for row in rows]
    for r_row in resigned_to_resolve:
        rid = r_row.get('riderId')
        records.append(rider_row_values(resigned_row_to_rider_row(r_row), resigned_sens.get(rid), attr_names))
    snapshot = datetime.now(BEIJING).date()
    target = Path(directory) / '灯塔骑手档案{}.xlsx'.format(snapshot.strftime('%m%d'))
    info = write_archive_workbook(records, target, cancelled)
    log('[校验] {}：{} 行 / {} 列'.format(title, info['rows'], info['columns']))
    return target
