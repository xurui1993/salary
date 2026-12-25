import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import payroll_inputs as inputs


class SkipPaymentBindingTests(unittest.TestCase):
    def _make_state(self, *, skip_baize=False, force_refresh=False):
        state = {
            'id': 'batch_test_skip',
            'mode': 'fengshen',
            'status': 'pending_download',
            'download_owner': 'download_shared',
            'input_policy': 'readable_delivery_v1',
            'plan': {
                'city': '三亚',
                'agency_id': '31030156',
                'start': '2026-12-01',
                'end': '2026-12-15',
                'month': '2026-12',
                'cycle': '半月结',
                'template': '三亚-template.xlsx',
                'applicants': 2,
            },
            'items': {
                kind: {'label': label, 'status': 'pending'}
                for kind, label in inputs.LABELS.items()
            },
            'jobs': [],
        }
        if skip_baize:
            state['skip_baize'] = True
        if force_refresh:
            state['force_refresh_binding'] = True
        return state

    def test_start_download_omits_payment_binding_when_skip_baize_even_if_item_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / 'download_shared' / 'batch_test_skip'
            folder.mkdir(parents=True, exist_ok=True)
            state = self._make_state(skip_baize=True)

            created_configs = []

            class FakeManager:
                def create(self, owner, config, request_id=None):
                    created_configs.append(dict(config))
                    return {'id': 'run_001'}

            with patch('payroll_inputs.save'), patch(
                'baize_accounts.snapshot', side_effect=AssertionError('should not check baize when skip_baize=True')
            ):
                inputs.start_download(folder, state, FakeManager())

            self.assertEqual(len(created_configs), 1)
            self.assertNotIn('payment_binding', created_configs[0]['datasets'])
            self.assertEqual(state['items']['payment_binding']['status'], 'omitted')

    def test_run_payroll_in_slot_skip_vs_force_refresh_mutual_exclusion(self):
        cases = [
            (True, False, True, False, 'omitted'),
            (False, True, False, True, 'pending'),
            (True, True, True, False, 'omitted'),
            (False, False, False, False, 'pending'),
        ]
        for skip_flag, force_flag, exp_skip, exp_force, exp_pb_status in cases:
            with self.subTest(skip=skip_flag, force=force_flag):
                state = self._make_state()
                saved_states = []

                async def fake_run_payroll(config, request, folder, st, event, context=None):
                    yield 'data: {"type":"done"}\n\n'

                config = SimpleNamespace(
                    payrollSourceMode='fengshen',
                    payrollPreparationId='',
                    sourcePath='dummy',
                    payrollMatchMode='id_only',
                    payrollExcludeSeparation=True,
                    payrollSkipPaymentBinding=skip_flag,
                    payrollForceRefreshBinding=force_flag,
                )

                with tempfile.TemporaryDirectory() as tmp:
                    folder = Path(tmp)
                    with patch('payroll_inputs.create', return_value=(folder, state)), \
                         patch('payroll_inputs.load', return_value=(folder, state)), \
                         patch('payroll_inputs.save', side_effect=lambda f, s: saved_states.append(dict(s))), \
                         patch('payroll_inputs._run_payroll', side_effect=fake_run_payroll), \
                         patch('payroll_control.reconcile'), \
                         patch('payroll_control.acquire', return_value=object()), \
                         patch('payroll_control.release'):
                        async def drain():
                            return [ev async for ev in inputs._run_payroll_in_slot(
                                config, None, context=('download_shared', 'download_shared')
                            )]
                        asyncio.run(drain())

                self.assertEqual(bool(state.get('skip_baize')), exp_skip)
                self.assertEqual(bool(state.get('force_refresh_binding')), exp_force)
                self.assertEqual(state['items']['payment_binding']['status'], exp_pb_status)

    def _make_xiaoxiang_state(self, *, skip_baize=True):
        state = {
            'id': 'batch_xx_skip',
            'mode': 'xiaoxiang',
            'workflow': 'two_step_v1',
            'status': 'pending_download',
            'download_owner': 'download_shared',
            'plan': {
                'city': '小象',
                'agency_id': '',
                'start': '2026-10-19',
                'end': '2026-10-25',
                'month': '2026-10',
                'cycle': '周结',
                'template': '小象-template.xlsx',
                'applicants': 3,
            },
            'items': {
                'delivery_fee': {'label': '日维度骑手分析', 'status': 'pending', 'files': []},
                'rider_orders': {'label': '骑手订单明细', 'status': 'pending', 'files': []},
                'rider_archive': {'label': '骑手档案', 'status': 'pending', 'files': []},
                'lanorange_part_price': {'label': '价格档案', 'status': 'pending', 'files': []},
                'lcmdr_archive': {'label': '蓝橙员工档案', 'status': 'pending', 'files': []},
                'payment_binding': {'label': '商翼绑定', 'status': 'pending'},
            },
            'jobs': [],
        }
        if skip_baize:
            state['skip_baize'] = True
        return state

    def test_start_xiaoxiang_download_skips_baize_auth_and_job_when_skip_baize(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / 'download_shared' / 'batch_xx_skip'
            folder.mkdir(parents=True, exist_ok=True)
            state = self._make_xiaoxiang_state(skip_baize=True)

            created_datasets = []

            class FakeManager:
                def create(self, owner, config, request_id=None):
                    created_datasets.extend(config.get('datasets', []))
                    return {'id': f'run_{len(created_datasets)}'}

            with patch('payroll_inputs.save'), \
                 patch('baize_accounts.snapshot', side_effect=AssertionError('should not check baize when skip_baize=True')), \
                 patch('account_autoswitch.ensure_account', side_effect=AssertionError('should not switch baize when skip_baize=True')):
                inputs.start_xiaoxiang_download(folder, state, FakeManager())

            self.assertNotIn('baize_employees', created_datasets)
            self.assertEqual(state['items']['payment_binding']['status'], 'omitted')

    def test_collect_xiaoxiang_keeps_payment_binding_omitted_and_ready_when_skip_baize(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / 'download_shared' / 'batch_xx_skip'
            (folder / 'input').mkdir(parents=True, exist_ok=True)
            src_dir = Path(tmp) / 'sources'
            src_dir.mkdir(parents=True, exist_ok=True)

            datasets = [
                ('job_1', 'rider_daily', '日维度骑手分析.xlsx'),
                ('job_2', 'rider_order_detail', '骑手订单明细.xlsx'),
                ('job_3', 'rider_archive', '灯塔骑手档案.xlsx'),
                ('job_4', 'lcmdr_part_price', '价格档案.xlsx'),
                ('job_5', 'lcmdr_archive', '蓝橙档案.xlsx'),
            ]
            runs = {}
            files = {}
            for job_id, ds, name in datasets:
                p = src_dir / name
                p.write_bytes(b'dummy')
                fid = f'f_{job_id}'
                runs[job_id] = {
                    'items': [{'dataset': ds, 'status': 'success'}],
                    'files': [{'id': fid, 'dataset': ds, 'name': name}],
                }
                files[(job_id, fid)] = p

            state = self._make_xiaoxiang_state(skip_baize=True)
            state['jobs'] = [job_id for job_id, _, _ in datasets]
            state['items']['payment_binding'] = {
                'label': '商翼绑定',
                'status': 'omitted',
                'note': '已按选项跳过支付绑定',
            }

            class FakeManager:
                def get_run(self, owner, job_id):
                    return runs[job_id]

                def get_file(self, owner, job_id, file_id):
                    return files[(job_id, file_id)], None

            with patch('payroll_inputs.save'):
                inputs.collect_xiaoxiang(folder, state, FakeManager())

            self.assertEqual(state['items']['payment_binding']['status'], 'omitted')
            self.assertEqual(state['status'], 'ready')


if __name__ == '__main__':
    unittest.main()
