import copy
from contextlib import contextmanager
from pathlib import Path
import sys
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from fastapi import HTTPException
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import task_center as center


def request(method='GET', query='', client='127.0.0.1', origin='http://localhost:3000'):
    return Request({'type':'http','method':method,'scheme':'http','path':'/api/workbench/task-center',
        'query_string':query.encode(), 'server':('localhost',3000), 'client':(client,1234),
        'headers':[(b'host',b'localhost:3000'),(b'origin',origin.encode()),(b'content-type',b'application/json')]})


def record(key, status='success', **extra):
    return dict(id=key, status=status, kind='download', cities=['上海'], datasets=['delivery_fee'],
        files=[], created_at='2026-10-30T20:00:00+00:00', member_ids=[key], **extra)


class SharedListTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.rows=[record('a'),record('b','running'),record('c','waiting_manual'),record('d','needs_review')]
        for target, value in [
            ('ROOT', self.root),
            ('collect', lambda _: (copy.deepcopy(self.rows), [])),
            ('require_account', lambda _: {'owner': 'download_shared', 'role': 'admin'}),
        ]:
            mock=patch.object(center,target,value);mock.start();self.addCleanup(mock.stop)

    def test_shared_persistent_hide_restore_keeps_files_and_original_records(self):
        file=self.root/'result.xlsx';file.write_bytes(b'original evidence')
        before=copy.deepcopy(self.rows)
        self.assertEqual(center.visibility({'ids':['a']},request('POST'))['changed'],1)
        self.assertEqual(center.listing(request())['total'],3)
        self.assertEqual(center.listing(request(client='192.168.1.20', query='archived=1'))['records'][0]['id'],'a')
        self.assertEqual(file.read_bytes(),b'original evidence')
        self.assertEqual(self.rows,before)
        self.assertEqual(center.hidden_ids(),{'a'})
        center.visibility({'ids':['a'],'restore':True},request('POST'))
        self.assertEqual(center.listing(request())['total'],4)

    def test_mixed_active_waiting_and_unknown_rejections_are_atomic(self):
        for key in ['b','c','missing']:
            with self.assertRaises(HTTPException):center.visibility({'ids':['a',key]},request('POST'))
            self.assertEqual(center.hidden_ids(),set())

    def test_active_retry_reappears_and_one_group_covers_all_attempts(self):
        self.rows[0]['member_ids']=['a','retry']
        center.visibility({'ids':['a']},request('POST'))
        self.assertNotIn('a',[r['id'] for r in center.listing(request())['records']])
        self.rows[0]['status']='running'
        self.assertIn('a',[r['id'] for r in center.listing(request())['records']])

    def test_stop_then_hide_waits_for_ack_and_can_restore(self):
        def stop(row,_):
            next(r for r in self.rows if r['id']==row['id'])['status']='cancelling'
        with patch.object(center,'stop_record',side_effect=stop):
            center.visibility({'ids':['b'],'stop_first':True},request('POST'))
        self.assertIn('b',[r['id'] for r in center.listing(request())['records']])
        self.assertNotIn('b',center.hidden_ids())
        self.rows[1]['status']='cancelled'
        self.assertNotIn('b',[r['id'] for r in center.listing(request())['records']])
        self.assertIn('b',[r['id'] for r in center.listing(request(query='archived=1'))['records']])
        center.visibility({'ids':['b'],'restore':True},request('POST'))
        self.assertIn('b',[r['id'] for r in center.listing(request())['records']])

    def test_waiting_payroll_can_be_hidden_and_restored(self):
        self.rows.append(record('payroll_x','awaiting_confirmation'))
        center.visibility({'ids':['payroll_x']},request('POST'))
        self.assertNotIn('payroll_x',[r['id'] for r in center.listing(request())['records']])
        center.visibility({'ids':['payroll_x'],'restore':True},request('POST'))
        self.assertIn('payroll_x',[r['id'] for r in center.listing(request())['records']])

    def test_stop_dispatches_to_existing_task_managers(self):
        with patch('payroll_control.stop') as payroll,patch('payroll_inputs.workspace',return_value='shared'),patch('payroll_inputs.account',return_value='user'):
            center.stop_record({'kind':'payroll','batch_id':'batch'},request('POST'))
            payroll.assert_called_once_with('shared','batch','user')
        from unittest.mock import Mock
        manager=Mock();manager.get_run.return_value={'status':'running'};manager.run_owner.return_value='user'
        with patch('download_jobs.get_manager',return_value=manager),patch.object(center,'require_account',return_value={'owner':'user','role':'admin'}):
            for kind in ('download','generate','payroll_source'):
                center.stop_record({'kind':kind,'member_ids':['original','retry']},request('POST'))
        self.assertEqual(manager.cancel.call_count,6)

    def test_new_attempt_is_not_hidden_by_an_old_pending_stop(self):
        with patch.object(center,'stop_record'):
            center.visibility({'ids':['b'],'stop_first':True},request('POST'))
        self.rows[1].update(status='success',member_ids=['b','new-attempt'])
        self.assertIn('b',[r['id'] for r in center.listing(request())['records']])

    def test_completed_retry_between_polls_reappears(self):
        center.visibility({'ids':['a']},request('POST'))
        self.rows[0]['member_ids'].append('new-successful-retry')
        self.assertIn('a',[r['id'] for r in center.listing(request())['records']])
        self.assertEqual(center.listing(request(query='archived=1'))['total'],0)
        self.rows[0]['status']='success'
        self.assertIn('a',[r['id'] for r in center.listing(request())['records']])

    def test_server_paging_search_dates_and_filters(self):
        self.rows=[record(f'{i:03}') for i in range(45)]
        result=center.listing(request(),page=2)
        self.assertEqual((len(result['records']),result['total'],result['pages'],result['page']),(20,45,3,2))
        self.assertEqual(center.listing(request(query='from=2026-10-31&to=2026-10-31'))['total'],45)
        self.assertEqual(center.listing(request(query='q=000'))['total'],1)
        self.assertEqual(center.listing(request(query='system=lanorange'))['total'],0)
        self.assertEqual(center.listing(request(query='system=lanorange'))['counts']['all'],0)
        self.assertEqual(len(center.organize_preview(request())['records']),45)

    def test_write_origin_and_remote_open_are_rejected(self):
        with self.assertRaises(HTTPException) as error:center.visibility({'ids':['a']},request('POST',origin='http://evil.invalid'))
        self.assertEqual(error.exception.status_code,403)
        with self.assertRaises(HTTPException) as error:center.open_directory({},request('POST',client='192.168.1.20'))
        self.assertEqual(error.exception.status_code,403)

    def test_open_only_resolved_directory_no_user_supplied_path(self):
        folder=self.root/'allowed';folder.mkdir()
        with patch.object(center,'directory',return_value=folder),patch.object(center.os,'startfile',create=True) as opened,patch.object(center.os,'name','nt'):
            res = center.open_directory({},request('POST'))
            self.assertTrue(res['opened'])
            opened.assert_called_once_with(str(folder))
            with self.assertRaises(HTTPException):center.open_directory({'path':'C:/arbitrary'},request('POST'))

    def test_directory_falls_back_when_task_has_no_published_delivery(self):
        from unittest.mock import Mock
        run_folder = self.root / 'run_fallback'
        run_folder.mkdir()
        fake_manager = Mock()
        fake_manager.deliveries.directory.return_value = None
        fake_manager.publish_delivery.side_effect = RuntimeError('暂无可发布结果')
        fake_manager._run_directory.return_value = run_folder
        fake_manager.run_owner.return_value = 'download_shared'
        with patch('download_jobs.get_manager', return_value=fake_manager), \
             patch('download_records.get_record', return_value=record('failed_1', status='error')):
            resolved = center.directory(request(), 'failed_1')
            self.assertEqual(resolved, run_folder)

    def test_module_fengshen_includes_generate_records(self):
        rows = [
            record('dl_1'),
            {**record('gen_1'), 'kind': 'generate', 'datasets': ['payment_binding']},
            {**record('gen_2'), 'kind': 'generate', 'datasets': ['abnormal_riders'], 'cities': ['全部城市']},
            {**record('mdr_1'), 'datasets': ['lcmdr_part_price'], 'cities': ['深圳']},
        ]
        fengshen, _ = center.select_records(rows, set(), {'module': 'fengshen'})
        self.assertEqual(sorted(r['id'] for r in fengshen), ['dl_1', 'gen_1', 'gen_2'])
        mdr, _ = center.select_records(rows, set(), {'module': 'lanorange_mdr'})
        self.assertEqual([r['id'] for r in mdr], ['mdr_1'])

    def test_stopped_status_tab_counts_and_filtering(self):
        rows = [
            record('ok_1', 'success'),
            record('run_1', 'running'),
            record('err_1', 'error'),
            record('cancel_1', 'cancelled'),
            record('stop_1', 'stopped'),
        ]
        all_rows, counts = center.select_records(rows, set(), {})
        self.assertEqual(len(all_rows), 5)
        self.assertEqual(counts['all'], 5)
        self.assertEqual(counts['active'], 1)
        self.assertEqual(counts['attention'], 1)
        self.assertEqual(counts['success'], 1)
        self.assertEqual(counts['stopped'], 2)
        stopped_rows, _ = center.select_records(rows, set(), {'status': 'stopped'})
        self.assertEqual(sorted(r['id'] for r in stopped_rows), ['cancel_1', 'stop_1'])

    def test_delete_tasks_rejects_active_and_dispatches_to_managers(self):
        from unittest.mock import Mock
        # Active tasks must return 409
        with self.assertRaises(HTTPException) as err:
            center.delete_tasks({'ids': ['b'], 'delete_files': True}, request('POST'))
        self.assertEqual(err.exception.status_code, 409)

        # Cross-origin write rejected
        with self.assertRaises(HTTPException) as err:
            center.delete_tasks({'ids': ['a'], 'delete_files': True}, request('POST', origin='http://evil.invalid'))
        self.assertEqual(err.exception.status_code, 403)

        # Hide first, then permanently delete download records
        center.visibility({'ids': ['a']}, request('POST'))
        self.assertIn('a', center.hidden_ids())

        dl_manager = Mock()
        store = Mock()
        with patch('download_jobs.get_manager', return_value=dl_manager), \
             patch('delivery_store.project_store', return_value=store), \
             patch.object(center, 'require_account', return_value={'owner': 'user1', 'role': 'user'}):
            result = center.delete_tasks({'ids': ['a'], 'delete_files': False}, request('POST'))

        self.assertEqual(result['deleted'], 1)
        self.assertIs(result['delete_files'], False)
        dl_manager.purge_runs.assert_called_once_with('user1', ['a'], delete_files=False)
        self.assertNotIn('a', center.hidden_ids())


class PayrollDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder=Path(self.temp.name)/'payroll'
        self.folder.mkdir()
        self.batch='a'*32
        self.record_id='payroll_'+self.batch

    def resolve(self,state):
        with patch.object(center,'collect',return_value=([],[])), \
             patch('download_accounts.require_account',return_value={'owner':'download_shared','role':'user'}), \
             patch('payroll_inputs.workspace',return_value='shared'), \
             patch('payroll_inputs.load',return_value=(self.folder,state)), \
             patch('payroll_inputs.publish_result',return_value=self.folder/'published') as publish:
            result=center.directory(request(),self.record_id)
        return result,publish

    def test_completed_batch_opens_without_task_center_payroll_record(self):
        state={'id':self.batch,'status':'calculated','result':{'output':str(self.folder/'out')}}
        result,publish=self.resolve(state)
        self.assertEqual(result,self.folder/'published')
        publish.assert_called_once_with('shared',self.folder,state)

    def test_unfinished_or_missing_result_is_rejected(self):
        for state in ({'id':self.batch,'status':'ready','result':{}},
                      {'id':self.batch,'status':'calculated','result':{}}):
            with self.assertRaises(HTTPException) as error:
                self.resolve(state)
            self.assertEqual(error.exception.status_code,404)


class PerformanceOptimizationTests(unittest.TestCase):
    def test_collect_singleflight_coalesces_concurrent_fresh_requests(self):
        import threading
        import time
        calls = 0
        started = threading.Event()
        release = threading.Event()

        def slow_collect(_req):
            nonlocal calls
            calls += 1
            started.set()
            release.wait(2.0)
            return ([record('r1', 'running')], [])

        center._invalidate_cache()
        results = []
        errors = []

        def worker():
            try:
                results.append(center.collect(request(query='fresh=1'), force_fresh=True))
            except Exception as exc:
                errors.append(exc)

        with patch.object(center, '_collect_records', side_effect=slow_collect):
            threads = [threading.Thread(target=worker) for _ in range(3)]
            threads[0].start()
            self.assertTrue(started.wait(1.0))
            threads[1].start()
            threads[2].start()
            time.sleep(0.05)
            release.set()
            for t in threads:
                t.join(3.0)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 3)
        self.assertEqual(calls, 1)

    def test_delivery_store_batch_locations_and_version_bump(self):
        from delivery_store import DeliveryStore
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            store = DeliveryStore(root / 'deliveries.sqlite3', root / 'outputs')
            v0 = store._version
            src = root / 'a.xlsx'
            src.write_bytes(b'hello')
            folder = store.publish('task1', '2027-01-02T01:02:03+00:00', '测试', [
                {'run_id': 'run1', 'id': 'f1', 'path': str(src), 'city': '三亚', 'name': 'a.xlsx'}
            ])
            self.assertGreater(store._version, v0)
            batch = store.all_artifact_locations()
            self.assertEqual(batch.get(('run1', 'f1')), store.location('run1', 'f1'))
            self.assertEqual(batch.get(('run1', 'f1')).parent, folder)

    def test_request_workspace_scope_caches_account_in_request_state(self):
        import download_accounts as da
        req = request()
        fake_user = {'id': 'u1', 'username': 'host_admin', 'role': 'admin', 'owner': 'download_shared', 'effective_workspace': 'download_shared'}
        fake_store = SimpleNamespace(
            session_user=lambda *a, **kw: None,
            ensure_host_admin=unittest.mock.Mock(return_value=fake_user),
        )
        with patch.object(da, 'get_account_store', return_value=fake_store), \
             patch.object(da, 'is_host_machine_request', return_value=True):
            with da.request_workspace_scope(req):
                u1 = da.optional_account(req)
                u2 = da.optional_account(req)
        self.assertEqual(u1, fake_user)
        self.assertEqual(u2, fake_user)
        self.assertEqual(fake_store.ensure_host_admin.call_count, 1)


if __name__=='__main__':unittest.main()
