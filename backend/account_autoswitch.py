"""按任务所需账号类型自动切换共享平台账号（当前仅商翼）。

小象自动核算要求商翼登录的是小象超市账号；账号池已按 slot 保存多套
加密会话，这里在任务开始前自动激活匹配的 slot，并在验证失败时回滚，
避免人工在两个账号之间来回切换。
"""
from __future__ import annotations

import time

from fastapi import HTTPException

import platform_account_pool as pool
import platform_auth_control as control

SOURCE = 'baize'
LABELS = {'xiaoxiang': '小象超市账号', 'shanggou': '闪购账号'}
IDLE_POLL_SECONDS = 2.0


class AccountSwitchError(Exception):
    """自动切换失败；调用方据此暂停任务并提示用户完成认证。"""


def _check(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise AccountSwitchError('任务已取消，未切换商翼账号')


def _sleep(seconds, cancelled):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        _check(cancelled)
        time.sleep(0.2)


def _snapshot():
    import baize_accounts
    return baize_accounts.snapshot(force=True)


def _matched(account, account_type):
    return account.get('state') == 'ready' and account.get('account_type') == account_type


def _slot_files_ready(files, slot_id):
    return pool._slot_has_primary_files(SOURCE, files, slot_id)


def ensure_account(source, account_type, log=None, cancelled=None, wait_timeout=600.0, ignore_run_id=None):
    """确保平台当前激活的是指定类型的账号；必要时自动切换并验证。

    平台正被其他任务占用时排队等待（不直接失败），超时才报错。
    返回切换后（或原本已匹配）的账号快照。
    """
    if source != SOURCE:
        raise AccountSwitchError('暂不支持自动切换该平台账号')
    label = LABELS.get(account_type, account_type)
    log = log or (lambda message, *args, **kwargs: None)
    _check(cancelled)
    # 当前账号经核验已匹配目标类型时无需切槽，直接放行，避免在持锁任务内触发 idle_guard 自死锁。
    current = _snapshot()
    if _matched(current, account_type):
        return current
    deadline = time.monotonic() + wait_timeout
    last_wait_log = 0.0
    while True:
        _check(cancelled)
        try:
            guard = control.idle_guard(source, ignore_run_id=ignore_run_id) if ignore_run_id else control.idle_guard(source)
            with guard:
                try:
                    return _switch(source, account_type, label, log, cancelled)
                except HTTPException as exc:
                    # 槽位会话失效等切换失败直接暴露给调用方，不当作平台忙重试。
                    raise AccountSwitchError(str(exc.detail or exc)) from None
        except HTTPException as exc:
            if exc.status_code != 409:
                raise AccountSwitchError(str(exc.detail or exc)) from None
            now = time.monotonic()
            if now >= deadline:
                raise AccountSwitchError('商翼账号正被其他任务占用，请任务结束后重新发起') from None
            if last_wait_log == 0.0 or now - last_wait_log >= 30.0:
                log('[账号] {}；等待空闲后自动切换{}'.format(exc.detail, label))
                last_wait_log = now
            _sleep(IDLE_POLL_SECONDS, cancelled)


def _switch(source, account_type, label, log, cancelled):
    current = _snapshot()
    if _matched(current, account_type):
        return current
    files = control.files(source)
    manifest = pool.load_manifest(source, files)
    candidates = [slot for slot in manifest.get('accounts') or []
                  if isinstance(slot, dict)
                  and slot.get('account_type') == account_type
                  and slot.get('state') in ('ready', 'partial')
                  and isinstance(slot.get('slot_id'), str)
                  and _slot_files_ready(files, slot['slot_id'])]
    if not candidates:
        raise AccountSwitchError('未找到可用的{}，请先在系统连接中登录{}'.format(label, label))
    candidates.sort(key=lambda slot: (slot.get('state') == 'ready', slot.get('updated_at') or ''),
                    reverse=True)
    target = candidates[0]
    previous = manifest.get('active_slot_id')
    name = str(target.get('account_label') or '').strip()
    log('[账号] 当前商翼为{}{}，正在自动切换到{}'.format(
        current.get('account_type') or '未知类型账号',
        '（{}）'.format(current.get('account_label')) if current.get('account_label') else '',
        '{}「{}」'.format(label, name) if name else label))
    _check(cancelled)
    slot = pool.activate_slot(source, files, target['slot_id'], control.status(source))
    control._apply_slot_to_controller(source, slot)
    verify = _snapshot()
    if _matched(verify, account_type):
        log('[账号] 已自动切换并验证{}完成'.format('{}「{}」'.format(label, name) if name else label))
        return verify
    if previous and previous != target['slot_id']:
        try:
            back = pool.activate_slot(source, files, previous, control.status(source))
            control._apply_slot_to_controller(source, back)
            log('[账号] {}验证未通过，已切回原账号'.format(label))
        except Exception as exc:  # 回滚失败时保留现场，交给用户重新认证
            log('[账号] 自动切回原账号失败（{}），请在系统连接中确认当前账号'.format(type(exc).__name__))
    raise AccountSwitchError('{}验证未通过，请在右下角通知中完成商翼认证后重新发起任务'.format(label))