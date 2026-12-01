from contextlib import nullcontext
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import account_autoswitch as autoswitch


SHA = {'xiaoxiang': 'acct_x', 'shanggou': 'acct_s'}


def snapshot(account_type, label='测试账号', state='ready'):
    return {'state': state, 'account_type': account_type, 'account_label': label}


def manifest(active, slots):
    return {'active_slot_id': active, 'pending_new_slot': False, 'accounts': slots}


SLOT_X = {'slot_id': 'acct_x', 'account_type': 'xiaoxiang', 'state': 'ready',
          'account_label': '姚奕韩', 'updated_at': '2026-11-27T05:42:01+00:00'}
SLOT_S = {'slot_id': 'acct_s', 'account_type': 'shanggou', 'state': 'ready',
          'account_label': '罗政', 'updated_at': '2026-11-30T02:16:49+00:00'}


class EnsureAccountTest(unittest.TestCase):
    def setUp(self):
        self.patches = [
            patch.object(autoswitch, 'SOURCE', 'baize'),
            patch.object(autoswitch.control, 'idle_guard', return_value=nullcontext()),
            patch.object(autoswitch.control, 'files', return_value=[Path('baize.dpapi')]),
            patch.object(autoswitch.control, 'status', return_value={'saved': True}),
            patch.object(autoswitch.control, '_apply_slot_to_controller', return_value=None),
            patch.object(autoswitch.pool, '_slot_has_primary_files', return_value=True),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def _run(self, snapshots, slots, active='acct_s', activate=None):
        with patch.object(autoswitch, '_snapshot', side_effect=list(snapshots)), \
                patch.object(autoswitch.pool, 'load_manifest',
                             return_value=manifest(active, slots)), \
                patch.object(autoswitch.pool, 'activate_slot',
                             side_effect=activate or (lambda *args: args[2])):
            return autoswitch.ensure_account('baize', 'xiaoxiang', wait_timeout=0.1)

    def test_already_matched_returns_without_switching(self):
        with patch.object(autoswitch.pool, 'activate_slot') as activate:
            value = self._run([snapshot('xiaoxiang')], [SLOT_X, SLOT_S])
        self.assertEqual(value['account_type'], 'xiaoxiang')
        activate.assert_not_called()

    def test_switches_to_matching_slot_and_verifies(self):
        calls = []

        def activate(source, files, slot_id, status):
            calls.append(slot_id)
            return SLOT_X

        value = self._run([snapshot('shanggou', '罗政'), snapshot('xiaoxiang', '姚奕韩')],
                          [SLOT_S, SLOT_X], activate=activate)
        self.assertEqual(value['account_type'], 'xiaoxiang')
        self.assertEqual(calls, ['acct_x'])

    def test_rolls_back_when_verification_fails(self):
        calls = []

        def activate(source, files, slot_id, status):
            calls.append(slot_id)
            return next(slot for slot in (SLOT_X, SLOT_S) if slot['slot_id'] == slot_id)

        with self.assertRaises(autoswitch.AccountSwitchError) as ctx:
            self._run([snapshot('shanggou', '罗政'), snapshot('shanggou', '罗政')],
                      [SLOT_S, SLOT_X], active='acct_s', activate=activate)
        self.assertIn('验证未通过', str(ctx.exception))
        self.assertEqual(calls, ['acct_x', 'acct_s'])

    def test_missing_candidate_raises(self):
        with patch.object(autoswitch.pool, 'activate_slot') as activate:
            with self.assertRaises(autoswitch.AccountSwitchError) as ctx:
                self._run([snapshot('shanggou')], [SLOT_S])
        self.assertIn('未找到可用的小象超市账号', str(ctx.exception))
        activate.assert_not_called()

    def test_busy_platform_waits_then_switches(self):
        guards = [HTTPException(409, '当前有排队或运行中的任务'), nullcontext()]
        with patch.object(autoswitch.control, 'idle_guard', side_effect=guards), \
                patch.object(autoswitch, '_sleep', return_value=None):
            value = self._run([snapshot('shanggou'), snapshot('xiaoxiang')],
                              [SLOT_X, SLOT_S])
        self.assertEqual(value['account_type'], 'xiaoxiang')

    def test_activation_session_invalid_is_not_retried_as_busy(self):
        def activate(*args):
            raise HTTPException(409, '该账户本地会话已失效，请重新登录')

        with self.assertRaises(autoswitch.AccountSwitchError) as ctx:
            self._run([snapshot('shanggou')], [SLOT_X, SLOT_S], activate=activate)
        self.assertIn('会话已失效', str(ctx.exception))

    def test_busy_platform_times_out(self):
        with patch.object(autoswitch.control, 'idle_guard',
                          side_effect=lambda *a, **k: (_ for _ in ()).throw(
                              HTTPException(409, '当前有排队或运行中的任务'))), \
                patch.object(autoswitch, '_sleep', return_value=None):
            with self.assertRaises(autoswitch.AccountSwitchError) as ctx:
                self._run([snapshot('shanggou')], [SLOT_X, SLOT_S])
        self.assertIn('正被其他任务占用', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()