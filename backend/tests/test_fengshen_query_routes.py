import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import fengshen_query_routes as fqr


class FengshenQueryRoutesTests(unittest.TestCase):
    def setUp(self):
        with fqr._CACHE_LOCK:
            fqr._FULL_CACHE.clear()

    def test_parse_date_range_rejects_span_over_31_days(self):
        with self.assertRaises(HTTPException) as ctx:
            fqr._parse_date_range('2026-01-01', '2026-02-15')
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn('31', str(ctx.exception.detail))

    def test_open_client_raises_401_when_unauthenticated(self):
        with patch.object(fqr.BROKER.vault, 'load', return_value=None):
            with self.assertRaises(HTTPException) as ctx:
                fqr._open_client()
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertEqual(ctx.exception.detail['code'], 'FENGSHEN_AUTH_REQUIRED')

    def test_query_violations_caches_and_sums_decimal_accurately(self):
        csv_body = (
            '违规编号,日期,运单号,团队名称,骑手id,配送员姓名,违规分类,违规类型,违规原因,违规状态,申诉状态,处罚金额\n'
            'V1,2026-12-10,T1001,福田站,R1,张三,配送,超时,超时送达,已处罚,未申诉,12.35\n'
            'V2,2026-12-10,T1002,福田站,R2,李四,配送,客诉,提前点送达,已处罚,申诉成功,20.00\n'
            'V3,2026-12-11,T1003,南山站,R1,张三,配送,超时,超时送达,已处罚,未申诉,7.65\n'
        ).encode('utf-8-sig')

        fake_client = MagicMock()
        fake_client.identity.return_value = {'agencyId': '100'}

        def _req(method, url, **kwargs):
            if url == fqr.AGENCIES_URL:
                return {'data': [{'agencyId': '100', 'agencySubTypeName': '物流合作商', 'agencyCityName': '深圳', 'agencyName': '深圳市麻豆人文化活动策划有限公司'}]}
            return {'result': {'data': {'fileUrl': 'https://lpd-cs-delivery-ext-shprod-al-oss-1.oss-cn-shanghai.aliyuncs.com/v.csv'}}}

        fake_client.request_json.side_effect = _req
        fake_client.download.side_effect = lambda url, target: Path(target).write_bytes(csv_body)

        with patch.object(fqr, '_open_client', return_value=fake_client):
            first = fqr._query_violations_sync(
                agency_id='100',
                start_date='2026-12-10',
                end_date='2026-12-12',
                keyword='',
                appeal_status='未申诉',
                page=1,
                page_size=20,
            )
            second = fqr._query_violations_sync(
                agency_id='100',
                start_date='2026-12-10',
                end_date='2026-12-12',
                keyword='张三',
                appeal_status='未申诉',
                page=1,
                page_size=20,
            )

        self.assertFalse(first['cached'])
        self.assertTrue(second['cached'])
        self.assertEqual(first['total'], 2)
        self.assertEqual(first['summary']['rawRows'], 3)
        self.assertEqual(first['summary']['amountValue'], '¥20.00')
        self.assertEqual(second['total'], 2)
        violation_calls = [c for c in fake_client.request_json.call_args_list if c.args[1] == fqr.VIOLATIONS_URL]
        self.assertEqual(len(violation_calls), 1)

    def test_cross_page_keyword_and_batch_query_with_styled_excel(self):
        fake_client = MagicMock()
        fake_client.identity.return_value = {'agencyId': '100'}

        def _req(method, url, **kwargs):
            if url == fqr.AGENCIES_URL:
                return {'data': [{'agencyId': '100', 'agencySubTypeName': '物流合作商', 'agencyCityName': '深圳'}]}
            req_body = (kwargs.get('body') or {}).get('params', {}).get('request', {})
            pg = req_body.get('current', 1)
            if pg == 1:
                return {
                    'result': {
                        'data': {
                            'total': 2,
                            'list': [
                                {'trackingId': 'WB9001', 'teamName': '福田站', 'riderName': '张三', 'riderId': 'R1', 'trackingStateDesc': '已完成', 'deliveryFee': '6.50'},
                                {'trackingId': 'WB9002', 'teamName': '南山站', 'riderName': '王五', 'riderId': 'R5', 'trackingStateDesc': '已取消', 'deliveryFee': '0.00'},
                            ],
                        }
                    }
                }
            return {'result': {'data': {'total': 2, 'list': []}}}

        fake_client.request_json.side_effect = _req

        with patch.object(fqr, '_open_client', return_value=fake_client):
            filtered = fqr._execute_query_sync(
                'waybill',
                agency_id='100',
                start_date='2026-12-10',
                end_date='2026-12-12',
                keyword='王五',
                state='已取消',
            )
            batch_res = fqr._execute_query_sync(
                'waybill',
                agency_id='100',
                start_date='2026-12-10',
                end_date='2026-12-12',
                batch_tokens=['WB9001', 'NOT_EXIST_999'],
            )

        self.assertEqual(filtered['total'], 1)
        self.assertEqual(filtered['rows'][0]['trackingId'], 'WB9002')
        self.assertTrue(batch_res['cached'])
        self.assertEqual(batch_res['matched_queries'], ['WB9001'])
        self.assertEqual(batch_res['unmatched_queries'], ['NOT_EXIST_999'])
        xlsx_bytes = fqr._build_excel_bytes('运单数据', batch_res['columns'], batch_res['rows'])
        self.assertEqual(xlsx_bytes[:2], b'PK')


if __name__ == '__main__':
    unittest.main()
