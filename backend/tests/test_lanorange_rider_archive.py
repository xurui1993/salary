import io
import sys
import unittest
from pathlib import Path

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lanorange_rider_archive import (
    EXPORT_COLUMNS,
    _build_query_params,
    build_batch_export_workbook,
    normalize_archive_row,
    parse_batch_queries,
)


class TestLanorangeRiderArchive(unittest.TestCase):
    def test_parse_batch_queries_splits_dedupes_and_caps(self):
        raw = "张三\n10001, 李四；张三\t王五\r\n  "
        self.assertEqual(parse_batch_queries(raw), ["张三", "10001", "李四", "王五"])
        self.assertEqual(parse_batch_queries(["张三,李四", "李四\n王五"]), ["张三", "李四", "王五"])

    def test_build_query_params_uses_employment_status_and_keyword(self):
        params = _build_query_params(city_id="1", project_code="ELE", status="2", keyword="张三")
        self.assertEqual(
            params,
            [
                ("postType", "rider"),
                ("cityId", "1"),
                ("projectCode", "ELE"),
                ("employmentStatus", "2"),
                ("keyword", "张三"),
            ],
        )

    def test_normalize_archive_row_maps_all_16_fields(self):
        row = {
            "id": 99,
            "projectName": "淘宝闪购",
            "projectCode": "ELE",
            "cityName": "三亚",
            "pointName": "大东海站",
            "riderId": "10086",
            "realName": "张三",
            "idCard": "460200199001011234",
            "mobile": "13800138000",
            "entryDate": "2026-09-01 00:00:00",
            "recruitSource": "三方招聘",
            "employmentStatusName": "在职",
            "riderTypeName": "兼职",
            "vacationWorker": 1,
            "referrerIdCard": "460200198801011111",
            "referrerName": "李四",
            "leaveDate": "2026-11-30",
            "exitType": "主动离职",
        }
        norm = normalize_archive_row(row, matched_query="张三")
        self.assertEqual(norm["projectName"], "淘宝闪购")
        self.assertEqual(norm["cityName"], "三亚")
        self.assertEqual(norm["stationName"], "大东海站")
        self.assertEqual(norm["riderId"], "10086")
        self.assertEqual(norm["realName"], "张三")
        self.assertEqual(norm["idCard"], "460200199001011234")
        self.assertEqual(norm["phone"], "13800138000")
        self.assertEqual(norm["entryDate"], "2026-09-01")
        self.assertEqual(norm["recruitSource"], "三方招聘")
        self.assertEqual(norm["status"], "在职")
        self.assertEqual(norm["riderType"], "兼职")
        self.assertEqual(norm["vacationWorker"], "是")
        self.assertEqual(norm["referrerIdCard"], "460200198801011111")
        self.assertEqual(norm["referrerName"], "李四")
        self.assertEqual(norm["leaveDate"], "2026-11-30")
        self.assertEqual(norm["exitType"], "主动离职")

    def test_build_batch_export_workbook_has_exact_16_columns(self):
        expected_headers = [
            "项目", "城市", "站点", "姓名", "骑手ID", "身份证号", "手机号",
            "在职状态", "入职日期", "招聘来源", "骑手类型", "是否寒暑假工",
            "推荐人身份证号", "推荐人/招聘人", "离职日期", "解除合作类别",
        ]
        self.assertEqual([h for h, _, _ in EXPORT_COLUMNS], expected_headers)
        content = build_batch_export_workbook(
            [
                {
                    "projectName": "淘宝闪购",
                    "cityName": "三亚",
                    "stationName": "大东海站",
                    "riderId": "10086",
                    "realName": "张三",
                    "idCard": "460200199001011234",
                    "phone": "13800138000",
                    "entryDate": "2026-09-01",
                    "recruitSource": "三方招聘",
                    "status": "在职",
                    "riderType": "兼职",
                    "vacationWorker": "否",
                    "referrerIdCard": "460200198801011111",
                    "referrerName": "李四",
                    "leaveDate": "",
                    "exitType": "",
                }
            ],
            ["查无此人"],
        )
        wb = openpyxl.load_workbook(io.BytesIO(content))
        self.assertEqual(wb.sheetnames, ["骑手档案查询结果", "未命中名单"])
        ws = wb["骑手档案查询结果"]
        actual_headers = [ws.cell(row=1, column=i).value for i in range(1, 17)]
        self.assertEqual(actual_headers, expected_headers)
        self.assertEqual(ws.cell(row=2, column=4).value, "张三")
        self.assertEqual(ws.cell(row=2, column=5).value, "10086")
        self.assertEqual(ws.cell(row=2, column=12).value, "否")
        self.assertEqual(wb["未命中名单"].cell(row=2, column=1).value, "查无此人")


if __name__ == "__main__":
    unittest.main()
