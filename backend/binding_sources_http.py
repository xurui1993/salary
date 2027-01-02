"""Verified official export routes; no browser is used for business exports."""
import hashlib
import json
from pathlib import Path
import shutil
import threading
import time
import zipfile
from collections.abc import Mapping
from urllib.parse import urlencode

import requests

from binding_source_auth import AUTH, SOURCES, client, identity, SourceAuthenticationRequired, SourceProbeUnavailable, _response_json
from fengshen_bill import BillCollectionError, atomic_json
from shangyi_sources import validate_employees


def _request_error_brief(exc):
    if isinstance(exc, requests.Timeout):
        return '请求超时'
    if isinstance(exc, requests.exceptions.SSLError):
        return 'SSL 握手失败'
    if isinstance(exc, requests.ConnectionError):
        return '网络连接中断'
    return type(exc).__name__


def authenticated(source, log, cancelled):
    session = None
    last_exc = None
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        session = None
        try:
            session = client(source)
            identity(source, session)
            return session
        except requests.RequestException as exc:
            if session is not None:
                session.close()
                session = None
            last_exc = exc
            brief = _request_error_brief(exc)
            if attempt < max_attempts:
                delay = 1.5 * attempt
                log(f"[重试] {SOURCES[source]['label']}身份接口{brief}，{delay:.1f} 秒后进行第 {attempt + 1}/{max_attempts} 次重试")
                if cancelled is not None and cancelled.wait(delay):
                    raise BillCollectionError(SOURCES[source]['label'] + '认证检查已取消') from None
                if cancelled is None:
                    time.sleep(delay)
                continue
            raise BillCollectionError(
                f"{SOURCES[source]['label']}连接失败（{brief}，已重试 {max_attempts} 次），请检查网络后重试"
            ) from None
        except SourceAuthenticationRequired:
            if session is not None:
                session.close()
                session = None
            break
        except Exception:
            if session is not None:
                session.close()
                session = None
            raise SourceProbeUnavailable('身份接口暂未确认，请检查网络或权限；原会话保留，不会自动打开认证窗口') from None
    log('[认证] 正在复用已保存的浏览器会话；仅在失效时打开登录窗口')
    if AUTH.refresh(source):
        session = None
        try:
            session = client(source)
            identity(source, session)
            log('[认证] 已复用保存的浏览器会话，继续下载')
            return session
        except SourceAuthenticationRequired:
            if session is not None: session.close()
        except Exception:
            if session is not None: session.close()
            raise SourceProbeUnavailable('复用后的身份暂未确认；原会话保留，不会自动打开认证窗口') from None
    if AUTH.status(source)['state'] == 'unknown':
        raise SourceProbeUnavailable('连接暂未确认，请检查网络后重试；不会自动打开认证窗口')
    AUTH.start(source)
    log('[等待登录] 请在下载中心的外部资料认证区域完成' + SOURCES[source]['label'] + '登录')
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        if cancelled.wait(.5): raise BillCollectionError('支付绑定资料下载已取消')
        state = AUTH.status(source)['state']
        if state == 'ready':
            session = client(source)
            identity(source, session)
            return session
        if state in ('error', 'unknown'):
            raise BillCollectionError(SOURCES[source]['label'] + '认证未完成，请在来源认证区域重新登录')
    raise BillCollectionError(SOURCES[source]['label'] + '登录等待超时，未提交导出')


def query(session, source, path, params=None, cancelled=None):
    url = 'https://' + SOURCES[source]['host'] + '/prod-api/' + path
    retryable = (408, 425, 429, 500, 502, 503, 504)
    max_attempts = 3
    for attempt in range(max_attempts):
        if attempt:
            delay = 1.0 * attempt
            wait_fn = getattr(cancelled, 'wait', None) if cancelled is not None else None
            if callable(wait_fn):
                if wait_fn(delay):
                    raise BillCollectionError(SOURCES[source]['label'] + '查询已取消')
            else:
                time.sleep(delay)
        try:
            response = session.get(url, params=params, timeout=40, allow_redirects=False)
        except requests.RequestException:
            if attempt < max_attempts - 1:
                continue
            raise BillCollectionError(SOURCES[source]['label'] + '只读查询连接失败或超时，请稍后重试') from None
        if response.status_code in (401, 403):
            raise SourceAuthenticationRequired(SOURCES[source]['label'] + '登录已失效，请重新登录认证')
        if response.status_code in retryable:
            if attempt < max_attempts - 1:
                continue
            raise BillCollectionError(f"{SOURCES[source]['label']}只读查询失败（HTTP {response.status_code}）")
        try:
            payload = _response_json(response)
        except Exception:
            if attempt < max_attempts - 1:
                continue
            raise BillCollectionError(SOURCES[source]['label'] + '只读查询未成功，请检查登录及资料权限') from None
        if response.status_code == 200 and payload.get('code') == 200:
            return payload
        if str(payload.get('code')) == '401':
            raise SourceAuthenticationRequired(SOURCES[source]['label'] + '登录已失效，请重新登录认证')
        raise BillCollectionError(SOURCES[source]['label'] + '只读查询未成功，请检查登录及资料权限')
    raise BillCollectionError(SOURCES[source]['label'] + '只读查询未成功，请检查登录及资料权限')


def export_once(session, source, path, params, output, cancelled):
    if cancelled.is_set(): raise BillCollectionError('支付绑定资料下载已取消，未提交导出')
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    receipt = output.parent / 'http_submission.json'
    with receipt.open('x', encoding='utf-8') as stream:
        json.dump({'source': source, 'scope': params, 'submission_state': 'unknown', 'started_at': time.time()}, stream)
    temporary = output.with_suffix('.download.part')
    try:
        url = 'https://' + SOURCES[source]['host'] + '/prod-api/' + path
        data = params
        with session.post(url, data=data, stream=True, timeout=(20, 180), allow_redirects=False,
                          headers={'Content-Type': 'application/x-www-form-urlencoded',
                                   'Accept': 'application/json, text/plain, */*'}) as response:
            if response.status_code != 200:
                raise ValueError()
            size = 0
            with temporary.open('xb') as stream:
                for chunk in response.iter_content(256 * 1024):
                    if cancelled.is_set(): raise BillCollectionError('支付绑定资料下载已取消，提交记录已保留')
                    size += len(chunk)
                    if size > 200 * 1024 * 1024: raise ValueError()
                    stream.write(chunk)
        if not zipfile.is_zipfile(temporary):
            raise BillCollectionError('平台返回的 Excel 文件不完整，未发布文件')
        with zipfile.ZipFile(temporary) as workbook:
            if '[Content_Types].xml' not in workbook.namelist() or workbook.testzip() is not None:
                raise BillCollectionError('平台返回的 Excel 文件校验失败，未发布文件')
        temporary.rename(output)
        atomic_json(receipt, {'source': source, 'scope': params, 'submission_state': 'submitted',
                             'finished_at': time.time(), 'bytes': size,
                             'sha256': hashlib.sha256(output.read_bytes()).hexdigest()})
        return output
    except Exception as exc:
        response_headers = getattr(locals().get('response'), 'headers', {})
        if not isinstance(response_headers, Mapping): response_headers = {}
        try:
            atomic_json(receipt, {'source': source, 'endpoint': path, 'scope': params,
                'submission_state': 'unknown', 'failed_at': time.time(),
                'error_category': type(exc).__name__,
                'downloaded_bytes': temporary.stat().st_size if temporary.is_file() else 0,
                'response_headers': {key: str(response_headers[key])[:200] for key in
                                     ('Content-Type', 'Content-Length', 'Transfer-Encoding', 'Content-Encoding') if key in response_headers}})
        except (OSError, ValueError): pass
        if type(exc).__name__ in ('ChunkedEncodingError', 'ConnectionError', 'ReadTimeout'):
            reason = '导出文件传输中断，未收到完整文件'
        elif isinstance(exc, BillCollectionError):
            reason = str(exc)
        else:
            reason = '导出未确认完成'
        raise BillCollectionError(SOURCES[source]['label'] + reason + '；已保留回执，不会自动重复提交') from None


def retained_employee_export(output, params):
    """Reuse only an intact completed export for this same merchant and scope."""
    output = Path(output)
    receipt = output.parent / 'http_submission.json'
    if not output.exists() and not receipt.exists():
        return False
    try:
        proof = json.loads(receipt.read_text(encoding='utf-8'))
        valid = (proof.get('source') == 'baize' and proof.get('scope') == params
                 and proof.get('submission_state') == 'submitted' and output.is_file()
                 and proof.get('bytes') == output.stat().st_size
                 and proof.get('sha256') == hashlib.sha256(output.read_bytes()).hexdigest())
    except (OSError, ValueError):
        valid = False
    if not valid:
        raise BillCollectionError('白泽已有导出回执或文件未通过完整性核对，保留原资料，不重复提交导出')
    return True


SHARED_CACHE_TTL_SECONDS = 900
RIDER_INFO_CACHE_TTL_SECONDS = 24 * 3600
SHARED_CACHE_ROOT = Path(__file__).resolve().parent / '.local_downloads' / 'binding_shared_cache'
_SHARED_CACHE_LOCK = threading.Lock()


def load_rider_info_cache(agency_id: str, ttl_seconds: float = RIDER_INFO_CACHE_TTL_SECONDS):
    cache_dir = SHARED_CACHE_ROOT / 'fengshen_rider_info' / str(agency_id)
    scope = {'source': 'fengshen_rider_info', 'agency_id': str(agency_id)}
    return _load_shared_cache(cache_dir, 'rider_info.xlsx', scope, ttl_seconds)


def save_rider_info_cache(agency_id: str, source_file: Path, receipt: dict):
    cache_dir = SHARED_CACHE_ROOT / 'fengshen_rider_info' / str(agency_id)
    scope = {'source': 'fengshen_rider_info', 'agency_id': str(agency_id)}
    _save_shared_cache(
        cache_dir,
        'rider_info.xlsx',
        Path(source_file),
        scope,
        extra={
            'rows': receipt.get('rows'),
            'original_name': Path(source_file).name,
            'format': receipt.get('format'),
            'selected_team_ids': receipt.get('selected_team_ids'),
            'team_agency_ids': receipt.get('team_agency_ids'),
        },
    )


def load_rider_detail_cache(agency_id: str, start: str, end: str, cache_date: str | None = None):
    """当天自然日缓存（按城市 + 日期范围 + 当天日期，跨零点自动失效）。"""
    import datetime as _dt
    day = cache_date or _dt.date.today().isoformat()
    cache_dir = SHARED_CACHE_ROOT / 'fengshen_rider_detail' / f'{agency_id}_{start}_{end}'
    scope = {
        'source': 'fengshen_rider_detail',
        'agency_id': str(agency_id),
        'start': str(start),
        'end': str(end),
        'cache_date': str(day),
    }
    return _load_shared_cache(cache_dir, 'rider_detail.cache', scope, RIDER_INFO_CACHE_TTL_SECONDS)


def save_rider_detail_cache(agency_id: str, start: str, end: str, source_file: Path, receipt: dict, cache_date: str | None = None):
    import datetime as _dt
    day = cache_date or _dt.date.today().isoformat()
    cache_dir = SHARED_CACHE_ROOT / 'fengshen_rider_detail' / f'{agency_id}_{start}_{end}'
    scope = {
        'source': 'fengshen_rider_detail',
        'agency_id': str(agency_id),
        'start': str(start),
        'end': str(end),
        'cache_date': str(day),
    }
    _save_shared_cache(
        cache_dir,
        'rider_detail.cache',
        Path(source_file),
        scope,
        extra={
            'rows': receipt.get('rows'),
            'original_name': Path(source_file).name,
            'format': receipt.get('format'),
            'selected_team_ids': receipt.get('selected_team_ids'),
            'team_agency_ids': receipt.get('team_agency_ids'),
        },
    )


def _load_shared_cache(cache_dir: Path, filename: str, expected_scope: dict, ttl_seconds: float):
    meta_path = cache_dir / 'cache_meta.json'
    data_path = cache_dir / filename
    if not meta_path.is_file() or not data_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    cached_at = meta.get('cached_at')
    if not isinstance(cached_at, (int, float)) or (time.time() - cached_at) > ttl_seconds:
        return None
    if meta.get('scope') != expected_scope:
        return None
    try:
        if data_path.stat().st_size != meta.get('bytes'):
            return None
        with data_path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if digest != meta.get('sha256'):
            return None
    except OSError:
        return None
    return data_path, meta


def _save_shared_cache(cache_dir: Path, filename: str, source_file: Path, scope: dict, extra: dict | None = None):
    try:
        with _SHARED_CACHE_LOCK:
            cache_dir.mkdir(parents=True, exist_ok=True)
            target = cache_dir / filename
            tmp = cache_dir / (filename + '.tmp')
            shutil.copy2(source_file, tmp)
            tmp.replace(target)
            with target.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            meta = {
                'cached_at': time.time(),
                'scope': scope,
                'bytes': target.stat().st_size,
                'sha256': digest,
                **(extra or {}),
            }
            atomic_json(cache_dir / 'cache_meta.json', meta)
    except OSError:
        pass


class BindingSources:
    def __init__(self, root, log, cancelled, required_account_type=None, ignore_run_id=None,
                 use_shared_cache=True, force_refresh=False):
        self.root, self.log, self.cancelled = Path(root), log, cancelled
        self.required_account_type = required_account_type
        self.ignore_run_id = ignore_run_id
        self.use_shared_cache = bool(use_shared_cache)
        self.force_refresh = bool(force_refresh)
        self.results = {}

    def employees(self):
        if 'baize' in self.results: return self.results['baize']
        is_xiaoxiang_account = self.required_account_type == 'xiaoxiang'
        region = '小象超市' if is_xiaoxiang_account else None
        if self.required_account_type in ('xiaoxiang', 'shanggou'):
            import baize_accounts
            session, slot_info = baize_accounts.open_session_for_type(self.required_account_type)
            account_label = slot_info.get('account_label') or slot_info.get('organization') or self.required_account_type
            type_label = baize_accounts.TYPE_LABELS.get(self.required_account_type, self.required_account_type)
            self.log(f'[账号] 已独立直连{type_label}「{account_label}」')
        else:
            session = authenticated('baize', self.log, self.cancelled)
        with session:
            user = identity('baize', session).get('user', {})
            merchant = user.get('userRelateId')
            if not isinstance(merchant, (str, int)) or not str(merchant).isdigit():
                raise BillCollectionError('白泽企业身份未确认，不能导出员工资料')
            params = {'merId': str(merchant), 'pageNum': 1, 'pageSize': 10}
            scope, group_id = 'all', None
            label = '最新全量员工资料'
            if region:
                groups = query(session, 'baize', 'web/merchantGroup/queryList',
                               {'pageNum': 1, 'pageSize': 500}).get('data')
                if not isinstance(groups, list):
                    raise BillCollectionError('白泽区域目录未确认，未提交导出')
                matches = [row for row in groups
                           if isinstance(row, dict) and str(row.get('groupName') or '').strip() == region]
                if len(matches) != 1:
                    raise BillCollectionError(
                        f'商翼（小象超市）账号下未匹配到唯一的“{region}”区域（当前匹配 {len(matches)} 个），已停止导出，未回退全量'
                    )
                group_id = str(matches[0].get('id') or '').strip()
                if not group_id.isdigit():
                    raise BillCollectionError('白泽小象超市区域编号无效，未提交导出')
                params = {**params, 'groupId': group_id}
                scope = region
                label = f'区域“{region}”员工资料，其他筛选为空'
            file = self.root / 'baize' / 'merchantFreelancer_白泽全量.xlsx'
            cache_type = self.required_account_type or 'default'
            cache_dir = SHARED_CACHE_ROOT / 'baize' / f'{cache_type}_{merchant}_{group_id or "all"}'
            cached = (
                _load_shared_cache(cache_dir, 'merchantFreelancer_白泽全量.xlsx', params, SHARED_CACHE_TTL_SECONDS)
                if (self.use_shared_cache and not self.force_refresh)
                else None
            )
            if retained_employee_export(file, params) and not self.force_refresh:
                self.log('[恢复] 白泽已保留原表与回执哈希一致，继续使用，不重复导出')
            elif cached is not None:
                cached_path, cached_meta = cached
                file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(cached_path, file)
                age_min = max(0, int((time.time() - cached_meta['cached_at']) // 60))
                self.log(f'[缓存] 白泽员工资料命中 15 分钟缓存（{age_min} 分钟前导出），跳过重复导出')
            else:
                query(session, 'baize', 'web/merchantFreelancer/checkSecrecy')
                self.log(f'[下载] 正在通过白泽 HTTP 接口导出{label}')
                file = export_once(session, 'baize', 'web/merchantFreelancer/export', params,
                                   file, self.cancelled)
            proof = validate_employees(file)
            if cached is None:
                _save_shared_cache(cache_dir, 'merchantFreelancer_白泽全量.xlsx', file, params)
            manifest = {**proof, 'status': 'success', 'scope': scope, 'transport': 'http'}
            if self.required_account_type:
                manifest['account_type'] = self.required_account_type
            if group_id:
                manifest.update(region=region, group_id=group_id)
            atomic_json(file.parent / 'manifest.json', manifest)
            self.results['baize'] = file
            return file

    def proxies(self, month):
        key = 'lanorange_mdr:' + month
        if key in self.results: return self.results[key]
        from lanorange_mdr_download import _json as mdr_json, _export as mdr_export, _extract_total as mdr_total
        with authenticated('lanorange_mdr', self.log, self.cancelled) as session:
            params = [('proxyMonth', month)]
            page = mdr_json(session, '/admin/rider/commission-proxy/page',
                            params + [('pageNum', '1'), ('pageSize', '10')], self.log, self.cancelled)
            total = mdr_total(page)
            if type(total) is not int or total < 0: raise BillCollectionError('新蓝橙佣金代领查询总数无效')
            self.log('[下载] 正在通过新蓝橙 HTTP 接口导出对应月份佣金代领原始资料')
            target_dir = self.root / 'lanorange_mdr' / month
            target_dir.mkdir(parents=True, exist_ok=True)
            file = mdr_export(session, '/admin/rider/commission-proxy/export', params,
                              target_dir / '薪资代领.xlsx', self.cancelled)
            from salary_bind_processor import _read_file_fast
            frame = _read_file_fast(str(file))
            cols = {str(c).strip() for c in frame.columns}
            required = {'城市名称', '代领月份', '流程状态', '启停用', '骑手身份证号', '代领人身份证号'}
            if not required.issubset(cols) or len(frame) != total:
                raise BillCollectionError('新蓝橙佣金代领原始导出表头或行数与当月查询不一致，未生成绑定')
            if total > 0 and not frame['代领月份'].astype(str).str[:7].eq(month).all():
                raise BillCollectionError('新蓝橙佣金代领导出包含非目标月份资料，未生成绑定')
            atomic_json(file.parent / 'manifest.json', {'status': 'success', 'source': 'lanorange_mdr',
                         'month': month, 'rows': len(frame), 'transport': 'http', 'scope': 'all_cities_month',
                         'approval_filter': 'local_enabled_approved_or_pending_approved_first'})
            self.results[key] = file
            return file
