"""Per personal process: read-only probes and reversible local session disconnects."""
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import threading
import time
import uuid

from fastapi import APIRouter, HTTPException, Request
from download_accounts import (
    can_manage_shared_auth,
    require_account,
    require_admin,
    require_permission,
    require_shared_auth_manage,
)
from fengshen_auth import BROKER
from global_workbench_config import config_version, is_shared_source, platform_label
import binding_source_auth as sources
import platform_account_pool as pool

KEYS = ('fengshen', 'lanorange_mdr', 'baize', 'xiaoxiang')
_LOCKS_GUARD = threading.Lock()
LOCKS = {}
OP_LOCKS = {}
_CHECKS_GUARD = threading.Lock()
_INFLIGHT_CHECKS = {}
_STATE_EPOCHS = {}
META = {}
_LAST_STATUS_SNAPSHOT = {}
router = APIRouter(prefix='/api/fengshen-downloads/platform-auth')


def _scope_key(source: str) -> tuple[str, str]:
    if is_shared_source(source):
        return ('shared', source)
    from workspace_context import current_workspace
    return (current_workspace(), source)


def _source_lock(source: str) -> threading.RLock:
    key = _scope_key(source)
    with _LOCKS_GUARD:
        lock = LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            LOCKS[key] = lock
        return lock


def _op_lock(source: str) -> threading.RLock:
    key = _scope_key(source)
    with _LOCKS_GUARD:
        lock = OP_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            OP_LOCKS[key] = lock
        return lock


def _state_epoch(source: str) -> int:
    return _STATE_EPOCHS.get(_scope_key(source), 0)


def _bump_state_epoch(source: str) -> int:
    key = _scope_key(source)
    next_val = _STATE_EPOCHS.get(key, 0) + 1
    _STATE_EPOCHS[key] = next_val
    return next_val


def discard_meta(source: str) -> None:
    META.pop(_scope_key(source), None)
    META.pop(source, None)


def validate(source):
    if source not in KEYS: raise HTTPException(404, '平台不存在')


def target(source):
    if source == 'xiaoxiang':
        from xiaoxiang_source_auth import AUTH
        return AUTH
    return sources.AUTH


def files(source):
    if source == 'fengshen': return [BROKER.vault.path]
    if source == 'xiaoxiang':
        from xiaoxiang_lighthouse import session_file
        return [session_file()]
    return [sources.session_path(source), sources.state_path(source)]


def version(source):
    digest = hashlib.sha256()
    for path in files(source):
        if path.is_symlink(): raise HTTPException(409, '会话文件路径异常，请联系管理员')
        digest.update(path.name.encode())
        if path.exists():
            if path.stat().st_size > 1024 * 1024: raise HTTPException(409, '会话文件异常，请联系管理员')
            digest.update(path.read_bytes())
    return digest.hexdigest()


def status(source, user=None, *, nonblocking: bool = False):
    validate(source)
    from workspace_context import current_user, current_workspace
    resolved_user = user or current_user()
    wid = current_workspace()
    scope = _scope_key(source)
    lock = _source_lock(source)
    if nonblocking:
        acquired = lock.acquire(timeout=0.15)
        if not acquired:
            cached = _LAST_STATUS_SNAPSHOT.get(scope)
            if cached is not None:
                is_shared = is_shared_source(source)
                can_manage = can_manage_shared_auth(resolved_user) if (is_shared and resolved_user is not None) else True
                return {**cached, 'busy': True, 'shared': is_shared, 'can_manage': can_manage}
            return {
                'source': source,
                'state': 'checking',
                'message': '正在检测平台状态…',
                'busy': True,
                'saved': any(p.exists() for p in files(source)),
                'shared': is_shared_source(source),
                'can_manage': can_manage_shared_auth(resolved_user) if (is_shared_source(source) and resolved_user is not None) else True,
                'accounts': [],
                'active_account_id': None,
                'pending_new_account': False,
            }
    else:
        lock.acquire()
    try:
        base = BROKER.status(wid) if source == 'fengshen' else target(source).status() if source == 'xiaoxiang' else target(source).status(source)
        fingerprint = version(source)
        meta = META.get(scope) or META.get(source, {})
        active = base.get('busy') or base.get('state') in ('starting', 'waiting_login', 'refreshing')
        if meta.get('session_version') == fingerprint and not active and meta.get('checked_at', '') >= base.get('checked_at', ''):
            base = {**base, **{k: v for k, v in meta.items() if k != '_clock'}}
        from auth_diagnostics import history
        from function_availability import snapshot
        is_shared = is_shared_source(source)
        can_manage = can_manage_shared_auth(resolved_user) if (is_shared and resolved_user is not None) else True
        src_files = files(source)
        payload = {
            **base,
            'capabilities': snapshot(source, fingerprint),
            'diagnostics': history(source),
            'source': source,
            'session_version': fingerprint,
            'saved': any(p.exists() for p in src_files),
            'shared': is_shared,
            'can_manage': can_manage,
        }
        if pool.supports_multi_account(source):
            accounts, active_account_id, pending_new_account = pool.sync_pool_with_status(
                source, src_files, payload
            )
            if payload.get('saved') and active_account_id:
                active_acct = next((a for a in accounts if a.get('slot_id') == active_account_id), None)
                if active_acct:
                    if not payload.get('account_label') and active_acct.get('account_label'):
                        payload['account_label'] = active_acct['account_label']
                    if not payload.get('organization') and active_acct.get('organization'):
                        payload['organization'] = active_acct['organization']
            payload['multi_account_supported'] = True
            payload['multi_account_mode'] = 'simultaneous'
            payload['accounts'] = accounts
            payload['active_account_id'] = active_account_id
            payload['pending_new_account'] = pending_new_account
            ready_accounts = [a for a in accounts if a.get('state') in ('ready', 'partial')]
            payload['online_account_count'] = len(ready_accounts)
            payload['total_account_count'] = len(accounts)
        else:
            payload['multi_account_supported'] = False
            payload['multi_account_mode'] = 'single'
            payload['accounts'] = []
            payload['active_account_id'] = None
            payload['pending_new_account'] = False
            payload['online_account_count'] = 1 if payload.get('state') in ('ready', 'partial') else 0
            payload['total_account_count'] = 1 if payload.get('saved') else 0
        if source == 'baize' and payload.get('state') == 'ready' and payload.get('saved') and not active:
            # 登录成功后立即补齐激活槽位的账号类型，避免自动切换时找不到小象账号。
            try:
                from baize_accounts import snapshot as baize_snapshot
                identity = baize_snapshot()
            except Exception:
                identity = {}
            if isinstance(identity, dict) and identity.get('state') == 'ready' and identity.get('account_type'):
                payload['account_type'] = identity['account_type']
                try:
                    pool.enrich_active_slot_identity(
                        source, src_files,
                        account_label=str(identity.get('account_label') or ''),
                        organization=str(identity.get('organization') or ''),
                        account_type=str(identity.get('account_type') or ''),
                        region_text=str(identity.get('region_text') or ''),
                        expected_session_version=fingerprint,
                    )
                except Exception:
                    pass
        _LAST_STATUS_SNAPSHOT[scope] = dict(payload)
        return payload
    finally:
        lock.release()


def display_identity(data):
    """Use explicit public identity fields only; never decode credential payloads."""
    candidates = [data] + [data.get(k) for k in ('user', 'userInfo', 'sysUser') if isinstance(data.get(k), dict)]
    result = {}
    for kind, keys in (('account_label', ('nickName', 'userName', 'loginName', 'accountName')),
                       ('organization', ('agencyName', 'companyName', 'merchantName'))):
        value = next((str(row[k]).strip() for row in candidates for k in keys if isinstance(row.get(k), (str, int)) and str(row[k]).strip()), '')
        value = re.sub(r'[\x00-\x1f\x7f]', '', value)[:80]
        value = re.sub(r'(?<!\d)1\d{10}(?!\d)', lambda m: m[0][:3]+'****'+m[0][-4:], value)
        value = re.sub(r'(?<!\d)\d{15,18}[\dXx]?(?!\d)', '***', value)
        value = re.sub(r'([^\s@])[^\s@]*@([^\s@]+)', r'\1***@\2', value)
        if value: result[kind] = value
    if not result.get('organization'):
        ref = next((str(row[k]) for row in candidates for k in ('agencyId', 'merchantId', 'companyId') if isinstance(row.get(k), (str, int)) and re.fullmatch(r'[A-Za-z0-9_-]{1,40}', str(row[k]))), '')
        if ref: result['organization_reference'] = ref
    return result


@contextmanager
def operation(source, *, wait_timeout: float = 0.0):
    validate(source)
    lock = _op_lock(source)
    acquired = lock.acquire(timeout=wait_timeout) if wait_timeout > 0 else lock.acquire(blocking=False)
    if not acquired:
        raise HTTPException(409, '此平台正在检测或切换，请稍候')
    try:
        yield
    finally:
        lock.release()


def probe_slot(source: str, slot_id: str) -> dict | None:
    """Independently probe a single pool slot using its isolated files without
    touching or overwriting the primary active session files.
    """
    if not pool.supports_multi_account(source):
        return None
    from fengshen_bill import AuthenticationRequired
    from fengshen_http import FengshenHttpClient
    src_files = files(source)
    sdir = pool.slot_dir(source, src_files, slot_id)
    now_iso = datetime.now(timezone.utc).isoformat()
    if not sdir.exists():
        return pool.update_slot_probe_result(
            source, src_files, slot_id, state='login_required', checked_at=now_iso, warning='本地会话文件缺失'
        )
    try:
        if source == 'fengshen':
            from fengshen_auth import TokenVault
            slot_file = sdir / src_files[0].name
            if not slot_file.exists():
                raise AuthenticationRequired('没有已保存会话')
            saved = TokenVault(slot_file).load()
            if not saved:
                raise AuthenticationRequired('没有已保存会话')
            client = FengshenHttpClient(saved)
            client.timeout, client.attempts = (3, 6), 2
            try:
                info = display_identity(client.identity())
            finally:
                client.close()
        elif source == 'baize':
            token_file = sdir / 'baize.dpapi'
            state_file = sdir / 'baize.storage'
            token = sources.load_token_from_path('baize', token_file)
            if not token:
                raise sources.SourceAuthenticationRequired('没有已保存会话')
            try:
                st = sources.load_state_from_path('baize', state_file) if state_file.exists() else None
            except Exception:
                st = None
            with sources.client('baize', token=token, state=st) as session:
                info = display_identity(sources._probe_identity('baize', session, timeout=(3, 8), attempts=2))
        else:
            return None
        return pool.update_slot_probe_result(
            source,
            src_files,
            slot_id,
            state='ready',
            account_label=str(info.get('account_label') or ''),
            organization=str(info.get('organization') or ''),
            verified_at=now_iso,
            checked_at=now_iso,
        )
    except (AuthenticationRequired, sources.SourceAuthenticationRequired):
        return pool.update_slot_probe_result(
            source,
            src_files,
            slot_id,
            state='login_required',
            checked_at=now_iso,
            warning='会话已失效，需重新登录',
            preserve_ready_on_transient=False,
        )
    except Exception as exc:
        return pool.update_slot_probe_result(
            source,
            src_files,
            slot_id,
            state='unknown',
            checked_at=now_iso,
            warning=f'瞬时检测未确认（已保留原在线状态）：{type(exc).__name__}',
            preserve_ready_on_transient=True,
        )


def check_all_slots(source: str, *, skip_active: bool = False) -> list[dict]:
    """Probe all pooled slots for a multi-account platform (fengshen / baize)."""
    if not pool.supports_multi_account(source):
        return []
    src_files = files(source)
    manifest = pool.load_manifest(source, src_files)
    active_id = manifest.get('active_slot_id')
    results = []
    for item in list(manifest.get('accounts') or []):
        sid = item.get('slot_id')
        if not sid:
            continue
        if skip_active and sid == active_id:
            continue
        updated = probe_slot(source, sid)
        if updated is not None:
            results.append(updated)
    return results


def _persist_fengshen_refreshed_state(saved_state: dict, client) -> bool:
    """风神探测成功后，若服务端下发了新的 Cookie 或延长了有效期，合并回写到本地加密会话。"""
    try:
        updated = client.storage_state()
        old_map = {
            (c.get('name'), str(c.get('domain') or '').lstrip('.').lower(), c.get('path') or '/'): (
                str(c.get('value') or ''),
                float(c.get('expires') or -1),
            )
            for c in (saved_state or {}).get('cookies', [])
        }
        changed = False
        for c in updated.get('cookies', []):
            key = (c.get('name'), str(c.get('domain') or '').lstrip('.').lower(), c.get('path') or '/')
            cur_val = str(c.get('value') or '')
            cur_exp = float(c.get('expires') or -1)
            prev = old_map.get(key)
            if prev is None or prev[0] != cur_val or (cur_exp > 0 and cur_exp > prev[1]):
                changed = True
                break
        if changed and updated.get('cookies'):
            BROKER.vault.save(updated)
            return True
    except Exception:
        return False
    return False


def keepalive_multi_account_slots() -> None:
    """Background keepalive for active fengshen session and all standby fengshen & baize slots
    so simultaneous sessions stay warm without interfering with active logins or tasks.
    """
    try:
        if not auth_busy('fengshen') and BROKER.vault.load():
            check('fengshen', force=True)
    except Exception:
        pass
    for source in ('baize', 'fengshen'):
        try:
            if auth_busy(source):
                continue
            check_all_slots(source, skip_active=True)
        except Exception:
            continue


def probe(source, deep=False):
    from fengshen_bill import AuthenticationRequired
    from fengshen_http import FengshenHttpClient
    from xiaoxiang_lighthouse import SessionExpired
    if source == 'fengshen':
        saved = BROKER.vault.load()
        if not saved: raise AuthenticationRequired('没有已保存会话')
        client = FengshenHttpClient(saved)
        client.timeout, client.attempts = (3, 6), 1
        try:
            info = display_identity(client.identity())
            _persist_fengshen_refreshed_state(saved, client)
            return info
        finally:
            client.close()
    if source in sources.SOURCES:
        token = sources.load_token(source)
        if not token: raise AuthenticationRequired('没有已保存会话')
        with sources.client(source, token) as client:
            return display_identity(sources.identity(source, client, timeout=(3, 6)))
    import xiaoxiang_lighthouse as lighthouse
    from xiaoxiang_board import board_probe
    saved = lighthouse.load_state()
    if not saved: raise SessionExpired('没有已保存会话')
    auth = target(source)
    callbacks = [('lighthouse', auth.probe_lighthouse)]
    if deep: callbacks.append(('board', lambda state: board_probe(state, timeout=(3, 8))))
    for name, callback in callbacks:
        auth.stage(name, 'checking')
        try: callback(saved)
        except SessionExpired:
            auth.stage(name, 'error')
            raise
        except Exception:
            auth.stage(name, 'unknown')
            raise
        auth.stage(name, 'ready')
    if not deep:
        return {'verification_level': 'light', 'verification_scope': '仅验证灯塔会话；看板下载权限需单独验证', 'stages': {**auth.stages, 'board': 'unknown'}}
    return {'verification_level': 'deep', 'verification_scope': '灯塔与商配送看板两段只读查询通过；未提交导出', 'stages': dict(auth.stages)}


def check(source, force=False, deep=False):
    from fengshen_bill import AuthenticationRequired
    from xiaoxiang_lighthouse import SessionExpired
    validate(source)
    scope = _scope_key(source)
    check_key = (scope, bool(deep))
    while True:
        leader_event = None
        wait_event = None
        with _source_lock(source):
            before = status(source)
            epoch_before = _state_epoch(source)
            if before.get('busy') or before['state'] in ('starting', 'waiting_login', 'refreshing'):
                raise HTTPException(409, '认证正在进行，请先完成或取消认证')
            meta = META.get(scope) or META.get(source, {})
            cache_ttl = 120.0 if meta.get('state') in ('ready', 'partial') else 20.0
            if not force and (not deep or meta.get('verification_level') == 'deep') and meta.get('session_version') == before['session_version'] and time.monotonic()-meta.get('_clock', 0) < cache_ttl:
                return before
        with _CHECKS_GUARD:
            existing = _INFLIGHT_CHECKS.get(check_key)
            if existing is not None and (not force or existing.get('force')):
                wait_event = existing['event']
            else:
                leader_event = threading.Event()
                _INFLIGHT_CHECKS[check_key] = {'event': leader_event, 'force': bool(force)}
        if wait_event is not None:
            wait_event.wait(timeout=15.0)
            return status(source)
        break

    try:
        started = time.monotonic()
        result = {'session_version': before['session_version'], 'checked_at': datetime.now(timezone.utc).isoformat(), '_clock': time.monotonic()}
        recovered = False
        if not before['saved']:
            result.update(state='signed_out', message='尚未保存此平台会话，请点击登录')
        else:
            try:
                result.update(probe(source, deep=True) if deep else probe(source), state='ready', message='已复用本机加密会话，无需重新登录')
                if result.get('verification_level') == 'light':
                    result.update(state='partial', message='灯塔会话有效；商配送看板下载权限尚未在本次检测中验证')
                result['verified_at'] = result['checked_at']
            except (AuthenticationRequired, SessionExpired, sources.SourceAuthenticationRequired):
                if source in sources.CREDENTIAL_SOURCES and getattr(target(source), 'recover', None) and target(source).recover(source):
                    recovered = True
                    result.update(state='ready', message='会话已自动续期，下载使用 HTTP 接口',
                                  verified_at=result['checked_at'], session_version=version(source))
                elif source == 'xiaoxiang' and target(source).stages.get('board') == 'error':
                    result.update(state='partial', message='灯塔会话仍有效；知了看板登录已失效，仅在下载日维度骑手分析时需要重新扫码')
                elif source == 'xiaoxiang':
                    message = ('灯塔会话仍有效；知了看板登录未完成，请点击登录继续（无需重新发送短信）'
                               if target(source).stages.get('lighthouse') == 'ready'
                               else '官方已确认需要重新认证，原会话保留，请点击登录')
                    result.update(state='login_required', error_code='AUTH_REQUIRED', message=message)
                else:
                    message = '官方已确认需要重新认证，原会话保留，请点击登录'
                    result.update(state='login_required', error_code='AUTH_REQUIRED', message=message)
            except Exception as exc:
                import requests
                cause = exc
                for _ in range(4):
                    if not getattr(cause, '__cause__', None): break
                    cause = cause.__cause__
                code = 'TIMEOUT' if isinstance(cause, requests.Timeout) else 'NETWORK' if isinstance(cause, requests.ConnectionError) else 'UNCONFIRMED'
                result.update(state='unknown', error_code=code, message='本次连接未能确认，请检查网络后重试；原会话保留')
        if result['state'] not in ('ready', 'partial'):
            for key in ('account_label', 'organization', 'organization_reference', 'verified_at'):
                if key in before: result[key] = before[key]
        result['_clock'] = time.monotonic()
        with _source_lock(source):
            if (not recovered and (version(source) != before['session_version'] or _state_epoch(source) != epoch_before)) or auth_busy(source):
                return status(source)
            controller = BROKER if source == 'fengshen' else target(source)
            with controller.lock:
                if source == 'fengshen':
                    if not BROKER.active: BROKER.update(result['state'], result['message'])
                elif controller.states.get(source, {}).get('state') not in ('starting', 'waiting_login', 'refreshing'):
                    controller.states[source] = {key: value for key, value in result.items() if not key.startswith('_')}
            result['duration_ms'] = round((time.monotonic() - started) * 1000)
            from auth_diagnostics import record
            result['diagnostics_saved'] = record(source, result)
            META[scope] = result
        if pool.supports_multi_account(source) and not auth_busy(source):
            try:
                check_all_slots(source, skip_active=True)
            except Exception:
                pass
        return status(source)
    finally:
        with _CHECKS_GUARD:
            current_entry = _INFLIGHT_CHECKS.get(check_key)
            if current_entry and current_entry.get('event') is leader_event:
                _INFLIGHT_CHECKS.pop(check_key, None)
        leader_event.set()


@contextmanager
def idle_guard(source: str | None = None, ignore_run_id: str | None = None):
    """Hold the task creation lock and collection lock through local credential moves."""
    from parttime_source import COLLECTION_LOCK
    from download_jobs import get_manager, ACTIVE_STATUSES
    from workbench import RUNNERS
    from workspace_context import current_workspace, is_isolated_workspace
    wid = current_workspace()
    scoped_personal = bool(source and not is_shared_source(source) and is_isolated_workspace(wid))
    if not COLLECTION_LOCK.acquire(blocking=False): raise HTTPException(409, '资料采集正在进行，请任务结束后再切换账号')
    try:
        manager = get_manager()
        with manager._lock:
            with manager._connection() as db:
                if scoped_personal:
                    if ignore_run_id:
                        active = db.execute('SELECT 1 FROM download_runs WHERE owner = ? AND id != ? AND status IN (?,?,?,?) LIMIT 1', (wid, ignore_run_id, *sorted(ACTIVE_STATUSES))).fetchone()
                    else:
                        active = db.execute('SELECT 1 FROM download_runs WHERE owner = ? AND status IN (?,?,?,?) LIMIT 1', (wid, *sorted(ACTIVE_STATUSES))).fetchone()
                else:
                    if ignore_run_id:
                        active = db.execute('SELECT 1 FROM download_runs WHERE id != ? AND status IN (?,?,?,?) LIMIT 1', (ignore_run_id, *sorted(ACTIVE_STATUSES))).fetchone()
                    else:
                        active = db.execute('SELECT 1 FROM download_runs WHERE status IN (?,?,?,?) LIMIT 1', tuple(sorted(ACTIVE_STATUSES))).fetchone()
            if active or (not scoped_personal and any(not task.done() for task in list(RUNNERS))):
                raise HTTPException(409, '当前有排队或运行中的任务，请结束后再退出或切换平台账号')
            yield
    finally: COLLECTION_LOCK.release()


def disconnect(source, expected, *, guarded=False):
    with operation(source), (nullcontext() if guarded else idle_guard(source)):
        if expected != version(source): raise HTTPException(409, '会话已更新，请重新检查后再确认退出')
        controller = BROKER if source == 'fengshen' else target(source)
        with controller.lock:
            if source == 'fengshen': busy = bool(BROKER.active)
            else: busy = bool(controller.workers.get(source) and controller.workers[source].is_alive()) or controller.states.get(source, {}).get('state') in ('starting', 'waiting_login', 'refreshing')
            if busy: raise HTTPException(409, '认证正在进行，请先取消认证并等待窗口结束')
            retained = False
            if source == 'xiaoxiang':
                # 退出只注销灯塔（passport）；在归档前把看板 SSO 子集留成本机缓存，
                # 下次登录预置进浏览器即可像普通浏览器一样免扫大象。
                try:
                    from xiaoxiang_lighthouse import load_state as load_xiaoxiang_state
                    from xiaoxiang_board import save_board_state as cache_xiaoxiang_board
                    snapshot = load_xiaoxiang_state()
                    if snapshot is not None:
                        cache_xiaoxiang_board(snapshot)
                        retained = True
                except Exception:
                    retained = False
            moved = []
            destination = files(source)[0].parent / '.signedout' / uuid.uuid4().hex
            try:
                for original in files(source):
                    if original.exists():
                        destination.mkdir(parents=True, exist_ok=True)
                        archived = destination / original.name
                        os.replace(original, archived)
                        moved.append((original, archived))
            except OSError:
                for original, archived in reversed(moved): os.replace(archived, original)
                raise HTTPException(409, '本机会话归档未完成，原会话已恢复') from None
            if source == 'fengshen':
                BROKER.saved_digest = None
                BROKER.update('signed_out', '已退出本系统内的风神连接')
            else:
                if source == 'baize':
                    sources.clear_credentials(source)
                controller.epochs[source] = controller.epochs.get(source, 0) + 1
                controller.states[source] = {'state': 'signed_out', 'message': (
                    '已退出灯塔登录；本机保留知了看板登录态，重新登录只需美团扫码' if source == 'xiaoxiang' and retained
                    else '已退出此平台的本地连接')}
                for store in (controller.desktop, controller.form_bindings, controller.inputs): store.pop(source, None)
                getattr(controller, 'pending_credentials', {}).pop(source, None)
                getattr(controller, 'credential_prompt', {}).pop(source, None)
                if source == 'xiaoxiang':
                    controller.resume_state = None
                    controller.stages = {'lighthouse': 'pending', 'board': 'pending'}
                    controller.board_reused = False
            if pool.supports_multi_account(source):
                pool.remove_active_slot_on_disconnect(source, files(source))
            _invalidate_source_caches(source)
            _bump_state_epoch(source)
            discard_meta(source)
            return status(source)


def _invalidate_source_caches(source: str) -> None:
    if source == 'baize':
        try:
            import baize_accounts as baize_acct_mod
            baize_acct_mod.invalidate_cache()
        except Exception:
            pass


def _apply_slot_to_controller(source: str, slot: dict) -> None:
    controller = BROKER if source == 'fengshen' else target(source)
    slot_state = slot.get('state') if slot.get('state') in ('ready', 'partial', 'saved') else 'saved'
    label = (slot.get('alias') or slot.get('account_label') or '').strip()
    slot_msg = f'已切换至账户「{label}」' if label else '已切换至所选平台账户'
    with controller.lock:
        if source == 'fengshen':
            BROKER.saved_digest = None
            BROKER.update(slot_state, slot_msg)
        else:
            controller.epochs[source] = controller.epochs.get(source, 0) + 1
            controller.states[source] = {
                'state': slot_state,
                'message': slot_msg,
                'account_label': slot.get('account_label') or '',
                'organization': slot.get('organization') or '',
            }
            getattr(controller, 'pending_credentials', {}).pop(source, None)
            getattr(controller, 'credential_prompt', {}).pop(source, None)
            if source == 'xiaoxiang':
                controller.resume_state = None
                controller.board_reused = False
                controller.stages = {
                    'lighthouse': 'ready' if slot_state in ('ready', 'partial') else 'pending',
                    'board': 'ready' if slot_state == 'ready' else 'pending',
                }
    _invalidate_source_caches(source)
    _bump_state_epoch(source)
    fp = version(source)
    now_iso = datetime.now(timezone.utc).isoformat()
    META[_scope_key(source)] = {
        'session_version': fp,
        'state': slot_state,
        'message': slot_msg,
        'account_label': slot.get('account_label') or '',
        'organization': slot.get('organization') or '',
        'checked_at': now_iso,
        'verified_at': now_iso,
        '_clock': time.monotonic(),
    }


def _reset_controller_for_new_account(source: str) -> None:
    controller = BROKER if source == 'fengshen' else target(source)
    msg = '现有账户已保留至账户列表，请登录新账户'
    with controller.lock:
        if source == 'fengshen':
            BROKER.saved_digest = None
            BROKER.update('signed_out', msg)
        else:
            controller.epochs[source] = controller.epochs.get(source, 0) + 1
            controller.states[source] = {'state': 'signed_out', 'message': msg}
            for store in (controller.desktop, controller.form_bindings, controller.inputs):
                store.pop(source, None)
            getattr(controller, 'pending_credentials', {}).pop(source, None)
            getattr(controller, 'credential_prompt', {}).pop(source, None)
            if source == 'xiaoxiang':
                controller.resume_state = None
                controller.stages = {'lighthouse': 'pending', 'board': 'pending'}
                controller.board_reused = False
    _invalidate_source_caches(source)
    _bump_state_epoch(source)
    discard_meta(source)


def auth_busy(source):
    if source=='fengshen':return bool(BROKER.active)
    controller=target(source)
    with controller.lock:
        worker=controller.workers.get(source)
        return bool(worker.is_alive()) if worker is not None else controller.states.get(source,{}).get('state') in ('starting','waiting_login','refreshing')


def _cancel_login_if_busy(source: str, action_label: str, timeout: float = 5.0) -> None:
    if not auth_busy(source):
        return
    if source == 'fengshen':
        with BROKER.lock:
            active = BROKER.active
            if active:
                if active.get('purpose', 'login') != 'login':
                    raise HTTPException(409, f'业务验证正在进行，请任务结束后再{action_label}')
                try:
                    BROKER.submit(active['owner'], active['id'], 'cancel')
                except Exception:
                    active['cancelled'].set()
    else:
        target(source).cancel(source)
    deadline = time.monotonic() + timeout
    while auth_busy(source) and time.monotonic() < deadline:
        time.sleep(0.02)
    if auth_busy(source):
        raise HTTPException(409, f'登录认证仍在安全结束，请稍候再{action_label}')


def logout(source,expected,timeout=22):
    validate(source)
    _cancel_login_if_busy(source, '退出', timeout=timeout)
    with operation(source, wait_timeout=1.5), idle_guard(source):
        if expected!=version(source):raise HTTPException(409,'登录状态已变化，请重新点击退出')
        _cancel_login_if_busy(source, '退出', timeout=2.0)
        return disconnect(source,expected,guarded=True)


def _require_platform_operator(request: Request, source: str):
    validate(source)
    if is_shared_source(source):
        return require_shared_auth_manage(request, platform_label(source))
    return require_account(request)


def _require_multi_account_source(source: str) -> None:
    validate(source)
    if not pool.supports_multi_account(source):
        raise HTTPException(400, '该平台为单账号模式，仅风神和商翼支持多账号同时登录')


def _prepare_add_account_sync(source: str, user: dict) -> dict:
    _require_multi_account_source(source)
    _cancel_login_if_busy(source, '添加新账户', timeout=5.0)
    with operation(source, wait_timeout=1.5), idle_guard(source), _source_lock(source):
        _cancel_login_if_busy(source, '添加新账户', timeout=2.0)
        current = status(source, user=user)
        pool.prepare_add_account(source, files(source), current)
        _reset_controller_for_new_account(source)
        return status(source, user=user)


def _activate_account_sync(source: str, slot_id: str, user: dict) -> dict:
    _require_multi_account_source(source)
    _cancel_login_if_busy(source, '切换账户', timeout=5.0)
    with operation(source, wait_timeout=1.5), idle_guard(source), _source_lock(source):
        _cancel_login_if_busy(source, '切换账户', timeout=2.0)
        current = status(source, user=user)
        slot = pool.activate_slot(source, files(source), slot_id, current)
        _apply_slot_to_controller(source, slot)
        return status(source, user=user)


def _remove_account_sync(source: str, slot_id: str, user: dict) -> dict:
    _require_multi_account_source(source)
    _cancel_login_if_busy(source, '移除账户', timeout=5.0)
    with operation(source, wait_timeout=1.5), idle_guard(source), _source_lock(source):
        _cancel_login_if_busy(source, '移除账户', timeout=2.0)
        current = status(source, user=user)
        if current.get('saved'):
            pool.sync_pool_with_status(source, files(source), current)
        was_active, next_slot_id = pool.remove_slot(source, files(source), slot_id)
        if was_active:
            if next_slot_id:
                slot = pool.activate_slot(source, files(source), next_slot_id, {'saved': False})
                _apply_slot_to_controller(source, slot)
            elif any(p.exists() for p in files(source)):
                disconnect(source, version(source), guarded=True)
        return status(source, user=user)


@router.post('/{source}/logout')
async def do_logout(source:str,request:Request):
    _require_platform_operator(request, source)
    data=await request.json()
    if not isinstance(data,dict) or data.get('confirm') is not True or not isinstance(data.get('session_version'),str):raise HTTPException(400,'退出请求无效')
    # Run the bounded wait off the ASGI event loop.
    from starlette.concurrency import run_in_threadpool
    from workspace_context import current_workspace, bind_workspace
    wid = current_workspace()
    def _run():
        with bind_workspace(wid):
            return logout(source, data['session_version'])
    return await run_in_threadpool(_run)


@router.post('/{source}/accounts/prepare-add')
async def do_prepare_add_account(source: str, request: Request):
    user = _require_platform_operator(request, source)
    from starlette.concurrency import run_in_threadpool
    from workspace_context import current_workspace, bind_workspace
    wid = current_workspace()
    def _run():
        with bind_workspace(wid):
            return _prepare_add_account_sync(source, user)
    return await run_in_threadpool(_run)


@router.post('/{source}/accounts/{slot_id}/activate')
async def do_activate_account(source: str, slot_id: str, request: Request):
    user = _require_platform_operator(request, source)
    from starlette.concurrency import run_in_threadpool
    from workspace_context import current_workspace, bind_workspace
    wid = current_workspace()
    def _run():
        with bind_workspace(wid):
            return _activate_account_sync(source, slot_id, user)
    return await run_in_threadpool(_run)


@router.post('/{source}/accounts/{slot_id}/alias')
@router.patch('/{source}/accounts/{slot_id}')
async def do_update_account_alias(source: str, slot_id: str, request: Request):
    user = _require_platform_operator(request, source)
    _require_multi_account_source(source)
    data = await request.json()
    if not isinstance(data, dict):
        raise HTTPException(400, '请求格式无效')
    alias = str(data.get('alias') or '').strip()
    with operation(source):
        pool.update_slot_alias(source, files(source), slot_id, alias)
        return status(source, user=user)


@router.post('/{source}/accounts/check-all')
async def do_check_all_accounts(source: str, request: Request):
    user = _require_platform_operator(request, source)
    _require_multi_account_source(source)
    from starlette.concurrency import run_in_threadpool
    from workspace_context import current_workspace, bind_workspace
    wid = current_workspace()
    def _run():
        with bind_workspace(wid):
            check(source, force=True)
            return status(source, user=user)
    return await run_in_threadpool(_run)


@router.post('/{source}/accounts/{slot_id}/check')
async def do_check_account_slot(source: str, slot_id: str, request: Request):
    user = _require_platform_operator(request, source)
    _require_multi_account_source(source)
    from starlette.concurrency import run_in_threadpool
    from workspace_context import current_workspace, bind_workspace
    wid = current_workspace()
    def _run():
        with bind_workspace(wid):
            probe_slot(source, slot_id)
            return status(source, user=user)
    return await run_in_threadpool(_run)


@router.post('/{source}/accounts/{slot_id}/remove')
async def do_remove_account(source: str, slot_id: str, request: Request):
    user = _require_platform_operator(request, source)
    from starlette.concurrency import run_in_threadpool
    from workspace_context import current_workspace, bind_workspace
    wid = current_workspace()
    def _run():
        with bind_workspace(wid):
            return _remove_account_sync(source, slot_id, user)
    return await run_in_threadpool(_run)


@router.get('/baize/accounts')
def baize_accounts(request: Request):
    if is_shared_source('baize'):
        require_permission(request, 'baize_use', 'shared_auth_manage', any_of=True)
    else:
        require_account(request)
    from baize_accounts import snapshot
    fp_before = version('baize')
    data = snapshot()
    if isinstance(data, dict) and data.get('state') == 'ready':
        with _source_lock('baize'):
            if version('baize') == fp_before:
                pool.enrich_active_slot_identity(
                    'baize',
                    files('baize'),
                    account_label=str(data.get('account_label') or ''),
                    organization=str(data.get('organization') or ''),
                    account_type=str(data.get('account_type') or ''),
                    region_text=str(data.get('region_text') or ''),
                    expected_session_version=fp_before,
                )
    return data


_LAST_WARMUP_AT = 0.0
_WARMUP_LOCK = threading.Lock()


def _background_warmup() -> None:
    import socket
    from auth_browser_runtime import chrome_executable, edge_executable
    try:
        chrome_executable()
        edge_executable()
    except Exception:
        pass
    for host in (
        'madouren.cdevelopment.cn',
        'mdr.lanchengsz.cn',
        'login.dingtalk.com',
        'merchant.shangyiworker.com',
        'b.icp88.com',
    ):
        try:
            socket.getaddrinfo(host, 443)
        except Exception:
            pass


@router.get('/summary')
def get_summary(request: Request):
    user = require_account(request)
    return {
        'statuses': {key: status(key, user=user, nonblocking=True) for key in KEYS},
        'checked_at': datetime.now(timezone.utc).isoformat(),
        'global_config_version': config_version(),
    }


@router.post('/warmup')
def do_warmup(request: Request):
    global _LAST_WARMUP_AT
    require_account(request)
    now = time.monotonic()
    with _WARMUP_LOCK:
        if now - _LAST_WARMUP_AT < 120.0:
            return {'warmed': True, 'cached': True}
        _LAST_WARMUP_AT = now
    threading.Thread(target=_background_warmup, name='platform-auth-warmup', daemon=True).start()
    return {'warmed': True, 'cached': False}


@router.get('/{source}')
def get_status(source: str, request: Request):
    user = require_account(request)
    return status(source, user=user)


@router.post('/{source}/check')
def do_check(source: str, request: Request, deep: bool = False):
    validate(source)
    if is_shared_source(source):
        require_permission(request, f'{source}_use', 'shared_auth_manage', any_of=True)
    else:
        require_account(request)
    return check(source, deep=deep)


@router.post('/{source}/disconnect')
async def do_disconnect(source: str, request: Request):
    _require_platform_operator(request, source)
    data = await request.json()
    if not isinstance(data, dict) or data.get('confirm') is not True: raise HTTPException(400, '请明确确认退出此平台连接')
    return disconnect(source, data.get('session_version'))


@router.post('/{source}/cancel')
def do_cancel(source: str, request: Request):
    _require_platform_operator(request, source)
    if source == 'fengshen':
        if pool.supports_multi_account(source):
            restored = pool.restore_pending_add_if_cancelled(source, files(source))
            if restored is not None:
                _apply_slot_to_controller(source, restored)
                return status(source)
        raise HTTPException(409, '请在风神认证窗口内使用取消按钮；业务任务不会在此被取消')
    target(source).cancel(source)
    if pool.supports_multi_account(source):
        restored = pool.restore_pending_add_if_cancelled(source, files(source))
        if restored is not None:
            _apply_slot_to_controller(source, restored)
    return status(source)
