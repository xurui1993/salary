"""稳定性加固与性能优化专项回归测试（全离线，无真实网络访问）。"""
import contextlib
import datetime as dt
import io
import json
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

import pandas as pd
import requests
from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import binding_sources_http as bsh
import collection_errors
import download_archive as archive
import download_concurrency as concurrency
import download_jobs
import excel_formatter
import fengshen_activity_board as act_board
import fengshen_bill as fs_bill
import fengshen_http as fs_http
import fengshen_http_daily as fs_daily
import fengshen_http_reports as fs_reports
import fengshen_orders as fs_orders
import lanorange_mdr_download as mdr
import multi_city_summary
import order_pipeline
import order_sources
import scheduled_downloads
import tabular_export_workbook
import xiaoxiang_board as xx_board
import xiaoxiang_lighthouse as xx_lh
import xiaoxiang_penalty as xx_pen
import xiaoxiang_rider_archive as xx_arch


class _FakeHttpResponse:
    def __init__(self, payload=None, *, status=200, body=None, headers=None, url='https://example.invalid/api'):
        self.status_code = status
        self.headers = headers or {'Content-Type': 'application/json'}
        self.url = url
        self._payload = payload
        if body is not None:
            self.body = body
        elif payload is not None:
            self.body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        else:
            self.body = b''

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def json(self):
        if self._payload is not None:
            return self._payload
        return json.loads(self.body.decode('utf-8'))

    @property
    def text(self):
        return self.body.decode('utf-8', errors='replace')

    def iter_content(self, size=65536):
        for i in range(0, len(self.body), size):
            yield self.body[i:i + size]


def _make_xlsx_bytes(headers, rows, title='Sheet1'):
    buf = io.BytesIO()
    wb = Workbook()
    ws = wb.active
    ws.title = title
    ws.append(headers)
    for r in rows:
        ws.append(r)
    wb.save(buf)
    wb.close()
    return buf.getvalue()


class ErrorClassificationAndConcurrencyTests(unittest.TestCase):
    def test_fengshen_login_rejection_and_transient_payload_classification(self):
        for payload in (
            {'code': 'NOT_LOGIN', 'message': 'please login'},
            {'code': 401, 'msg': '登录超时，请重新登录'},
            {'success': False, 'message': '会话已失效'},
            {'result': {'code': 'SESSION_EXPIRED', 'message': 'session expired'}},
            {'result': {'code': 'UNAUTHORIZED', 'message': '未授权'}},
        ):
            with self.subTest(payload=payload):
                self.assertTrue(fs_bill.login_rejection(payload))
                self.assertIsNone(fs_bill.transient_payload_error(payload))

        for payload in (
            {'result': {'code': 'REQUEST_TOO_FREQUENT'}},
            {'code': 'FLOW_LIMIT', 'message': '请求过于频繁'},
            {'success': False, 'msg': '操作频繁，请稍后再试'},
        ):
            with self.subTest(rate_limit=payload):
                self.assertEqual(fs_bill.transient_payload_error(payload), 'rate_limit')

        for payload in (
            {'result': {'code': 'SYSTEM_ERROR', 'message': '系统繁忙'}},
            {'code': '503', 'msg': '服务暂不可用'},
            {'success': False, 'message': '下游调用超时，请稍后重试'},
            {'result': {'code': 'RPC_TIMEOUT', 'message': 'gateway timeout'}},
        ):
            with self.subTest(transient=payload):
                self.assertEqual(fs_bill.transient_payload_error(payload), 'transient')

        self.assertIsNone(fs_bill.transient_payload_error({'code': 200, 'data': []}))
        self.assertIsNone(fs_bill.transient_payload_error({'code': 'NO_PERM', 'message': '无账单权限'}))

    def test_collection_errors_classifies_requests_and_zip_errors(self):
        cases = (
            (requests.Timeout('read timed out'), 'timeout_response'),
            (requests.exceptions.SSLError('handshake failed'), 'certificate_error'),
            (requests.ConnectionError('getaddrinfo failed'), 'name_resolution_failed'),
            (requests.ConnectionError('connection reset by peer'), 'connection_error'),
            (zipfile.BadZipFile('bad zip'), 'corrupt_archive'),
        )
        for exc, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                failure = collection_errors.collection_failure(exc, 'collect')
                self.assertEqual(failure.diagnostics['reason_code'], expected_code)
                self.assertNotIn('风神资料采集未完成', str(failure))

    def test_concurrency_is_rate_limit_or_transient_boundaries(self):
        self.assertTrue(concurrency.is_rate_limit_or_transient(requests.Timeout('timed out')))
        self.assertTrue(concurrency.is_rate_limit_or_transient(requests.ConnectionError('reset')))
        self.assertTrue(concurrency.is_rate_limit_or_transient(RuntimeError('服务返回 HTTP 503')))
        self.assertTrue(concurrency.is_rate_limit_or_transient(RuntimeError('平台系统繁忙')))

        self.assertFalse(concurrency.is_rate_limit_or_transient(fs_bill.AuthenticationRequired('登录超时')))
        self.assertFalse(concurrency.is_rate_limit_or_transient(xx_lh.SessionExpired('会话超时')))
        self.assertFalse(concurrency.is_rate_limit_or_transient(RuntimeError('账号无账单权限')))
        self.assertFalse(concurrency.is_rate_limit_or_transient(RuntimeError('同名归档文件已存在')))


class FengshenTransportHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self.tmp.name)
        self.client = fs_http.FengshenHttpClient()
        self.client.cancelled = Mock(is_set=Mock(return_value=False), wait=Mock(return_value=False))
        self.client.session.request = Mock()
        self.client.files_session.get = Mock()

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def test_read_only_url_retries_transient_5xx_network_and_busy_json(self):
        self.client.session.request.side_effect = [
            _FakeHttpResponse(status=503),
            requests.ConnectionError('connection reset'),
            _FakeHttpResponse({'result': {'code': 'SYSTEM_ERROR', 'message': '系统繁忙'}}),
            _FakeHttpResponse({'code': 200, 'result': {'data': {'data': []}}}),
        ]
        result = self.client.request_json('POST', fs_orders.TASKS_URL, body={})
        self.assertEqual(result['code'], 200)
        self.assertEqual(self.client.session.request.call_count, 4)

    def test_export_mutation_never_retries_5xx_or_timeout(self):
        self.client.session.request.return_value = _FakeHttpResponse(status=503)
        with self.assertRaises(fs_http.HttpTransportError):
            self.client.request_json('POST', fs_orders.EXPORT_URL, body={})
        self.assertEqual(self.client.session.request.call_count, 1)

    def test_daily_file_url_retries_transient_connection_and_503(self):
        url = 'https://bill.oss-cn-shanghai.aliyuncs.com/daily.zip?sig=ok'
        self.client.session.get = Mock(side_effect=[
            requests.ConnectionError('reset'),
            _FakeHttpResponse(status=503),
            _FakeHttpResponse(body=json.dumps(url).encode('utf-8')),
        ])
        self.assertEqual(self.client.daily_file_url(7, '2'), url)
        self.assertEqual(self.client.session.get.call_count, 3)

    def test_download_isolated_reuses_thread_local_session_and_closes_on_client_close(self):
        sess1 = self.client._thread_isolated_session()
        sess2 = self.client._thread_isolated_session()
        self.assertIs(sess1, sess2)
        self.assertEqual(len(self.client._isolated_sessions), 1)
        self.client.close()
        self.assertEqual(len(self.client._isolated_sessions), 0)

    def test_daily_collector_retries_transient_download_lag(self):
        now = int(time.time())
        task = {'id': 9, 'agentId': 2, 'title': '总部账单-代理商账单-09-01-09-15',
                'operationDate': now, 'status': 2, 'statusName': '导出成功'}
        fake = Mock(spec=fs_http.FengshenHttpClient, cancelled=threading.Event())
        fake.submit_once.return_value = ({'code': 200}, {'started_at': now, 'finished_at': now})
        fake.request_json.side_effect = [{'data': [], 'total': 0}, {'data': [task], 'total': 1}]
        fake.daily_file_url.return_value = 'https://files.aliyuncs.com/daily.zip'
        dl_calls = [0]

        def flaky_download(url, target):
            dl_calls[0] += 1
            if dl_calls[0] == 1:
                raise fs_http.HttpTransportError('平台文件下载失败（HTTP 404）', 'downloading', 'submitted')
            with zipfile.ZipFile(target, 'w') as zf:
                zf.writestr('bill.csv', '列1,列2\n1,2\n')
            return target

        fake.download.side_effect = flaky_download
        collector = fs_daily.DailyHttpCollector(fake, poll_interval=0.01, timeout=5)
        plan = SimpleNamespace(start='2026-09-01', end='2026-09-15', agency_id='2')
        result = collector.daily(plan, self.root / 'daily', {'delivery_fee'})
        self.assertEqual(result['status'], 'success')
        self.assertEqual(dl_calls[0], 2)
        fake.submit_once.assert_called_once()

    def test_report_collector_retries_missing_count_and_transient_waybill_transport_error(self):
        today = dt.datetime.now(fs_orders.SHANGHAI).date()
        day = (today - dt.timedelta(days=1)).isoformat()
        plan = SimpleNamespace(agency_id='2', city='泉州', month=day[:7], start=day, end=day)
        tasks = []
        counts_called = [0]
        task_url_called = [0]
        poll_called = [0]
        dl_called = [0]

        def fake_request(method, url, *, body=None, params=None):
            if url == fs_orders.QUERY_URL:
                counts_called[0] += 1
                if counts_called[0] == 1:
                    return {'result': {'data': {'total': None, 'data': []}}}
                return {'result': {'data': {'total': 1, 'data': [{'agencyId': 2}]}}}
            if url == fs_orders.TASKS_URL:
                self.assertEqual(body['params']['request']['pageSize'], 50)
                if tasks:
                    poll_called[0] += 1
                    # Simulate transient single-poll disappearance after association
                    if poll_called[0] == 2:
                        return {'result': {'data': {'data': []}}}
                return {'result': {'data': {'data': list(tasks)}}}
            if url == fs_orders.EXPORT_URL:
                tasks.append({'id': 101, 'fileName': '运单', 'exportTime': int(time.time() * 1000),
                              'status': 1, 'statusDesc': '导出成功'})
                return {'result': {'code': '200'}}
            if url == fs_orders.TASK_URL:
                task_url_called[0] += 1
                if task_url_called[0] == 1:
                    raise fs_http.HttpTransportError('风神接口暂不可用（HTTP 503）')
                return {'result': {'data': 'https://files.ele.me/waybills.xlsx'}}
            raise AssertionError(url)

        def fake_download(url, target):
            dl_called[0] += 1
            if dl_called[0] == 1:
                raise fs_http.HttpTransportError('平台文件下载失败（HTTP 403）', 'downloading', 'submitted')
            Path(target).write_bytes(_make_xlsx_bytes(['原始表头', '金额'], [['A', 1]]))
            return target

        cli = fs_http.FengshenHttpClient()
        cli.select_city = Mock()
        cli.assert_city = Mock()
        cli.request_json = Mock(side_effect=fake_request)
        cli.download_isolated = Mock(side_effect=fake_download)
        try:
            collector = fs_reports.ReportHttpCollector(cli, poll_interval=0.001, timeout=5)
            reports = list(collector.orders_stream(plan, self.root / 'orders', {'fraud'}, concurrency=2))
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0]['status'], 'success')
            self.assertEqual(counts_called[0], 2)
            self.assertGreaterEqual(task_url_called[0], 2)
            self.assertEqual(dl_called[0], 2)
        finally:
            cli.close()

    def test_quark_activity_board_retries_network_and_wraps_errors(self):
        fake_cli = Mock()
        fake_cli.cancelled = Mock(is_set=Mock(return_value=False), wait=Mock(return_value=False))
        fake_cli.checkpoint = Mock()
        fake_cli.session = Mock()
        fake_cli.session.get.side_effect = [
            requests.ConnectionError('reset'),
            _FakeHttpResponse(status=503),
            _FakeHttpResponse({'data': {'url': 'https://quark.alibaba.com/view?QUARK_PARAMS=p&DA_APP_NAME=a'}}),
            _FakeHttpResponse(status=200, body=b'ok', headers={'Content-Type': 'text/html'}),
            _FakeHttpResponse({'success': True, 'data': {'viewModule': {
                'auth': {'reportIdToken': 'tok'}, 'gmtModified': 1, 'widgets': []}}}),
        ]
        board = act_board.QuarkActivityBoardClient(fake_cli)
        ctx = board._ensure_context()
        self.assertEqual(ctx['token'], 'tok')

        fake_cli2 = Mock()
        fake_cli2.cancelled = Mock(is_set=Mock(return_value=False), wait=Mock(return_value=False))
        fake_cli2.checkpoint = Mock()
        fake_cli2.session = Mock()
        fake_cli2.session.get.side_effect = requests.Timeout('timeout')
        board2 = act_board.QuarkActivityBoardClient(fake_cli2)
        with self.assertRaises(fs_bill.BillCollectionError):
            board2._ensure_context()


class MultiPlatformHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_lanorange_mdr_retries_transient_network_and_wraps_exhausted_errors(self):
        xlsx = _make_xlsx_bytes(['骑手'], [['张三']])
        sess = Mock()
        sess.get = Mock(side_effect=[
            requests.ConnectionError('reset'),
            _FakeHttpResponse({'code': 200, 'data': {'total': 1, 'list': [{}]}}),
            _FakeHttpResponse(status=502),
            _FakeHttpResponse(body=xlsx, headers={'Content-Type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}),
        ])
        dummy_cancel = type('C', (), {'is_set': lambda self: False})()
        with patch.object(mdr, '_wait_retry', return_value=None):
            data = mdr._json(sess, '/admin/test', [], cancelled=dummy_cancel)
            self.assertEqual(data['total'], 1)
            out = mdr._export(sess, '/admin/export', [], self.root / 'out.xlsx', dummy_cancel)
            self.assertTrue(out.is_file())

        broken_sess = Mock()
        broken_sess.get = Mock(side_effect=requests.Timeout('slow'))
        with patch.object(mdr, '_wait_retry', return_value=None):
            with self.assertRaises(fs_bill.BillCollectionError) as err:
                mdr._json(broken_sess, '/admin/test', [], cancelled=dummy_cancel)
            self.assertIn('连接失败或超时', str(err.exception))

    def test_binding_sources_query_retries_503_and_stops_on_401(self):
        sess = Mock()
        sess.get = Mock(side_effect=[
            requests.ConnectionError('reset'),
            _FakeHttpResponse(status=503),
            _FakeHttpResponse({'code': 200, 'data': ['ok']}),
        ])
        cancelled = Mock(is_set=Mock(return_value=False), wait=Mock(return_value=False))
        res = bsh.query(sess, 'baize', 'web/test', cancelled=cancelled)
        self.assertEqual(res['data'], ['ok'])
        self.assertEqual(sess.get.call_count, 3)

        sess401 = Mock()
        sess401.get = Mock(return_value=_FakeHttpResponse(status=401))
        with self.assertRaises(bsh.SourceAuthenticationRequired):
            bsh.query(sess401, 'baize', 'web/test', cancelled=cancelled)
        self.assertEqual(sess401.get.call_count, 1)

    def test_xiaoxiang_endpoints_retry_transient_errors_and_never_retry_401(self):
        with patch.object(time, 'sleep', return_value=None):
            sess = Mock()
            sess.post = Mock(side_effect=[
                requests.ConnectionError('reset'),
                _FakeHttpResponse(status=503),
                _FakeHttpResponse({'code': 0, 'data': {'penaltyList': [{'id': 1}], 'total': 1}}),
            ])
            rows, total = xx_pen._fetch_single_range(sess, '2026-10-01', '2026-10-01', None)
            self.assertEqual((len(rows), total), (1, 1))
            self.assertEqual(sess.post.call_count, 3)

            sess401 = Mock()
            sess401.post = Mock(return_value=_FakeHttpResponse(status=401))
            with self.assertRaises(xx_lh.SessionExpired):
                xx_pen._fetch_single_range(sess401, '2026-10-01', '2026-10-01', None)
            self.assertEqual(sess401.post.call_count, 1)

            board_sess = Mock()
            board_sess.post = Mock(side_effect=[
                requests.Timeout('read timeout'),
                _FakeHttpResponse({'code': 0, 'data': {'data': [], 'metas': []}}),
            ])
            data = xx_board._board_post(board_sess, {})
            self.assertEqual(data, {'data': [], 'metas': []})
            self.assertEqual(board_sess.post.call_count, 2)

            arch_sess = Mock()
            arch_sess.post = Mock(side_effect=[
                _FakeHttpResponse(status=502),
                _FakeHttpResponse({'code': 0, 'data': {'total': 0, 'list': []}}),
            ])
            res = xx_arch._api_post(arch_sess, '/api/test', {}, '测试')
            self.assertEqual(res['total'], 0)
            self.assertEqual(arch_sess.post.call_count, 2)


class BugfixAndOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_rider_activity_detail_archive_filename_includes_city(self):
        n1 = archive.archive_filename('广州', 'rider_activity_detail', '2026-12-01', '2026-12-31',
                                      suffix='.xlsx', stamp='2027-01-02')
        n2 = archive.archive_filename('深圳', 'rider_activity_detail', '2026-12-01', '2026-12-31',
                                      suffix='.xlsx', stamp='2027-01-02')
        self.assertEqual(n1, '广州骑士活动明细_2026-12-01_2026-12-31.xlsx')
        self.assertEqual(n2, '深圳骑士活动明细_2026-12-01_2026-12-31.xlsx')
        self.assertNotEqual(n1, n2)

    def test_scheduled_downloads_resolves_fengshen_cities_without_import_error(self):
        cities = scheduled_downloads._resolve_cities_for_group('fengshen_core', {'city_mode': 'all'})
        self.assertIsInstance(cities, list)
        self.assertGreater(len(cities), 0)

    def test_download_jobs_initial_items_handles_retry_items_without_name_error(self):
        config = {
            'cities': ['广州'],
            'datasets': ['delivery_fee', 'rider_detail'],
            'start': '2026-12-01',
            'end': '2026-12-05',
            'months': ['2026-12'],
            'retry_items': [{'city': '广州', 'dataset': 'delivery_fee', 'start': '2026-12-01', 'end': '2026-12-05'}],
        }
        items = download_jobs._initial_items(config)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['dataset'], 'delivery_fee')

    def test_publish_delivery_releases_manager_lock_during_disk_io(self):
        lock_acquired_during_io = []
        mgr = download_jobs.DownloadManager.__new__(download_jobs.DownloadManager)
        mgr._lock = threading.RLock()
        mgr.run_owner = lambda run_id: 'owner1'
        mgr.get_file = lambda owner, run_id, fid: (self.root / 'a.xlsx', 'a.xlsx')

        def fake_publish(*args, **kwargs):
            # Another thread must be able to acquire mgr._lock without blocking!
            def probe():
                got = mgr._lock.acquire(blocking=False)
                if got:
                    mgr._lock.release()
                lock_acquired_during_io.append(got)
            t = threading.Thread(target=probe)
            t.start()
            t.join(timeout=2)
            return {'published': True}

        mgr.deliveries = SimpleNamespace(publish=fake_publish)
        fake_record = {
            'id': 'a' * 32, 'status': 'success', 'kind': 'download',
            'datasets': ['delivery_fee'], 'start': '2026-12-01',
            'created_at': '2026-12-01T10:00:00+00:00',
            'files': [{'id': 'f1', 'run_id': 'a' * 32, 'dataset': 'delivery_fee', 'available': True}],
            'incomplete_items': [],
        }
        with patch('download_records.get_record', return_value=fake_record):
            out = mgr.publish_delivery('owner1', 'a' * 32)
        self.assertEqual(out, {'published': True})
        self.assertEqual(lock_acquired_during_io, [True])

    def test_order_pipeline_pandas_to_polars_and_validate_slice_fast_paths(self):
        df = pd.DataFrame({
            '运单id': ['1001', '1002.0', ' 1003 '],
            '骑手id': ['501', '502', None],
            '运单状态': ['配送完成', '配送完成', '配送失败'],
            '欺诈是否成立': ['否', '否', '否'],
            '运单完成时间': ['2026-10-01 10:00:00', '2026-10-01 11:00:00', '2026-10-01 12:00:00'],
            '金额': [1.5, float('nan'), 2.0],
        })
        pl_df = order_pipeline._pandas_to_polars(df)
        self.assertEqual(pl_df.height, 3)
        self.assertIsNone(pl_df['金额'][1])
        self.assertEqual(pl_df['运单id'][0], '1001')

        req = SimpleNamespace(start='2026-10-01', end='2026-10-01')
        validated = order_sources.validate_slice(df, req, '运单完成时间', ('运单id', '骑手id'))
        self.assertEqual(validated['运单id'].tolist(), ['1001', '1002', '1003'])
        self.assertEqual(validated['骑手id'].tolist(), ['501', '502', ''])

        bad_df = pd.DataFrame({
            '运单id': [10 ** 16],
            '运单完成时间': ['2026-10-01 10:00:00'],
        })
        with self.assertRaises(fs_bill.BillCollectionError):
            order_sources.validate_slice(bad_df, req, '运单完成时间', ('运单id',))

        # Large >=2000 row Polars fast path (without requiring pyarrow)
        big_n = 2500
        big_df = pd.DataFrame({
            '运单id': [f' {10000 + i}.0 ' if i % 5 == 0 else str(10000 + i) for i in range(big_n)],
            '骑手id': [str(200 + (i % 50)) for i in range(big_n)],
            '运单完成时间': ['2026-10-01 12:00:00'] * big_n,
        })
        big_validated = order_sources.validate_slice(big_df, req, '运单完成时间', ('运单id', '骑手id'))
        self.assertEqual(big_validated['运单id'].iloc[0], '10000')
        self.assertEqual(big_validated['运单id'].iloc[1], '10001')
        self.assertEqual(len(big_validated), big_n)

    def test_tabular_workbook_buffered_write_and_excel_formatter_streaming(self):
        # Buffered TabularWorkbook across >512 flush boundary
        path = self.root / 'buffered.xlsx'
        headers = ['日期', '骑手', '时长']
        with tabular_export_workbook.TabularWorkbook(
            path, headers, '测试表', '{}', numeric_columns=(2,),
            header_fill='FCE4D3', header_q_fill='FFFF00', row_height=None,
        ) as book:
            for i in range(600):
                book.append([f'2026-10-{(i % 28) + 1:02d}', f'骑手{i}', round(i * 0.1, 2)])
            book.finish([])
        wb = load_workbook(path, read_only=True)
        try:
            rows = list(wb['测试表'].iter_rows(values_only=True))
            self.assertEqual(len(rows), 601)
            self.assertEqual(rows[1][1], '骑手0')
            self.assertEqual(rows[600][1], '骑手599')
        finally:
            wb.close()

        # Streaming calamine -> xlsxwriter formatter
        fmt_path = self.root / 'large_fmt.xlsx'
        wb2 = Workbook()
        ws2 = wb2.active
        ws2.title = '数据'
        ws2.append(['城市', '姓名', '数量'])
        for i in range(200):
            ws2.append(['广州', f'张三{i}', i])
        wb2.save(fmt_path)
        wb2.close()
        self.assertTrue(excel_formatter._format_calamine_streaming_xlsx(fmt_path))
        out = load_workbook(fmt_path)
        try:
            ws = out['数据']
            self.assertEqual(ws.freeze_panes, 'A2')
            self.assertEqual(ws['A1'].font.name, '微软雅黑')
            self.assertEqual(ws['A1'].font.size, 10)
            self.assertTrue(str(ws['A1'].fill.start_color.rgb).endswith('F8CBAD'))
            self.assertEqual(ws['C201'].value, 199)
        finally:
            out.close()

    def test_multi_city_summary_fast_path_preserves_order_and_styles(self):
        f1 = self.root / 'c1.xlsx'
        f2 = self.root / 'c2.xlsx'
        f1.write_bytes(_make_xlsx_bytes(['姓名', '单量'], [['甲', 10]], title='明细'))
        f2.write_bytes(_make_xlsx_bytes(['姓名', '单量'], [['乙', 20], ['丙', 30]], title='明细'))
        out_path = self.root / 'summary.xlsx'
        _, merged = multi_city_summary.build_dataset_city_summary(
            out_path, '明细', [('广州', f1), ('深圳', f2)]
        )
        self.assertEqual(merged, 3)
        wb = load_workbook(out_path)
        try:
            ws = wb['明细']
            self.assertEqual(ws.freeze_panes, 'A2')
            self.assertTrue(str(ws['A1'].fill.start_color.rgb).endswith('F8CBAD'))
            self.assertEqual(ws['A1'].font.name, '微软雅黑')
            data = [[c.value for c in row] for row in ws.iter_rows(min_row=2)]
            self.assertEqual(data, [['广州', '甲', 10], ['深圳', '乙', 20], ['深圳', '丙', 30]])
            note_rows = [[c.value for c in row] for row in wb['汇总说明'].iter_rows(min_row=2)]
            self.assertEqual(note_rows[-1], ['合计', '共 2 个城市', 3])
        finally:
            wb.close()


if __name__ == '__main__':
    unittest.main()
