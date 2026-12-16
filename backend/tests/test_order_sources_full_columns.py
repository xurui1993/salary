import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from order_pipeline import SCHEMA_VERSION
from order_sources import (
    WAYBILL_COLUMNS,
    VIOLATION_CLEAN_COLUMNS,
    _read_xlsx_polars,
    file_hash,
    prepare_order_files,
    problem_paths,
    read_table,
)


def _write_xlsx(path: Path, columns: list[str], rows: list[list]):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(columns)
    for row in rows:
        ws.append(row)
    wb.save(path)


class TestOrderSourcesFullColumns(unittest.TestCase):
    def test_cache_schema_version_bumped(self):
        self.assertEqual(SCHEMA_VERSION, "orders-source-v3")

    def test_polars_and_read_table_preserve_all_waybill_columns_in_original_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            xlsx = Path(tmp) / "waybills.xlsx"
            extra_first = ["订单号", "商户名称"]
            extra_last = ["骑手接单时间", "配送距离", "订单金额"]
            waybill_cols = extra_first + [
                "运单id", "骑手id", "骑手名称", "站点名称", "运单完成时间", "欺诈是否成立",
                "运单状态", "运单类型", "是否超平台期望时间", "平台期望时间", "配送标品",
                "订单来源", "超平台期望送达时长", "是否超骑手T", "骑手考核时间",
                "是否超用户T", "用户期望时间",
            ] + extra_last
            row = [
                "ORD001", "示例门店",
                "WB001", "1001", "张三", "三亚大东海站", "2026-11-01 12:30:00", "否",
                "配送成功", "即时单", "是", "2026-11-01 12:00:00", "标准",
                "饿了么", "00:30:00", "是", "2026-11-01 12:10:00",
                "是", "2026-11-01 12:15:00",
                "2026-11-01 11:40:00", "2.4km", "38.5",
            ]
            _write_xlsx(xlsx, waybill_cols, [row])

            frame_std = read_table(xlsx, WAYBILL_COLUMNS, columns_only=False)
            self.assertEqual(list(frame_std.columns), waybill_cols)

            frame_polars = _read_xlsx_polars(xlsx, WAYBILL_COLUMNS, columns_only=False)
            self.assertIsNotNone(frame_polars)
            self.assertEqual(list(frame_polars.columns), waybill_cols)

    def test_prepare_order_files_retains_full_columns_in_problem_detail_sheets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "raw"
            inputs = root / "inputs"
            inputs.mkdir()
            slice_dir = raw / "issue_orders" / "2026-11-01_2026-11-01"
            slice_dir.mkdir(parents=True)

            waybill_cols = [
                "订单号", "商户名称",
                "运单id", "骑手id", "骑手名称", "站点名称", "运单完成时间", "欺诈是否成立",
                "运单状态", "运单类型", "是否超平台期望时间", "平台期望时间", "配送标品",
                "订单来源", "超平台期望送达时长", "是否超骑手T", "骑手考核时间",
                "是否超用户T", "用户期望时间",
                "骑手接单时间", "配送距离",
            ]
            waybill_rows = [
                [
                    "ORD001", "大东海快餐",
                    "WB001", "1001", "张三", "三亚大东海站", "2026-11-01 12:30:00", "否",
                    "配送成功", "即时单", "是", "2026-11-01 12:00:00", "标准",
                    "饿了么", "00:30:00", "是", "2026-11-01 12:10:00",
                    "是", "2026-11-01 12:15:00",
                    "2026-11-01 11:40:00", "2.4km",
                ],
            ]
            wb_path = slice_dir / "waybills.xlsx"
            _write_xlsx(wb_path, waybill_cols, waybill_rows)

            vio_cols = [
                "违规编号", "违规时间", "运单号", "团队名称", "骑手ID", "骑手名称",
                "违规分类", "违规类型", "违规原因", "违规状态", "申诉状态", "处罚",
            ]
            vio_rows = [
                [
                    "V001", "2026-11-01 13:00:00", "WB002", "三亚大东海站", "1002", "李四",
                    "差评", "服务态度差", "态度不好", "成立", "未申诉", "20元",
                ],
            ]
            vio_path = slice_dir / "violations.csv"
            pd.DataFrame(vio_rows, columns=vio_cols).to_csv(vio_path, index=False, encoding="utf-8-sig")

            download = {
                "dataset": "issue_orders",
                "status": "success",
                "agency_id": "123456",
                "start": "2026-11-01",
                "end": "2026-11-01",
                "time_basis": "tracking_finish",
                "merchant_group": "物流合作商",
                "all_city_riders": True,
                "files": {"waybills": "waybills.xlsx", "violations": "violations.csv"},
                "file_checks": {
                    "waybills": {"path": "waybills.xlsx", "bytes": wb_path.stat().st_size, "sha256": file_hash(wb_path)},
                    "violations": {"path": "violations.csv", "bytes": vio_path.stat().st_size, "sha256": file_hash(vio_path)},
                },
            }
            plan = SimpleNamespace(city="三亚", agency_id="123456")
            prepare_order_files([download], raw, inputs, plan, [("2026-11-01", "2026-11-01")], selected_kinds={"问题单"})

            detail_path = problem_paths(inputs, "三亚")["detail"]
            wb = openpyxl.load_workbook(detail_path)
            self.assertIn("不准时单", wb.sheetnames)
            self.assertIn("差评", wb.sheetnames)
            np_headers = [cell.value for cell in wb["不准时单"][1]]
            self.assertEqual(np_headers, waybill_cols)
            br_headers = [cell.value for cell in wb["差评"][1]]
            self.assertEqual(br_headers, VIOLATION_CLEAN_COLUMNS)


if __name__ == "__main__":
    unittest.main()
