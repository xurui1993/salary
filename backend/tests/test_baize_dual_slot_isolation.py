from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).parents[1]))
import auth_preflight
import batch_detail
from binding_sources_http import BindingSources
from fengshen_bill import BillCollectionError
from fengshen_http import FengshenHttpClient


class BaizeDualSlotIsolationTests(unittest.TestCase):
    def test_preflight_maps_xiaoxiang_and_shanggou_account_types(self):
        self.assertEqual(auth_preflight.baize_account_type_for_datasets(['xiaoxiang_abnormal_followup']), 'xiaoxiang')
        self.assertEqual(auth_preflight.baize_account_type_for_datasets(['abnormal_followup']), 'shanggou')
        self.assertEqual(auth_preflight.baize_account_type_for_datasets(['payment_binding']), 'shanggou')
        self.assertEqual(
            auth_preflight.baize_account_type_for_datasets(['baize_employees'], explicit='xiaoxiang'),
            'xiaoxiang',
        )
        self.assertIsNone(auth_preflight.baize_account_type_for_datasets(['baize_employees']))

    def test_preflight_blocks_when_target_baize_slot_not_ready(self):
        with patch('baize_accounts.snapshot_for_type', return_value={
            'state': 'login_required',
            'account_type': 'xiaoxiang',
            'message': '商翼（小象超市）尚未登录或会话已失效',
        }) as probe_mock:
            with self.assertRaises(HTTPException) as raised:
                auth_preflight.ensure_ready({'baize'}, baize_account_type='xiaoxiang')
        probe_mock.assert_called_once_with('xiaoxiang', force=False)
        self.assertEqual(raised.exception.status_code, 409)
        entry = raised.exception.detail['platforms'][0]
        self.assertEqual(entry['account_type'], 'xiaoxiang')
        self.assertEqual(entry['label'], '商翼（小象超市）')
        self.assertFalse(entry['ready'])

    def test_xiaoxiang_employees_rejects_missing_region_without_fallback(self):
        class FakeSession:
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass

        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            logs = []
            sources = BindingSources(
                Path(tmp),
                logs.append,
                threading.Event(),
                required_account_type='xiaoxiang',
                use_shared_cache=False,
            )
            with patch('baize_accounts.open_session_for_type',
                       return_value=(FakeSession(), {'account_type': 'xiaoxiang', 'account_label': '徐瑞'})), \
                    patch('binding_sources_http.identity', return_value={'user': {'userRelateId': '1001'}}), \
                    patch('binding_sources_http.query', return_value={'data': [{'id': 1, 'groupName': '深圳高校'}]}):
                with self.assertRaises(BillCollectionError) as raised:
                    sources.employees()
            self.assertIn('未匹配到唯一的“小象超市”区域', str(raised.exception))


class BatchDetailXtopTests(unittest.TestCase):
    def test_export_group_wraps_xtop_params_and_splits_on_rejection(self):
        calls = []

        def fake_download(method, url, target, *, body=None, **kwargs):
            calls.append((method, url, body))
            teams = body['params']['param']['teamIds']
            if len(teams) > 1:
                raise BillCollectionError('平台拒绝导出，请检查登录状态和账单权限')
            target.write_text(
                '日期,骑手ID,团队ID,团队名称,有效完成单\n'
                f'2026-12-28,100{teams[0]},{teams[0]},站点{teams[0]},5\n',
                encoding='utf-8-sig',
            )
            return target

        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            client = Mock(spec=FengshenHttpClient, cancelled=threading.Event())
            client.download_request.side_effect = fake_download
            collector = Mock()
            p1 = SimpleNamespace(city='上海', agency_id='1', start='2026-12-01', end='2026-12-28', month='2026-12')
            p2 = SimpleNamespace(city='广州', agency_id='2', start='2026-12-01', end='2026-12-28', month='2026-12')
            scopes = {
                '上海': (p1, {'11': '站点11'}, {'11': '1'}),
                '广州': (p2, {'22': '站点22'}, {'22': '2'}),
            }
            paths, _, info = batch_detail._export_group(
                client, collector, [p1, p2], scopes, Path(tmp), '批次1', fields=['validCompleteCount']
            )
            self.assertEqual(set(paths.keys()), {'上海', '广州'})
            self.assertEqual(info['rows'], 2)
            self.assertEqual(len(calls), 3)
            for _, _, body in calls:
                self.assertIn('params', body)
                self.assertIn('param', body['params'])


if __name__ == '__main__':
    unittest.main()
