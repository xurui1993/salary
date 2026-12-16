"""Validate each downloaded slice before reusing the existing issue-order rules."""

import csv
import datetime as dt
import hashlib
import math
import os
from pathlib import Path
import uuid

import pandas as pd
from openpyxl import load_workbook

from fengshen_bill import BillCollectionError
from issue_orders import DataCleaner, MergePenaltyRecords, issue_types
from order_metrics import measured
from separation_filter import MARK

WAYBILL_COLUMNS = {
    "运单id", "骑手id", "骑手名称", "站点名称", "运单完成时间", "欺诈是否成立",
    "运单状态", "运单类型", "是否超平台期望时间", "平台期望时间", "配送标品",
    "订单来源", "超平台期望送达时长", "是否超骑手T", "骑手考核时间",
    "是否超用户T", "用户期望时间",
}
OPTIONAL_WAYBILL_COLUMNS = {"是否二呼单"}
VIOLATION_COLUMNS = {
    "违规编号", "违规时间", "运单号", "团队名称", "骑手ID", "骑手名称",
    "违规分类", "违规类型", "违规原因", "违规状态", "申诉状态", "处罚",
}
ISSUE_COLUMNS = ["类型", "日期", "运单号", "骑手id", "配送员姓名", "团队名称", "事件原因", "处罚金额"]
VIOLATION_CLEAN_COLUMNS = ["违规编号", "日期", "运单号", "团队名称", "骑手id", "配送员姓名",
                           "违规分类", "违规类型", "违规原因", "违规状态", "申诉状态", "处罚金额"]
MAX_BYTES = 200 * 1024 * 1024
READ_CHUNK_ROWS = 10000
SCOPE_COLUMNS = {"代理商ID", "加盟商ID", "物流合作商ID", "商id"}
POLARS_MIN_FILE_BYTES = 2 * 1024 * 1024


def file_hash(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _read_rows(rows, required, checkpoint=None):
    rows = iter(rows)
    headers = [str(value or "").strip() for value in next(rows, ())]
    if not required.issubset(set(headers)):
        return None
    while headers and not headers[-1]:
        headers.pop()
    if not all(headers) or len(set(headers)) != len(headers):
        raise BillCollectionError("运单或服务奖惩表头存在空列或重名列")
    chunks, chunk = [], []
    for number, row in enumerate(rows, 2):
        if checkpoint is not None and number % 1000 == 0:
            checkpoint()
        if not any(value is not None and str(value).strip() for value in row):
            continue
        if len(row) < len(headers) or any(value is not None and str(value).strip() for value in row[len(headers):]):
            raise BillCollectionError(f"导出第 {number} 行列结构损坏")
        chunk.append([value.strip() if isinstance(value, str) else value for value in row[:len(headers)]])
        if len(chunk) >= READ_CHUNK_ROWS:
            chunks.append(pd.DataFrame(chunk, columns=headers, dtype=object))
            chunk = []
    if chunk:
        chunks.append(pd.DataFrame(chunk, columns=headers, dtype=object))
    return (pd.concat(chunks, ignore_index=True).infer_objects() if chunks else pd.DataFrame(columns=headers))


def polars_frame_to_pandas(frame):
    return pd.DataFrame(frame.to_dict(as_series=False), columns=frame.columns)


def _large_xlsx_is_simple(path):
    """Reuse the guarded reader's structural checks before the native path."""
    from zipfile import ZipFile
    from order_xlsx import _metadata, FastXlsxUnsupported
    probe_limit = 4 * 1024 * 1024
    try:
        with ZipFile(path) as archive:
            _, date_styles, _ = _metadata(archive)
            if date_styles:
                return False
            for name in archive.namelist():
                if not (name.startswith("xl/worksheets/") and name.endswith(".xml")):
                    continue
                with archive.open(name) as stream:
                    sample = stream.read(probe_limit)
                    if b"<f>" in sample or b"<f " in sample:
                        return False
    except FastXlsxUnsupported:
        return False
    except Exception:
        return False
    return True


def _read_xlsx_polars(path, required, checkpoint=None, optional=(), columns_only=False):
    """Read columns through Rust calamine in a single pass.

    Every value stays text: IDs and timestamps must not be coerced by Excel
    type inference. When columns_only is False, all original columns are
    retained in their exact original order. Complex files fall back to the
    guarded readers below.
    """
    import fastexcel
    import polars as pl
    if checkpoint is not None:
        checkpoint()
    if not _large_xlsx_is_simple(path):
        return None
    selected_columns = set(required) | SCOPE_COLUMNS | set(optional)
    matched = []
    try:
        excel = fastexcel.read_excel(str(path))
        for sheet_name in excel.sheet_names:
            if checkpoint is not None:
                checkpoint()
            try:
                if columns_only:
                    sheet = excel.load_sheet(
                        sheet_name,
                        use_columns=lambda col: col.name in selected_columns,
                        dtypes="string",
                    )
                else:
                    sheet = excel.load_sheet(
                        sheet_name,
                        dtypes="string",
                    )
            except Exception:
                continue
            frame = sheet.to_polars()
            if not set(required).issubset(frame.columns):
                continue
            if len(set(frame.columns)) != len(frame.columns):
                return None
            if any(not str(col or "").strip() for col in frame.columns):
                return None
            if columns_only:
                frame = frame.select(sorted(frame.columns))
            frame = frame.with_columns([
                pl.col(column).cast(pl.Utf8, strict=False).str.strip_chars()
                for column in frame.columns
            ])
            frame = frame.filter(~pl.all_horizontal([
                pl.col(column).is_null() | (pl.col(column) == "")
                for column in frame.columns
            ]))
            matched.append(polars_frame_to_pandas(frame))
    except Exception:
        return None
    if checkpoint is not None:
        checkpoint()
    return matched[0] if len(matched) == 1 else None


@measured("source_read_seconds")
def read_table(path, required, *, checkpoint=None, columns_only=False, optional=()):
    path = Path(path)
    if not path.is_file() or not 0 < path.stat().st_size <= MAX_BYTES:
        raise BillCollectionError("运单或服务奖惩原始文件缺失、为空或超过大小限制")
    try:
        if path.suffix.lower() == ".csv":
            candidates = []
            for encoding in ("utf-8-sig", "gb18030"):
                try:
                    with path.open(encoding=encoding, newline="") as source:
                        candidates = [_read_rows(csv.reader(source), required, checkpoint)]
                    break
                except UnicodeDecodeError:
                    continue
        elif path.suffix.lower() == ".xlsx":
            polars_frame = (_read_xlsx_polars(path, required, checkpoint, optional, columns_only=columns_only)
                            if path.stat().st_size > POLARS_MIN_FILE_BYTES else None)
            if polars_frame is not None:
                candidates = [polars_frame]
            else:
                from order_xlsx import read_xlsx_tables, FastXlsxUnsupported
                try:
                    candidates = read_xlsx_tables(path, required, _read_rows, checkpoint)
                except FastXlsxUnsupported:
                    book = load_workbook(path, read_only=True, data_only=True)
                    try:
                        candidates = []
                        for sheet in book:
                            sheet.reset_dimensions()
                            frame = _read_rows(sheet.iter_rows(values_only=True), required, checkpoint)
                            if frame is not None:
                                candidates.append(frame)
                    finally:
                        book.close()
        else:
            raise BillCollectionError("运单和服务奖惩仅接受已确认的 XLSX 或 CSV 导出")
        matched = [frame for frame in candidates if frame is not None]
        if len(matched) != 1:
            raise BillCollectionError("导出文件缺少约定表头或包含多个同类数据表")
        frame = matched[0]
        if columns_only:
            selected = sorted(column for column in frame.columns
                              if column in required or column in SCOPE_COLUMNS or column in optional)
            if not set(required).issubset(selected):
                raise BillCollectionError("导出文件缺少约定表头")
            frame = frame[selected]
        return frame
    except BillCollectionError:
        raise
    except Exception:
        raise BillCollectionError("运单或服务奖惩文件无法解析，核算已停止") from None


@measured("source_validate_seconds")
def validate_slice(frame, request, time_column, id_columns, *, with_dates=False):
    from parttime_source import identifier, parse_date
    from order_dates import natural_dates
    frame = frame.copy()
    for column in id_columns:
        for value in frame[column]:
            if isinstance(value, (int, float)) and abs(value) >= 10 ** 15:
                raise BillCollectionError("导出长编号必须为文本，存在精度风险")
        frame[column] = frame[column].map(identifier)
        missing = frame[column] == ""
        if column == "骑手id" and {"运单状态", "欺诈是否成立"}.issubset(frame.columns):
            unassigned_failure = frame["运单状态"].eq("配送失败") & frame["欺诈是否成立"].eq("否")
            missing &= ~unassigned_failure
        if missing.any():
            raise BillCollectionError("运单或服务奖惩关键编号缺失")
    dates = natural_dates(frame[time_column])
    if not dates.between(request.start, request.end).all():
        raise BillCollectionError("运单或服务奖惩记录超出本批日期范围")
    for column in ("代理商ID", "加盟商ID", "物流合作商ID", "商id"):
        if column in frame and any(identifier(value) != request.agency_id for value in frame[column]):
            raise BillCollectionError("运单或服务奖惩包含非目标城市数据")
    result = frame.fillna("")
    return (result, dates) if with_dates else result


@measured("penalty_clean_seconds")
def clean_violations(frame):
    from parttime_source import money, parse_date
    from order_dates import natural_dates
    result = frame.copy()
    result["日期"] = natural_dates(result["违规时间"])
    result["骑手id"] = result["骑手ID"]
    result["配送员姓名"] = result["骑手名称"]
    result["处罚金额"] = result["处罚"].map(lambda value: money(str(value).strip().removesuffix("元")))
    if result["处罚金额"].isna().any():
        raise BillCollectionError("服务奖惩处罚金额缺失，不能按零处理")
    return result[VIOLATION_CLEAN_COLUMNS]


@measured("merge_seconds")
def merge_slices(frames, identity):
    if not frames:
        raise BillCollectionError("缺少采集分批，核算已停止")
    nonempty = [frame for frame in frames if not frame.empty]
    columns = list((nonempty or frames)[0].columns)
    if any(list(frame.columns) != columns for frame in nonempty):
        raise BillCollectionError("采集批次之间表头发生变化，核算已停止")
    combined = pd.concat([frame if list(frame.columns) == columns else frame.reindex(columns=columns)
                          for frame in frames], ignore_index=True)
    duplicate_ids = combined[identity].duplicated(keep=False)
    if not duplicate_ids.any():
        return combined
    for _, group in combined.loc[duplicate_ids].groupby(identity):
        if len(group.drop_duplicates()) != 1:
            raise BillCollectionError("同一运单或违规编号出现冲突记录，核算已停止")
    return combined.drop_duplicates(subset=[identity]).reset_index(drop=True)


def daily_count_basis(actual, daily, snapshot=None, task_id=None):
    """Historical days must match; today's export is a bounded live snapshot."""
    mismatch = {day for day, count in daily.items() if actual.get(day, 0) != count}
    if not mismatch:
        return "daily_verified"
    try:
        if not isinstance(snapshot, dict):
            raise ValueError()
        day, before, after = snapshot["date"], snapshot["before"], snapshot["after"]
        started, checked = snapshot["started_at"], snapshot["checked_at"]
        zone = dt.timezone(dt.timedelta(hours=8))
        if (not isinstance(task_id, str) or not task_id.isdigit() or snapshot["task_id"] != task_id
                or type(before) is not int or type(after) is not int or not 0 <= before <= after
                or day not in daily or daily[day] != before or mismatch != {day}
                or any(type(value) not in (int, float) or not math.isfinite(value) for value in (started, checked))
                or not 0 < started <= checked
                or dt.datetime.fromtimestamp(started, zone).date().isoformat() != day
                or dt.datetime.fromtimestamp(checked, zone).date().isoformat() != day
                or not before <= actual.get(day, 0) <= after):
            raise ValueError()
        return "live_snapshot_verified"
    except (ValueError, KeyError, TypeError, OverflowError, OSError):
        raise BillCollectionError("本批运单文件逐日行数与平台查询不一致，缺少有效实时快照核对记录") from None


def prepare_order_slice(download, raw, plan, start, end, include_violations, *, checkpoint=None):
    from fengshen_orders import OrderRequest
    if (download.get("dataset") != "issue_orders" or download.get("status") != "success"
            or download.get("agency_id") != plan.agency_id or download.get("start") != start
            or download.get("end") != end or download.get("time_basis") != "tracking_finish"
            or download.get("merchant_group") != "物流合作商" or download.get("all_city_riders") is not True):
        raise BillCollectionError("运单采集批次的城市、完成时间口径或范围未经确认")
    request = OrderRequest(start, end, plan.agency_id)
    base = (Path(raw) / "issue_orders" / (start + "_" + end)).resolve()
    paths, checks = download.get("files", {}), download.get("file_checks", {})
    expected_files = {"waybills", "violations"} if include_violations else {"waybills"}
    if set(paths) != expected_files:
        raise BillCollectionError("本批缺少运单或服务奖惩原始文件")
    if not isinstance(checks, dict) or set(checks) != set(paths):
        raise BillCollectionError("本批原始文件缺少完整性校验记录")
    frames, dates = [], None
    for key, required, date_column, id_columns in (
        ("waybills", WAYBILL_COLUMNS, "运单完成时间", ("运单id", "骑手id")),
        ("violations", VIOLATION_COLUMNS, "违规时间", ("违规编号", "运单号", "骑手ID")),
    ):
        if key not in expected_files:
            continue
        if checkpoint is not None:
            checkpoint()
        path = (base / paths[key]).resolve()
        if not path.is_relative_to(base):
            raise BillCollectionError("运单采集文件路径越界")
        proof = checks[key]
        if (not isinstance(proof, dict) or proof.get("path") != paths[key] or not path.is_file()
                or proof.get("bytes") != path.stat().st_size or proof.get("sha256") != file_hash(path)):
            raise BillCollectionError("本批原始文件完整性校验失败")
        frame, frame_dates = validate_slice(read_table(path, required, checkpoint=checkpoint,
                                                       columns_only=(key == "violations"),
                                                       optional=OPTIONAL_WAYBILL_COLUMNS if key == "waybills" else ()),
                                            request, date_column, id_columns, with_dates=True)
        frames.append(frame)
        if key == "waybills":
            dates = frame_dates
    expected, daily = download.get("expected_waybills"), download.get("expected_waybills_by_date")
    count_basis = "batch_total"
    if daily is not None:
        days = {(dt.date.fromisoformat(start) + dt.timedelta(days=n)).isoformat()
                for n in range((dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days + 1)}
        if (not isinstance(daily, dict) or set(daily) != days
                or any(type(value) is not int or value < 0 for value in daily.values())):
            raise BillCollectionError("本批运单逐日校验记录不完整")
        actual = dates.value_counts().to_dict()
        count_basis = daily_count_basis(actual, daily, download.get("live_day_snapshot"), download.get("task_id"))
    if expected is not None and (type(expected) is not int or expected < 0 or (daily is None and expected != len(frames[0]))):
        raise BillCollectionError("本批运单文件行数与平台查询总数不一致")
    proof = {"start": start, "end": end, "waybills": len(frames[0]), "count_basis": count_basis,
             "query_total": expected, "batch_total_inconsistent": expected is not None and expected != len(frames[0])}
    if count_basis == "live_snapshot_verified":
        proof["live_day_snapshot"] = {**download["live_day_snapshot"], "exported": actual[download["live_day_snapshot"]["date"]]}
    if include_violations:
        proof["violations"] = len(frames[1])
    return {"waybills": frames[0], "violations": frames[1] if include_violations else None, "proof": proof}


@measured("finalize_seconds")
def prepare_order_files(downloads, raw, inputs, plan, batches, selected_kinds=None, *,
                        prepared_slices=None, separation_include=None, issue_rules=None,
                        problem_csv_only=False):
    from fengshen_orders import OrderRequest
    from order_dates import natural_dates
    if isinstance(selected_kinds, str):
        raise BillCollectionError("运单输出类型必须是欺诈单、问题单的非空集合")
    try:
        selected_kinds = {"欺诈单", "问题单"} if selected_kinds is None else set(selected_kinds)
    except TypeError:
        raise BillCollectionError("运单输出类型必须是欺诈单、问题单的非空集合") from None
    if not selected_kinds or not selected_kinds.issubset({"欺诈单", "问题单"}):
        raise BillCollectionError("运单输出类型必须是欺诈单、问题单的非空集合")
    include_violations = "问题单" in selected_kinds
    expected_files = {"waybills", "violations"} if include_violations else {"waybills"}
    if len(downloads) != len(batches):
        raise BillCollectionError("运单或服务奖惩采集分批不完整")
    waybills, violations = [], []
    proofs = []
    if prepared_slices is not None and len(prepared_slices) != len(batches):
        raise BillCollectionError("已处理的运单分批不完整")
    lazy = prepared_slices is not None and hasattr(prepared_slices, "merge") and hasattr(prepared_slices, "proof")
    for number, (download, (start, end)) in enumerate(zip(downloads, batches)):
        if lazy:
            proof = prepared_slices.proof(number)
        else:
            prepared = (prepare_order_slice(download, raw, plan, start, end, include_violations)
                        if prepared_slices is None else prepared_slices[number])
            proof = prepared["proof"]
            waybills.append(prepared["waybills"])
            if include_violations:
                violations.append(prepared["violations"])
        if proof["start"] != start or proof["end"] != end:
            raise BillCollectionError("已处理的运单分批日期不一致")
        proofs.append(proof)
    orders = prepared_slices.merge("waybills") if lazy else merge_slices(waybills, "运单id")
    waybills.clear()
    if include_violations:
        merged = prepared_slices.merge("violations") if lazy else merge_slices(violations, "违规编号")
        violations.clear()
        penalties = clean_violations(merged)
        del merged
    else:
        penalties = clean_violations(pd.DataFrame(columns=sorted(VIOLATION_COLUMNS)))
    if any(value not in ("是", "否") for value in orders["欺诈是否成立"]):
        raise BillCollectionError("欺诈是否成立出现未确认状态，核算已停止")
    cleaner = DataCleaner.from_frames(orders, penalties, copy=False,
                                      issue_rules=(issue_rules or {}).get(plan.city))
    # 问题单汇总依然需要在内存识别欺诈运单，避免把同一运单重复列入问题单。
    kinds = cleaner.run(issue_types(plan.city) if include_violations else ["欺诈单"])
    service_excluded_rows = len(penalties) - len(cleaner.bad_unit_data)
    service_rows = len(penalties)
    del orders, penalties
    cleaner.waybill_data = None
    cleaner.bad_unit_data = None
    fraud = kinds["欺诈单"]
    result = {"order_batches": proofs}
    if "欺诈单" in selected_kinds:
        result["欺诈单"] = {"rows": len(fraud), "status": "empty" if fraud.empty else "validated", "filtered_by_applicants": False}
    if include_violations:
        # Build the original summary in memory; do not merge with historical output directories.
        summary = MergePenaltyRecords.__new__(MergePenaltyRecords).build_sum_data(kinds)
        if any(pd.isna(value) or str(value).strip() == "" for value in summary["骑手id"]):
            raise BillCollectionError("问题单骑手编号缺失，核算已停止")
        # Payroll matches natural days; mixed date/timestamp CSV values lose dates downstream.
        summary["日期"] = natural_dates(summary["日期"])
        details, detail_proofs = _problem_details(kinds, separation_include)
        del kinds
        summarised, summary_proof = _filter_sites(summary, separation_include, "问题单汇总")
        del summary
        counts = summarised["类型"].value_counts().to_dict()
        result["问题单"] = {"rows": len(summarised),
                            "status": "empty" if summarised.empty else "validated",
                            "filtered_by_applicants": False,
                            "type_counts": {kind: int(counts.get(kind, 0))
                                            for kind in issue_types(plan.city) if kind != "欺诈单"},
                            "service_rows": service_rows,
                            "service_excluded_rows": service_excluded_rows}
        if separation_include is not None:
            result["问题单"]["separation_filter"] = {
                "direction": "only" if separation_include else "exclude",
                "summary": summary_proof, "details": detail_proofs}
    if "欺诈单" in selected_kinds:
        write_order_csv(fraud, Path(inputs) / (plan.city + "-欺诈单_auto.csv"))
    if include_violations:
        _write_problem_deliverables(summarised, details, problem_paths(inputs, plan.city),
                                    csv_only=problem_csv_only)
    return result


@measured("csv_write_seconds")
def write_order_csv(frame, path):
    frame.to_csv(path, encoding="utf-8-sig", index=False, chunksize=10000)


def problem_paths(inputs, city):
    base = Path(inputs)
    return {"csv": base / (city + "-问题单_auto.csv"),
            "summary": base / (city + "-问题单汇总_auto.xlsx"),
            "detail": base / (city + "-问题单明细_auto.xlsx")}


def _site_column(frame):
    for column in ("团队名称", "站点名称"):
        if column in frame.columns:
            return column
    return None


def _filter_sites(frame, include, label):
    if include is None:
        return frame, None
    column = _site_column(frame)
    if column is None:
        raise BillCollectionError("问题单" + str(label) + "缺少站点列，无法执行取分离过滤")
    marked = frame[column].map(
        lambda value: MARK in str(value if value is not None else "")).to_numpy(dtype=bool)
    selected = frame.loc[marked] if include else frame.loc[~marked]
    return selected, {"column": column, "rows_before": len(frame), "rows_after": len(selected)}


def _problem_details(kinds, include):
    fraud = kinds.get("欺诈单")
    fraud_ids = fraud["运单id"] if isinstance(fraud, pd.DataFrame) and not fraud.empty else None
    details, proofs = [], []
    for name, source in kinds.items():
        if name == "欺诈单" or not isinstance(source, pd.DataFrame) or source.empty:
            continue
        data = source
        if fraud_ids is not None:
            if "运单号" in data.columns:
                data = data.loc[~data["运单号"].isin(fraud_ids)]
            elif "运单id" in data.columns:
                data = data.loc[~data["运单id"].isin(fraud_ids)]
        if data.empty:
            continue
        data, proof = _filter_sites(data, include, "明细")
        if proof is not None:
            proofs.append({"sheet": name, **proof})
        if not data.empty:
            details.append((name, data))
    return details, proofs


def _prepare_xlsx_column(series):
    from decimal import Decimal
    if pd.api.types.is_datetime64_any_dtype(series):
        return [value.to_pydatetime() if pd.notna(value) else None for value in series]
    converted = []
    for value in series.tolist():
        if value is None or value is pd.NA or value is pd.NaT or (isinstance(value, float) and math.isnan(value)):
            converted.append(None)
        elif isinstance(value, pd.Timestamp):
            converted.append(value.to_pydatetime())
        elif isinstance(value, Decimal):
            converted.append(str(value))
        else:
            converted.append(value)
    return converted


@measured("xlsx_write_seconds")
def _write_xlsx_sheets(path, sheets):
    import xlsxwriter
    workbook = xlsxwriter.Workbook(str(path), {
        "default_date_format": "yyyy-mm-dd hh:mm:ss",
        "strings_to_numbers": False,
        "strings_to_urls": False,
        "strings_to_formulas": False,
    })
    try:
        header_fmt = workbook.add_format({"bold": True})
        for name, frame in sheets:
            worksheet = workbook.add_worksheet(name)
            headers = [str(column) for column in frame.columns]
            if headers:
                worksheet.write_row(0, 0, headers, header_fmt)
            if frame.empty or not headers:
                continue
            columns = [_prepare_xlsx_column(frame[column]) for column in frame.columns]
            write_row = worksheet.write_row
            for row_index, row in enumerate(zip(*columns), 1):
                write_row(row_index, 0, row)
    finally:
        workbook.close()


def _write_xlsx(frame, path, sheet):
    _write_xlsx_sheets(path, [(sheet, frame)])


def _nonempty_counts(frame):
    if frame.empty:
        return [0] * len(frame.columns)
    counts = []
    for column in frame.columns:
        values = frame[column]
        counts.append(int((values.notna() & values.astype(str).str.strip().ne("")).sum()))
    return counts


def _verify_workbook_fastexcel(path, sheets):
    import fastexcel
    excel = fastexcel.read_excel(str(path))
    names = set(excel.sheet_names)
    for sheet, frame in sheets:
        if sheet not in names:
            raise BillCollectionError("问题单写入缺少工作表，已停止发布")
        expected_headers = [str(column) for column in frame.columns]
        loaded = excel.load_sheet(sheet, dtypes="string").to_polars()
        if list(loaded.columns) != expected_headers:
            raise BillCollectionError("问题单写入表头不完整，已停止发布")
        if loaded.is_empty():
            counts = [0] * len(expected_headers)
        else:
            counts = [
                int((loaded[column].is_not_null() & (loaded[column].str.strip_chars() != "")).sum())
                for column in loaded.columns
            ]
        if counts != _nonempty_counts(frame):
            raise BillCollectionError("问题单写入内容不完整，已停止发布")


def _verify_workbook(path, sheets):
    if not sheets:
        return
    try:
        _verify_workbook_fastexcel(path, sheets)
        return
    except BillCollectionError:
        raise
    except Exception:
        pass
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet, frame in sheets:
            if sheet not in book.sheetnames:
                raise BillCollectionError("问题单写入缺少工作表，已停止发布")
            rows = book[sheet].iter_rows(values_only=True)
            header = next(rows, ())
            if list(header) != [str(column) for column in frame.columns]:
                raise BillCollectionError("问题单写入表头不完整，已停止发布")
            counts = [0] * len(header)
            for row in rows:
                for index, value in enumerate(row):
                    if value is not None and str(value).strip() != "":
                        counts[index] += 1
            if counts != _nonempty_counts(frame):
                raise BillCollectionError("问题单写入内容不完整，已停止发布")
    finally:
        book.close()


def _verify_sheet(path, sheet, frame):
    _verify_workbook(path, [(sheet, frame)])


def _write_problem_deliverables(summary, details, targets, *, csv_only=False):
    directory = targets["csv"].parent
    specs = (("csv", ".csv"),) if csv_only else (("csv", ".csv"), ("summary", ".xlsx"), ("detail", ".xlsx"))
    temporary = {key: directory / (".问题单_" + uuid.uuid4().hex + suffix)
                 for key, suffix in specs}
    try:
        write_order_csv(summary, temporary["csv"])
        if not csv_only:
            _write_xlsx_sheets(temporary["summary"], [("问题单汇总", summary)])
            _write_xlsx_sheets(temporary["detail"], details if details else [("Sheet1", pd.DataFrame())])
            _verify_workbook(temporary["summary"], [("问题单汇总", summary)])
            _verify_workbook(temporary["detail"], details)
        for key in temporary:
            os.replace(temporary[key], targets[key])
    except Exception:
        for path in temporary.values():
            path.unlink(missing_ok=True)
        raise
