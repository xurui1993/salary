import copy
import threading
import unittest
from unittest.mock import patch
from fastapi import HTTPException
import station_directory as directory


class DirectoryTests(unittest.TestCase):
    def test_payroll_loads_only_requested_city_without_starting_a_full_scan(self):
        with patch('deduction_stations.catalog',side_effect=self.provider) as calls,patch.object(directory,'snapshot',side_effect=AssertionError('must not scan all cities')):
            data=directory.ready_directory('fengshen','测试城')
            self.assertEqual(data['cities'][0]['station_count'],2);calls.assert_called_once_with('fengshen','测试城')
            directory.ready_directory('fengshen','测试城');self.assertEqual(calls.call_count,1)
    def test_refresh_preserves_verified_requested_city_until_replacement_is_ready(self):
        with patch('deduction_stations.catalog',side_effect=self.provider):self.scan()
        entered=threading.Event();release=threading.Event()
        def slow(platform,city=''):
            if city:entered.set();release.wait(3)
            return self.provider(platform,city)
        with patch('deduction_stations.catalog',side_effect=slow):
            directory.snapshot('fengshen',True);self.assertTrue(entered.wait(2))
            try:
                data=directory.ready_directory('fengshen','测试城');self.assertEqual(data['cities'][0]['status'],'ready');self.assertEqual(data['cities'][0]['station_count'],2)
            finally:release.set()
            worker=directory._workers.get('fengshen')
            if worker:worker.join(3)
    def test_requested_city_login_failure_is_actionable_and_does_not_fake_zero(self):
        from parttime_source import SourceError
        with patch('deduction_stations.catalog',side_effect=HTTPException(401,'login')):
            with self.assertRaisesRegex(SourceError,'登录'):directory.ready_directory('fengshen','测试城')
    def setUp(self):
        directory._states.clear();directory._workers.clear()
        self.version='account-a'
        self.patch=patch.object(directory,'_version',side_effect=lambda _:self.version);self.patch.start();self.addCleanup(self.patch.stop)
    def scan(self,platform='fengshen',refresh=False):
        directory.snapshot(platform,refresh)
        with directory._lock: worker=directory._workers.get(platform)
        if worker:worker.join(3);self.assertFalse(worker.is_alive())
        return directory.snapshot(platform)
    def provider(self,platform,city=''):
        return {'cities':[{'id':'001','name':'测试城'}], 'stations':[] if not city else [
            {'id':'0001','name':'同名','city':'测试城','city_id':'001','platform':platform},
            {'id':'0002','name':'同名','city':'测试城','city_id':'001','platform':platform}]}
    def test_count_uses_ids_not_names_and_reads_return_copies(self):
        with patch('deduction_stations.catalog',side_effect=self.provider) as calls:
            data=self.scan();self.assertEqual(data['cities'][0]['station_count'],2);self.assertEqual(calls.call_count,2)
            data['cities'][0]['station_count']=999
            self.assertEqual(directory.snapshot('fengshen')['cities'][0]['station_count'],2)
            self.assertEqual(calls.call_count,2)
    def test_expired_or_new_account_never_exposes_old_station_choices(self):
        with patch('deduction_stations.catalog',side_effect=self.provider):self.scan()
        gate=threading.Event()
        def slow(*args):gate.wait(2);return self.provider(*args)
        self.version='account-b'
        with patch('deduction_stations.catalog',side_effect=slow):
            data=directory.snapshot('fengshen');self.assertEqual(data['stations'],[]);self.assertEqual(data['session_version'],'account-b')
            gate.set()
            with directory._lock:worker=directory._workers.get('fengshen')
            if worker:worker.join(3)
    def test_auth_error_has_unknown_count_never_fake_zero(self):
        with patch('deduction_stations.catalog',side_effect=HTTPException(401,'login')):
            data=self.scan();self.assertEqual(data['status'],'unavailable');self.assertFalse(data['cities'])
    def test_same_account_refresh_does_not_append_duplicate_stations(self):
        with patch('deduction_stations.catalog',side_effect=self.provider):
            self.scan();data=self.scan(refresh=True);self.assertEqual(len(data['stations']),2)
    def test_lighthouse_catalog_is_one_request_and_preserves_zero_station_city(self):
        value={'cities':[{'id':'001','name':'甲'},{'id':'002','name':'乙'}], 'stations':[{'id':'1','name':'站','city':'甲','city_id':'001','platform':'xiaoxiang'}]}
        with patch('deduction_stations.catalog',return_value=value) as calls:
            data=self.scan('xiaoxiang');self.assertEqual(calls.call_count,1)
            self.assertEqual([c['station_count'] for c in data['cities']],[1,0])
    def test_xiaoxiang_pseudo_city_reads_whole_account_directory(self):
        value={'cities':[{'id':'001','name':'甲'},{'id':'002','name':'乙'}],
               'stations':[{'id':'1','name':'一站','city':'甲','city_id':'001','platform':'xiaoxiang'},
                           {'id':'2','name':'二站','city':'乙','city_id':'002','platform':'xiaoxiang'}]}
        with patch('deduction_stations.catalog',return_value=value) as calls:
            directory.snapshot('xiaoxiang')
            with directory._lock: worker=directory._workers.get('xiaoxiang')
            if worker: worker.join(3)
            directory.ready_directory('xiaoxiang','小象')
            data=directory.snapshot('xiaoxiang')
        calls.assert_called_once_with('xiaoxiang')
        self.assertEqual([c['status'] for c in data['cities']],['ready','ready'])
        self.assertEqual(len(data['stations']),2)
    def test_xiaoxiang_task_wait_finishes_after_background_sync(self):
        calls=[]
        def fake_snapshot(platform,refresh=False):
            calls.append((platform,refresh))
            if len(calls)<3:
                return {'platform':'xiaoxiang','status':'loading','cities':[],'stations':[]}
            return {'platform':'xiaoxiang','status':'ready','cities':[{'id':'1','name':'甲','status':'ready','station_count':1}],'stations':[{'id':'1','name':'一站','city':'甲','city_id':'1','platform':'xiaoxiang'}]}
        with patch.object(directory,'snapshot',side_effect=fake_snapshot),patch.object(directory.time,'sleep',lambda _:None):
            data=directory.wait_xiaoxiang_directory(timeout=5)
        self.assertEqual(data['status'],'ready')
        self.assertTrue(calls[1][1])
    def test_xiaoxiang_task_wait_timeout_keeps_materials_and_is_actionable(self):
        from parttime_source import SourceError
        loading={'platform':'xiaoxiang','status':'loading','cities':[],'stations':[]}
        clock={'t':0.0}
        def now():return clock['t']
        def sleep(seconds):clock['t']+=seconds
        with patch.object(directory,'snapshot',return_value=loading),patch.object(directory.time,'monotonic',side_effect=now),patch.object(directory.time,'sleep',side_effect=sleep):
            with self.assertRaisesRegex(SourceError,'仍在同步'):
                directory.wait_xiaoxiang_directory(timeout=1)
    def test_xiaoxiang_task_wait_retries_transient_unavailable(self):
        replies=[
            {'platform':'xiaoxiang','status':'loading','cities':[],'stations':[],'message':''},
            {'platform':'xiaoxiang','status':'unavailable','cities':[],'stations':[],'message':'此平台正在检测或切换，请稍候'},
            {'platform':'xiaoxiang','status':'ready','cities':[{'id':'1','name':'甲','status':'ready','station_count':1}],'stations':[{'id':'1','name':'一站','city':'甲','city_id':'1','platform':'xiaoxiang'}],'message':''},
        ]
        def fake_snapshot(platform,refresh=False):return replies.pop(0) if len(replies)>1 else replies[0]
        with patch.object(directory,'snapshot',side_effect=fake_snapshot),patch.object(directory.time,'sleep',lambda _:None):
            data=directory.wait_xiaoxiang_directory(timeout=5)
        self.assertEqual(data['status'],'ready')
    def test_xiaoxiang_task_wait_stops_on_login_required(self):
        from parttime_source import SourceError
        unavailable={'platform':'xiaoxiang','status':'unavailable','cities':[],'stations':[],'message':'请先完成平台登录后刷新'}
        with patch.object(directory,'snapshot',return_value=unavailable),patch.object(directory.time,'sleep',lambda _:None):
            with self.assertRaisesRegex(SourceError,'登录'):
                directory.wait_xiaoxiang_directory(timeout=5)
    def test_disk_cache_hydrates_same_session_and_survives_collection_busy_409(self):
        import tempfile
        from pathlib import Path
        real_ver='a'*64
        def wait_scan(refresh=False):
            directory.snapshot('fengshen',refresh)
            with directory._lock:
                worker=directory._workers.get(directory._state_key('fengshen'))
            if worker:worker.join(3)
            return directory.snapshot('fengshen')
        with tempfile.TemporaryDirectory() as tmp:
            cache_file=Path(tmp)/'station_directory_cache.json'
            with patch.object(directory,'CACHE_PATH',cache_file),patch.object(directory,'_version',return_value=real_ver):
                with patch('deduction_stations.catalog',side_effect=self.provider):
                    first=wait_scan()
                self.assertEqual(first['status'],'ready');self.assertTrue(cache_file.is_file())
                directory._states.clear();directory._workers.clear()
                with patch('deduction_stations.catalog',side_effect=HTTPException(409,'资料采集正在进行，请任务结束后再获取站点')):
                    restored=directory.snapshot('fengshen')
                    self.assertEqual(restored['status'],'ready');self.assertEqual(len(restored['stations']),2)
                    after_busy=wait_scan(refresh=True)
                    self.assertEqual(after_busy['status'],'ready');self.assertEqual(len(after_busy['stations']),2)
