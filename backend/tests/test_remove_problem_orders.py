import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

import openpyxl

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tasks import (
    _evaluate_exclusion_row,
    _resolve_exclusion_columns,
    _resolve_problem_order_col,
    run_remove_problem_orders_gen,
)


def _collect_events(salary_path: Path, problem_path: Path):
    async def _run():
        events = []
        async for raw in run_remove_problem_orders_gen(str(salary_path), str(problem_path)):
            if isinstance(raw, str) and raw.startswith("data: "):
                events.append(json.loads(raw[6:]))
        return events

    return asyncio.run(_run())


def _create_salary_workbook(path: Path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "问题单"
    ws.append([
        "类型", "日期", "运单号", "骑手id", "配送员姓名", "团队名称",
        "事件原因", "是否剔除", "剔除原因", "扣款金额", "是否欺诈单",
    ])
    ws.append(["不准时单", "2026-12-01", "534001", 1001, "张三", "深圳一队", "超时", None, None, -10, "否"])
    ws.append(["不准时单", "2026-12-01", "534002", 1002, "李四", "深圳一队", "超时", None, None, -10, "否"])
    ws.append(["不准时单", "2026-12-01", "534003", 1003, "王五", "深圳一队", "超时", None, None, -10, "否"])
    ws.append(["物流责", "2026-12-02", "548001", 1004, "赵六", "深圳二队", "物流责", None, None, -50, "否"])
    ws.append(["投诉", "2026-12-03", "549001", 1005, "钱七", "深圳二队", "投诉", None, None, -100, "否"])
    wb.save(path)


def _create_problem_workbook(path: Path) -> None:
    wb = openpyxl.Workbook()

    # 1. 不准时单：前面故意放置「运单类型」「订单号」，真实运单号列为「接单运单号」
    ws_late = wb.active
    ws_late.title = "不准时单"
    ws_late.append(["运单类型", "订单号", "接单运单号", "是否剔除", "剔除原因"])
    # 有效1：是否剔除=是 且有原因 -> 命中 534001
    ws_late.append(["普通单", "ORD001", "534001", "是", "商户卡餐"])
    # 有效2：是否剔除=是 但原因为空 -> 命中 534002，扣款也应清零
    ws_late.append(["普通单", "ORD002", "534002", "是", ""])
    # 无效：是否剔除=否 但写了备注 -> 不应提取，也不应清零 534003
    ws_late.append(["普通单", "ORD003", "534003", "否", "核实为骑手原因不剔除"])
    # 有效3：工资表中不存在该运单 -> 提取数+1，实际剔除数不变
    ws_late.append(["普通单", "ORD999", "534999", "是", "未在工资表内"])

    # 2. 物流责：是否剔除为空但剔除原因非空 -> 按有效提取并补写「是」
    ws_logi = wb.create_sheet("物流责")
    ws_logi.append(["运单id", "是否剔除", "剔除原因"])
    ws_logi.append(["548001", "", "商家打包破损"])

    # 3. 投诉：结构合法但有效记录为 0 条
    ws_comp = wb.create_sheet("投诉")
    ws_comp.append(["运单号", "是否剔除", "剔除原因"])
    ws_comp.append(["549001", "否", "不予剔除"])

    # 4. 干扰子表：仅有「订单号」「运单状态」，无运单号/运单id -> 必须跳过
    ws_invalid = wb.create_sheet("数据汇总")
    ws_invalid.append(["运单状态", "订单号", "是否剔除", "剔除原因"])
    ws_invalid.append(["完成", "ORD123", "是", "不应误匹配"])

    wb.save(path)


class RemoveProblemOrdersTests(unittest.TestCase):
    def test_resolve_problem_order_col_strict_rules(self):
        self.assertEqual(
            _resolve_problem_order_col(["运单类型", "订单号", "接单运单号", "是否剔除"]),
            "接单运单号",
        )
        self.assertEqual(
            _resolve_problem_order_col(["运单状态", "主运单号", "订单号"]),
            "主运单号",
        )
        self.assertEqual(
            _resolve_problem_order_col(["订单号", "运单ID", "接单运单号"]),
            "运单ID",
        )
        # 不允许回退到订单号或单独的运单关键字
        self.assertIsNone(_resolve_problem_order_col(["运单类型", "运单状态", "订单号", "单号"]))

    def test_evaluate_exclusion_row_rules(self):
        # 剔除原因为空一律不提取（即使是否剔除=是）
        self.assertEqual(_evaluate_exclusion_row("是", ""), (False, "是", ""))
        self.assertEqual(_evaluate_exclusion_row("是", "卡餐"), (True, "是", "卡餐"))
        self.assertEqual(_evaluate_exclusion_row("否", "有备注也不剔除"), (False, "否", "有备注也不剔除"))
        self.assertEqual(_evaluate_exclusion_row("", "仅填原因也有效"), (True, "是", "仅填原因也有效"))
        self.assertEqual(_evaluate_exclusion_row("", ""), (False, "", ""))

    def test_end_to_end_and_repeat_run_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            salary_path = Path(tmp) / "salary.xlsx"
            problem_path = Path(tmp) / "problem.xlsx"
            _create_salary_workbook(salary_path)
            _create_problem_workbook(problem_path)

            # 首次执行
            events_1 = _collect_events(salary_path, problem_path)
            finish_1 = [e for e in events_1 if e.get("type") == "finish"][-1]
            self.assertEqual(finish_1["status"], "success")

            logs_1 = [(e.get("level"), e.get("msg")) for e in events_1 if e.get("type") == "log"]
            msgs_1 = [m for _, m in logs_1]

            # 数据汇总子表应因缺少运单号列被跳过
            self.assertTrue(any("跳过子表 [数据汇总]" in m and "运单号列" in m for m in msgs_1))
            # 精简项目级日志：534002 因剔除原因为空不提取，故不准时单提取 2 条（534001 + 534999）、实际剔除 1 条
            self.assertTrue(any("[不准时单] 提取 2 条，实际剔除 1 条" in m for m in msgs_1))
            self.assertTrue(any("[物流责] 提取 1 条，实际剔除 1 条" in m for m in msgs_1))
            self.assertTrue(any(lvl == "WARN" and "[投诉] 提取 0 条，实际剔除 0 条" in m for lvl, m in logs_1))
            # 总计摘要
            self.assertTrue(any("剔除完成！共提取 3 条，实际剔除 2 条" in m for m in msgs_1))

            # 校验工资表写回结果
            wb = openpyxl.load_workbook(salary_path, data_only=True)
            ws = wb["问题单"]
            rows = {str(r[2]): r for r in ws.iter_rows(min_row=2, values_only=True)}
            # 534001：命中并清零
            self.assertEqual(rows["534001"][7], "是")
            self.assertEqual(rows["534001"][8], "商户卡餐")
            self.assertEqual(rows["534001"][9], 0)
            # 534002：剔除原因为空 -> 不提取、不剔除、保持原扣款
            self.assertIsNone(rows["534002"][7])
            self.assertEqual(rows["534002"][9], -10)
            # 534003：是否剔除=否 -> 保持原样未剔除、未清零
            self.assertIsNone(rows["534003"][7])
            self.assertEqual(rows["534003"][9], -10)
            # 548001：是否剔除为空但原因非空 -> 补写「是」并清零
            self.assertEqual(rows["548001"][7], "是")
            self.assertEqual(rows["548001"][8], "商家打包破损")
            self.assertEqual(rows["548001"][9], 0)
            # 549001：投诉否 -> 未剔除
            self.assertIsNone(rows["549001"][7])
            self.assertEqual(rows["549001"][9], -100)
            wb.close()

            # 第二次重复执行：应区分新增 0 条、已剔除 N 条
            events_2 = _collect_events(salary_path, problem_path)
            finish_2 = [e for e in events_2 if e.get("type") == "finish"][-1]
            self.assertEqual(finish_2["status"], "success")
            msgs_2 = [e.get("msg", "") for e in events_2 if e.get("type") == "log"]
            self.assertTrue(any("[不准时单] 提取 2 条，实际剔除 1 条（新增 0 条，已剔除 1 条）" in m for m in msgs_2))
            self.assertTrue(any("[物流责] 提取 1 条，实际剔除 1 条（新增 0 条，已剔除 1 条）" in m for m in msgs_2))
            self.assertTrue(any("剔除完成！共提取 3 条，实际剔除 2 条（新增 0 条，已剔除 2 条" in m for m in msgs_2))


    def test_duplicate_reason_column_picks_non_empty_business_col(self):
        import pandas as pd
        df = pd.DataFrame({
            "接单运单号": ["534001", "534002"],
            "剔除原因": ["", ""],
            "是否剔除": ["是", "是"],
            "剔除原因.1": ["恶劣天气", "商户卡餐"],
        })
        rm_col, rs_col = _resolve_exclusion_columns(df)
        self.assertEqual(rm_col, "是否剔除")
        self.assertEqual(rs_col, "剔除原因.1")


if __name__ == "__main__":
    unittest.main()
