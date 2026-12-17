import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import account_autoswitch
import baize_accounts
import binding_sources_http
import payroll_inputs
from fengshen_bill import BillCollectionError


def _sample_fengshen_state(pending_binding=True):
    return {
        'id': 'batch-shanggou-1',
        'mode': 'fengshen',
        'download_owner': 'download_shared',
        'status': 'pending_download',
        'jobs': [],
        'plan': {
            'city': '三亚',
            'start': '2026-12-01',
            'end': '2026-12-06',
            'month': '2026-12',
            'cycle': '周结',
            'template': '三亚-template.xlsx',
        },
        'items': {
            kind: {'label': label, 'status': 'pending' if (kind != 'payment_binding' or pending_binding) else 'ready'}
            for kind, label in payroll_inputs.LABELS.items()
        },
    }


class ShanggouAutoswitchTests(unittest.TestCase):
    def test_fengshen_payroll_switches_baize_to_shanggou_before_creating_job(self):
        state = _sample_fengshen_state(pending_binding=True)
        manager = MagicMock()
        manager.create.return_value = {'id': 'job-1'}

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / 'batch'
            folder.mkdir()
            with (
                patch.object(baize_accounts, 'snapshot', return_value={'state': 'ready', 'account_type': 'xiaoxiang', 'account_label': '姚奕韩'}),
                patch.object(account_autoswitch, 'ensure_account', return_value={'state': 'ready', 'account_type': 'shanggou', 'account_label': '罗政'}) as mock_ensure,
            ):
                payroll_inputs.start_download(folder, state, manager)

        mock_ensure.assert_called_once()
        args, kwargs = mock_ensure.call_args
        self.assertEqual(args[:2], ('baize', 'shanggou'))
        self.assertEqual(state['baize_account']['account_type'], 'shanggou')
        self.assertNotIn('auth_required', state)
        manager.create.assert_called_once()

    def test_fengshen_payroll_pauses_and_blocks_job_when_shanggou_switch_fails(self):
        state = _sample_fengshen_state(pending_binding=True)
        manager = MagicMock()

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / 'batch'
            folder.mkdir()
            with (
                patch.object(baize_accounts, 'snapshot', return_value={'state': 'ready', 'account_type': 'xiaoxiang'}),
                patch.object(account_autoswitch, 'ensure_account', side_effect=account_autoswitch.AccountSwitchError('未找到可用的闪购账号')),
            ):
                payroll_inputs.start_download(folder, state, manager)

        self.assertEqual(state['status'], 'waiting_materials')
        self.assertEqual(state['auth_required']['source'], 'baize')
        self.assertEqual(state['auth_required']['account_type'], 'shanggou')
        self.assertIn('未找到可用的闪购账号', state['auth_required']['message'])
        manager.create.assert_not_called()

    def test_binding_sources_enforces_shanggou_and_raises_on_switch_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            sources = binding_sources_http.BindingSources(
                Path(tmp),
                log=lambda *a, **kw: None,
                cancelled=threading.Event(),
                required_account_type='shanggou',
                ignore_run_id='run-abc',
            )
            with patch.object(
                account_autoswitch,
                'ensure_account',
                side_effect=account_autoswitch.AccountSwitchError('闪购账号验证未通过'),
            ) as mock_ensure:
                with self.assertRaises(BillCollectionError) as ctx:
                    sources.employees()

        self.assertIn('闪购账号验证未通过', str(ctx.exception))
        mock_ensure.assert_called_once()
        self.assertEqual(mock_ensure.call_args.args[:2], ('baize', 'shanggou'))
        self.assertEqual(mock_ensure.call_args.kwargs.get('ignore_run_id'), 'run-abc')

    def test_binding_sources_without_required_type_does_not_force_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            sources = binding_sources_http.BindingSources(
                Path(tmp),
                log=lambda *a, **kw: None,
                cancelled=threading.Event(),
            )
            with (
                patch.object(account_autoswitch, 'ensure_account') as mock_ensure,
                patch.object(binding_sources_http, 'authenticated', side_effect=RuntimeError('stop-here')),
            ):
                with self.assertRaises(RuntimeError):
                    sources.employees()

        mock_ensure.assert_not_called()

    def test_ensure_account_fast_path_skips_idle_guard_when_already_matched(self):
        with (
            patch.object(account_autoswitch, '_snapshot', return_value={'state': 'ready', 'account_type': 'shanggou'}),
            patch.object(account_autoswitch.control, 'idle_guard', side_effect=AssertionError('should not acquire idle_guard')),
        ):
            result = account_autoswitch.ensure_account('baize', 'shanggou')

        self.assertEqual(result['account_type'], 'shanggou')

    def test_ensure_account_throttles_repeated_busy_logs(self):
        from fastapi import HTTPException
        logs = []
        calls = {'n': 0}

        class _BusyGuard:
            def __enter__(self):
                calls['n'] += 1
                if calls['n'] <= 3:
                    raise HTTPException(409, '资料采集正在进行，请任务结束后再切换账号')
                return self

            def __exit__(self, *args):
                return False

        with (
            patch.object(account_autoswitch, '_snapshot', return_value={'state': 'ready', 'account_type': 'xiaoxiang'}),
            patch.object(account_autoswitch.control, 'idle_guard', return_value=_BusyGuard()),
            patch.object(account_autoswitch, '_switch', return_value={'state': 'ready', 'account_type': 'shanggou'}),
            patch.object(account_autoswitch, '_sleep', lambda *a, **kw: None),
        ):
            result = account_autoswitch.ensure_account('baize', 'shanggou', log=logs.append, wait_timeout=60.0)

        self.assertEqual(result['account_type'], 'shanggou')
        # 连续 3 次 409（都在 30 秒节流窗口内）只应输出 1 条等待日志
        self.assertEqual(len(logs), 1)

    def test_run_payroll_waits_for_shanggou_login_and_resumes_when_ready(self):
        import asyncio
        import json
        from types import SimpleNamespace

        state = _sample_fengshen_state(pending_binding=True)
        state['workflow'] = 'two_step_v1'
        state['input_policy'] = 'readable_delivery_v1'
        attempts = {'n': 0}

        def fake_start(folder, st, manager):
            attempts['n'] += 1
            if attempts['n'] == 1:
                st['status'] = 'waiting_materials'
                st['pause_reason'] = '未找到可用的闪购账号，请先在系统连接中登录闪购账号'
                st['auth_required'] = {
                    'source': 'baize',
                    'account_type': 'shanggou',
                    'message': '未找到可用的闪购账号，请先在系统连接中登录闪购账号',
                }
                return
            st.pop('auth_required', None)
            st.pop('pause_reason', None)
            st['jobs'].append('job-resumed')

        manager = MagicMock()
        manager.get_run.return_value = {'id': 'job-resumed', 'status': 'success', 'phase': 'done', 'progress': 100, 'items': [], 'files': []}

        def fake_collect(folder, st, mgr):
            st['status'] = 'error'
            st['items']['delivery_fee'] = {'label': '配送费', 'status': 'ready', 'file': 'usable/配送费.xlsx'}
            st['items']['payment_binding'] = {'label': '骑手支付绑定', 'status': 'unavailable', 'note': '接口返回空列表'}

        async def run():
            events = []
            with tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp) / 'batch'
                folder.mkdir()
                with (
                    patch.object(payroll_inputs, 'AUTH_WAIT_TIMEOUT_SECONDS', 5.0),
                    patch.object(payroll_inputs, 'AUTH_WAIT_POLL_SECONDS', 0.01),
                    patch.object(payroll_inputs, 'start_download_resumable', side_effect=fake_start),
                    patch.object(payroll_inputs, 'collect_finished', side_effect=fake_collect),
                    patch.object(payroll_inputs, 'save', lambda *a, **kw: None),
                    patch('download_jobs.get_manager', return_value=manager),
                ):
                    async for raw in payroll_inputs._run_payroll(
                        SimpleNamespace(), None, folder, state, threading.Event(),
                        context=('download_shared', 'download_shared'),
                    ):
                        if raw.startswith('data: '):
                            events.append(json.loads(raw[6:]))
            return events

        events = asyncio.run(run())
        self.assertEqual(attempts['n'], 2)
        waiting_events = [
            e['preparation']['execution']
            for e in events
            if e.get('type') == 'payroll_preparation' and (e['preparation'].get('execution') or {}).get('waiting_login')
        ]
        self.assertTrue(waiting_events)
        self.assertEqual(waiting_events[0]['waiting_source'], '商翼（闪购）')
        finish = [e for e in events if e.get('type') == 'finish'][-1]
        self.assertEqual(finish['status'], 'error')
        self.assertIn('骑手支付绑定未就绪', finish['result_msg'])
        self.assertIn('接口返回空列表', finish['result_msg'])

    def test_run_payroll_auth_wait_timeout_preserves_real_reason_without_fake_collect(self):
        import asyncio
        import json
        from types import SimpleNamespace

        state = _sample_fengshen_state(pending_binding=True)
        state['workflow'] = 'two_step_v1'
        state['input_policy'] = 'readable_delivery_v1'

        def fake_start(folder, st, manager):
            st['status'] = 'waiting_materials'
            st['pause_reason'] = '未找到可用的闪购账号，请先在系统连接中登录闪购账号'
            st['auth_required'] = {
                'source': 'baize',
                'account_type': 'shanggou',
                'message': '未找到可用的闪购账号，请先在系统连接中登录闪购账号',
            }

        collect_mock = MagicMock()

        async def run():
            events = []
            with tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp) / 'batch'
                folder.mkdir()
                with (
                    patch.object(payroll_inputs, 'AUTH_WAIT_TIMEOUT_SECONDS', 0.02),
                    patch.object(payroll_inputs, 'AUTH_WAIT_POLL_SECONDS', 0.01),
                    patch.object(payroll_inputs, 'start_download_resumable', side_effect=fake_start),
                    patch.object(payroll_inputs, 'collect_finished', collect_mock),
                    patch.object(payroll_inputs, 'save', lambda *a, **kw: None),
                    patch('download_jobs.get_manager', return_value=MagicMock()),
                ):
                    async for raw in payroll_inputs._run_payroll(
                        SimpleNamespace(), None, folder, state, threading.Event(),
                        context=('download_shared', 'download_shared'),
                    ):
                        if raw.startswith('data: '):
                            events.append(json.loads(raw[6:]))
            return events

        events = asyncio.run(run())
        collect_mock.assert_not_called()
        finish = [e for e in events if e.get('type') == 'finish'][-1]
        self.assertEqual(finish['status'], 'error')
        self.assertIn('等待商翼（闪购）账号登录超时', finish['result_msg'])
        self.assertNotIn('模板或配送费无法读取', finish['result_msg'])

    def test_start_download_checks_state_even_when_account_type_matches(self):
        state = _sample_fengshen_state(pending_binding=True)
        manager = MagicMock()

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / 'batch'
            folder.mkdir()
            with (
                patch.object(baize_accounts, 'snapshot', return_value={'state': 'login_required', 'account_type': 'shanggou', 'account_label': '罗政'}),
                patch.object(account_autoswitch, 'ensure_account', side_effect=account_autoswitch.AccountSwitchError('未找到可用的闪购账号')) as mock_ensure,
            ):
                payroll_inputs.start_download(folder, state, manager)

        mock_ensure.assert_called_once()
        self.assertEqual(state['status'], 'waiting_materials')
        self.assertEqual(state['auth_required']['account_type'], 'shanggou')
        manager.create.assert_not_called()

    def test_payroll_queue_surfaces_finish_error_reason_in_current_action(self):
        import asyncio
        import json
        import payroll_queue

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upload_dir = root / 'uploads' / 'ws1' / 'upload_batch1'
            upload_dir.mkdir(parents=True)
            tpl = upload_dir / '三亚-template.xlsx'
            tpl.write_bytes(b'placeholder')

            async def fake_runner(values, request, context=None):
                yield 'data: ' + json.dumps({
                    'type': 'finish',
                    'status': 'error',
                    'result_msg': '等待商翼（闪购）账号登录超时，请先在系统连接中完成登录后重试',
                }, ensure_ascii=False) + '\n\n'

            queue = payroll_queue.PayrollQueue(root=root, runner=fake_runner, autostart=False)
            with patch('payroll_business.xiaoxiang_template', return_value=False):
                created = queue.enqueue('ws1', 'owner1', str(upload_dir), 'fengshen', {}, 'req_12345678')
            task_id = created[0]['id']
            with queue.connection() as db:
                raw_task = json.loads(db.execute('SELECT body FROM tasks WHERE id=?', (task_id,)).fetchone()['body'])
            asyncio.run(queue._run(raw_task))
            final_task = queue.get('ws1', 'owner1', task_id)

        self.assertEqual(final_task['status'], 'error')
        self.assertEqual(final_task['current_action'], '等待商翼（闪购）账号登录超时，请先在系统连接中完成登录后重试')


if __name__ == '__main__':
    unittest.main()
