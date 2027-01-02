"""One local parser process overlaps serial platform collection.

Historical cache contains validated source records, never calculated penalties,
sessions or signed URLs. Today's records are always obtained from the platform.
"""
from concurrent.futures import Future, ProcessPoolExecutor, TimeoutError as FutureTimeout
from contextlib import contextmanager
import datetime as dt
import gzip
import hashlib
import io
import json
import multiprocessing
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

import pandas as pd

from fengshen_bill import BillCollectionError, atomic_json
from fengshen_orders import SHANGHAI, ORDER_BATCH_SPAN
from order_metrics import measured, measurements, worker_measurements
from order_dates import natural_dates
from order_sources import (prepare_order_slice, validate_slice, WAYBILL_COLUMNS,
                           VIOLATION_COLUMNS, file_hash, merge_slices, polars_frame_to_pandas)

SCHEMA_VERSION = "orders-source-v4"
CACHE_SECONDS = 24 * 60 * 60
CACHE_BATCH_BYTES = 200 * 1024 * 1024


def _json_default(value):
    if isinstance(value, (dt.datetime, dt.date)):
        return {"$date": value.isoformat(), "$kind": type(value).__name__}
    if hasattr(value, "item"):
        return value.item()
    raise TypeError("原始表格包含不支持的单元格类型")


def _json_hook(value):
    if set(value) == {"$date", "$kind"}:
        return (dt.date.fromisoformat(value["$date"]) if value["$kind"] == "date"
                else dt.datetime.fromisoformat(value["$date"]))
    return value


FRAME_VERSION = "orders-blocks-v1"
FRAME_BLOCK_ROWS = 10000


def _write_frame(frame, stream):
    # Bounded blocks eliminate one JSON encoder/decoder call per source row.
    stream.write((json.dumps({"format": FRAME_VERSION, "columns": list(frame.columns)}, ensure_ascii=False) + "\n").encode())
    rows = []
    for row in frame.itertuples(index=False, name=None):
        rows.append(row)
        if len(rows) >= FRAME_BLOCK_ROWS:
            stream.write((json.dumps(rows, ensure_ascii=False, default=_json_default) + "\n").encode())
            rows = []
    if rows:
        stream.write((json.dumps(rows, ensure_ascii=False, default=_json_default) + "\n").encode())


def _read_frame(stream, checkpoint=None):
    header = json.loads(stream.readline())
    legacy = isinstance(header, list)
    if not legacy and (not isinstance(header, dict) or header.get("format") != FRAME_VERSION):
        raise ValueError("缓存格式版本异常")
    columns = header if legacy else header.get("columns")
    if not isinstance(columns, list) or not all(isinstance(value, str) for value in columns) or len(columns) != len(set(columns)):
        raise ValueError("缓存表头异常")
    chunks, rows = [], []
    for number, line in enumerate(stream):
        if checkpoint is not None and (not legacy or number % 1000 == 0):
            checkpoint()
        block = json.loads(line, object_hook=_json_hook)
        block = [block] if legacy else block
        if not isinstance(block, list) or (not legacy and len(block) > FRAME_BLOCK_ROWS):
            raise ValueError("缓存数据块异常")
        for row in block:
            if not isinstance(row, list) or len(row) != len(columns):
                raise ValueError("缓存记录异常")
            rows.append(row)
            if len(rows) >= FRAME_BLOCK_ROWS:
                chunks.append(pd.DataFrame(rows, columns=columns, dtype=object))
                rows = []
    if rows:
        chunks.append(pd.DataFrame(rows, columns=columns, dtype=object))
    return pd.concat(chunks, ignore_index=True).infer_objects() if chunks else pd.DataFrame(columns=columns)


class PreparedSlices:
    """Keep receipts, not decoded frames, until one source kind is needed."""
    def __init__(self, references, include_violations, checkpoint=lambda: None, timings=None,
                 *, verify_hashes=True):
        self.references = references
        self.include_violations = include_violations
        self.checkpoint = checkpoint
        self.timings = timings if timings is not None else {}
        self.verify_hashes = bool(verify_hashes)

    def __len__(self):
        return len(self.references)

    def proof(self, number):
        return self.references[number]["proof"]

    def _load(self, ref, kind):
        self.checkpoint()
        started = time.perf_counter()
        path = ref["files"][kind]
        if self.verify_hashes and file_hash(path) != ref["hashes"][kind]:
            raise BillCollectionError("本地预处理文件完整性校验失败")
        try:
            return load_frame(path, checkpoint=self.checkpoint)
        finally:
            self.timings["load_seconds"] = self.timings.get("load_seconds", 0) + time.perf_counter() - started

    def __getitem__(self, number):
        ref = self.references[number]
        return {"waybills": self._load(ref, "waybills"),
                "violations": self._load(ref, "violations") if self.include_violations else None,
                "proof": ref["proof"]}

    def merge(self, kind):
        frames = []
        try:
            for ref in self.references:
                frames.append(self._load(ref, kind))
            return merge_slices(frames, "运单id" if kind == "waybills" else "违规编号")
        finally:
            frames.clear()


def _pandas_to_polars(frame):
    import polars as pl
    if frame.empty:
        return pl.DataFrame(schema={str(column): pl.Utf8 for column in frame.columns})
    try:
        series_list = []
        for column in frame.columns:
            name = str(column)
            col = frame[column]
            kind = col.dtype.kind
            if kind in ("i", "u", "b"):
                series_list.append(pl.Series(name, col.to_numpy()))
            elif kind == "f":
                series_list.append(pl.Series(name, col.to_numpy(), nan_to_null=True))
            else:
                if col.notna().all():
                    series_list.append(pl.Series(name, col.tolist(), strict=False))
                else:
                    cleaned = col.astype(object).where(col.notna(), None)
                    series_list.append(pl.Series(name, cleaned.tolist(), strict=False))
        return pl.DataFrame(series_list)
    except Exception:
        data = {}
        for column in frame.columns:
            values = []
            for value in frame[column].tolist():
                if (value is None or value is pd.NA or value is pd.NaT
                        or (isinstance(value, float) and value != value)):
                    values.append(None)
                else:
                    values.append(value)
            data[str(column)] = values
        return pl.DataFrame(data, strict=False)


@measured("spool_write_seconds")
def dump_frame(frame, path):
    path = Path(path)
    if path.suffix.lower() == ".parquet":
        try:
            import polars as pl
            # 临时预处理分片在任务结束后即清理，使用 lz4 压缩兼顾极速读写与低内存占用（完整保留全部 73 列）
            _pandas_to_polars(frame).write_parquet(path, compression="lz4")
            return
        except Exception:
            # Keep the old transport when arbitrary Python objects cannot be
            # represented without pyarrow; load_frame detects the gzip magic.
            with gzip.open(path, "wb", compresslevel=1) as stream:
                _write_frame(frame, stream)
            return
    with gzip.open(path, "wb", compresslevel=1) as stream:
        _write_frame(frame, stream)


@measured("spool_read_seconds")
def load_frame(path, *, checkpoint=None):
    path = Path(path)
    with path.open("rb") as probe:
        magic = probe.read(4)
    if magic == b"PAR1":
        import polars as pl
        if checkpoint is not None:
            checkpoint()
        frame = polars_frame_to_pandas(pl.read_parquet(path))
        if checkpoint is not None:
            checkpoint()
        return frame
    with gzip.open(path, "rb") as stream:
        return _read_frame(stream, checkpoint=checkpoint)


class CacheMiss(BillCollectionError):
    pass


class OrderCache:
    def __init__(self, path, *, today=None, clock=time.time):
        self.path, self.clock = Path(path), clock
        self.today = today or dt.datetime.now(SHANGHAI).date().isoformat()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS slices (agency TEXT,day TEXT,kind TEXT,version TEXT,"
                       "captured REAL,payload BLOB,digest TEXT,rows INTEGER,source_json TEXT,"
                       "PRIMARY KEY(agency,day,kind,version))")
            db.execute("DELETE FROM slices WHERE captured < ?", (self.clock() - 7 * CACHE_SECONDS,))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.row_factory = sqlite3.Row
            with db:
                yield db
        finally:
            db.close()

    @measured("cache_read_seconds")
    def get(self, agency, day, kind, *, decode=True):
        if day >= self.today:
            raise CacheMiss("当天资料必须刷新")
        with self.connect() as db:
            row = db.execute("SELECT * FROM slices WHERE agency=? AND day=? AND kind=? AND version=?",
                             (agency, day, kind, SCHEMA_VERSION)).fetchone()
        if (row is None or not 0 <= self.clock() - row["captured"] < CACHE_SECONDS
                or hashlib.sha256(row["payload"]).hexdigest() != row["digest"]):
            raise CacheMiss("历史缓存缺失、过期或完整性校验失败")
        if not decode:
            return None
        try:
            payload = row["payload"]
            if payload[:4] == b"PAR1":
                import polars as pl
                frame = polars_frame_to_pandas(pl.read_parquet(io.BytesIO(payload)))
            else:
                with gzip.GzipFile(fileobj=io.BytesIO(payload), mode="rb") as stream:
                    frame = _read_frame(stream)
            required = WAYBILL_COLUMNS if kind == "waybills" else VIOLATION_COLUMNS
            if not required.issubset(frame.columns) or len(frame) != row["rows"]:
                raise ValueError()
            request = SimpleNamespace(start=day, end=day, agency_id=agency)
            frame = validate_slice(frame, request, "运单完成时间" if kind == "waybills" else "违规时间",
                                  ("运单id", "骑手id") if kind == "waybills" else ("违规编号", "运单号", "骑手ID"))
            frame.attrs["cache_order"] = json.loads(row["source_json"])
            return frame
        except Exception:
            raise CacheMiss("历史缓存内容校验失败，需重新获取") from None

    @staticmethod
    def _encode_payload(frame):
        buffer = io.BytesIO()
        try:
            _pandas_to_polars(frame).write_parquet(buffer, compression="zstd")
        except Exception:
            buffer = io.BytesIO()
            with gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=1) as stream:
                _write_frame(frame, stream)
        return buffer.getvalue()

    @measured("cache_write_seconds")
    def put(self, agency, day, kind, frame, captured, source):
        if day >= self.today or not 0 <= self.clock() - captured < CACHE_SECONDS:
            return
        payload = self._encode_payload(frame)
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO slices VALUES(?,?,?,?,?,?,?,?,?)",
                       (agency, day, kind, SCHEMA_VERSION, captured, payload,
                        hashlib.sha256(payload).hexdigest(), len(frame), json.dumps(source)))

    @measured("cache_write_seconds")
    def put_many(self, agency, kind, entries, captured):
        if not 0 <= self.clock() - captured < CACHE_SECONDS:
            return
        rows = []
        for day, frame, source in entries:
            if day >= self.today:
                continue
            payload = self._encode_payload(frame)
            rows.append((agency, day, kind, SCHEMA_VERSION, captured, payload,
                         hashlib.sha256(payload).hexdigest(), len(frame), json.dumps(source)))
        if not rows:
            return
        with self.connect() as db:
            db.executemany("INSERT OR REPLACE INTO slices VALUES(?,?,?,?,?,?,?,?,?)", rows)

    def available(self, agency, day, include_violations):
        try:
            for kind in (("waybills", "violations") if include_violations else ("waybills",)):
                self.get(agency, day, kind, decode=False)
            return True
        except CacheMiss:
            return False


def _days(start, end):
    first, last = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    return [(first + dt.timedelta(days=n)).isoformat() for n in range((last - first).days + 1)]


@worker_measurements
def _worker_prepare(download, raw, plan_data, include_violations, spool, cache_path, today, cancel_path):
    def checkpoint():
        if Path(cancel_path).exists():
            raise BillCollectionError("任务已取消")
    checkpoint()
    started = time.perf_counter()
    plan = SimpleNamespace(**plan_data)
    prepared = prepare_order_slice(download, raw, plan, download["start"], download["end"], include_violations,
                                   checkpoint=checkpoint)
    cache = OrderCache(cache_path, today=today) if cache_path else None
    source_dir = Path(raw) / "issue_orders" / (download["start"] + "_" + download["end"])
    captured = min((source_dir / name).stat().st_mtime for name in download["files"].values()) if cache is not None else 0.0
    source = {"task_id": download.get("task_id"), "file_checks": download["file_checks"]}
    source_bytes = sum(int(value.get("bytes") or 0) for value in download["file_checks"].values()
                       if isinstance(value, dict))
    cache_enabled = (cache is not None) and (source_bytes <= CACHE_BATCH_BYTES)
    files = {}
    for kind in (("waybills", "violations") if include_violations else ("waybills",)):
        if Path(cancel_path).exists():
            raise BillCollectionError("任务已取消")
        frame = prepared[kind]
        if cache_enabled:
            date_values = natural_dates(frame["运单完成时间" if kind == "waybills" else "违规时间"])
            entries = []
            for day in _days(download["start"], download["end"]):
                selected = date_values.eq(day)
                entries.append((day, frame.loc[selected], {
                    **source, "batch": download["start"] + "_" + download["end"],
                    "positions": [int(index) for index in frame.index[selected]],
                }))
            cache.put_many(plan.agency_id, kind, entries, captured)
        path = Path(spool) / (download["start"] + "_" + download["end"] + "_" + kind + ".parquet")
        dump_frame(frame, path)
        files[kind] = str(path)
    return {"files": files, "hashes": {kind: file_hash(path) for kind, path in files.items()},
            "proof": prepared["proof"], "seconds": time.perf_counter() - started}


def _cached_prepare_polars(cache, agency_id, days, kind, spool_path):
    import polars as pl
    if not days or any(day >= cache.today for day in days):
        return None
    now = cache.clock()
    with cache.connect() as db:
        rows = db.execute(
            "SELECT day, captured, payload, digest, rows, source_json FROM slices "
            "WHERE agency=? AND kind=? AND version=? AND day>=? AND day<=?",
            (agency_id, kind, SCHEMA_VERSION, days[0], days[-1]),
        ).fetchall()
    by_day = {row["day"]: row for row in rows}
    if not set(days).issubset(by_day):
        raise CacheMiss("历史缓存缺失、过期或完整性校验失败")
    required = WAYBILL_COLUMNS if kind == "waybills" else VIOLATION_COLUMNS
    identity = "运单id" if kind == "waybills" else "违规编号"
    pieces = []
    counts = {}
    for day in days:
        row = by_day[day]
        payload = row["payload"]
        if (not 0 <= now - row["captured"] < CACHE_SECONDS
                or hashlib.sha256(payload).hexdigest() != row["digest"]):
            raise CacheMiss("历史缓存缺失、过期或完整性校验失败")
        if payload[:4] != b"PAR1":
            return None
        df = pl.read_parquet(io.BytesIO(payload))
        if not required.issubset(df.columns) or df.height != row["rows"]:
            raise CacheMiss("历史缓存内容校验失败，需重新获取")
        counts[day] = df.height
        order = json.loads(row["source_json"])
        positions = order.get("positions")
        if positions is None:
            positions = list(range(df.height))
        if len(positions) != df.height:
            raise CacheMiss("历史缓存排序信息损坏")
        df = df.with_columns(
            pl.lit(str(order.get("batch", day))).alias("__source_batch"),
            pl.Series("__source_position", positions, dtype=pl.Int64),
        )
        pieces.append(df)
    columns = list(pieces[0].columns)
    if any(list(df.columns) != columns for df in pieces[1:]):
        return None
    combined = pl.concat(pieces, how="vertical")
    if combined.height > 0:
        combined = combined.sort(["__source_batch", "__source_position"], maintain_order=True)
    combined = combined.drop(["__source_batch", "__source_position"])
    if combined.height > 0 and combined[identity].is_duplicated().any():
        return None
    combined.write_parquet(spool_path, compression="zstd")
    return counts, combined.height


@worker_measurements
def _cached_prepare(cache_path, today, plan_data, include_violations, spool):
    plan = SimpleNamespace(**plan_data)
    cache = OrderCache(cache_path, today=today)
    days, frames, counts = _days(plan.start, plan.end), {}, {}
    violations_height = 0
    for kind in (("waybills", "violations") if include_violations else ("waybills",)):
        path = Path(spool) / (plan.start + "_" + plan.end + "_" + kind + ".parquet")
        fast_result = _cached_prepare_polars(cache, plan.agency_id, days, kind, path)
        if fast_result is not None:
            day_counts, total_height = fast_result
            if kind == "waybills":
                counts = day_counts
            else:
                violations_height = total_height
            frames[kind] = str(path)
            continue
        pieces = [cache.get(plan.agency_id, day, kind) for day in days]
        if kind == "waybills":
            counts = dict(zip(days, map(len, pieces)))
        ordered = []
        for piece, day in zip(pieces, days):
            order = piece.attrs.get("cache_order", {})
            positions = order.get("positions", list(range(len(piece))))
            if len(positions) != len(piece):
                raise CacheMiss("历史缓存排序信息损坏")
            piece.attrs = {}
            piece["__source_batch"] = order.get("batch", day)
            piece["__source_position"] = positions
            ordered.append(piece)
        frame = pd.concat(ordered, ignore_index=True).sort_values(["__source_batch", "__source_position"], kind="stable")
        frame = frame.drop(columns=["__source_batch", "__source_position"]).reset_index(drop=True)
        frame = merge_slices([frame], "运单id" if kind == "waybills" else "违规编号")
        if kind == "violations":
            violations_height = len(frame)
        dump_frame(frame, path)
        frames[kind] = str(path)
    return {"files": frames, "hashes": {kind: file_hash(path) for kind, path in frames.items()},
            "counts": counts, "proof": {"start": plan.start, "end": plan.end,
             "waybills": sum(counts.values()), "count_basis": "daily_verified", "query_total": sum(counts.values()),
             "batch_total_inconsistent": False, **({"violations": violations_height} if include_violations else {})}, "seconds": 0}


@worker_measurements
def _worker_generate_deliverables(references, downloads, raw, generated, plan_data, batches,
                                  selected_kinds, separation_include, issue_rules,
                                  include_violations, cancel_path,
                                  problem_csv_only=False, export_all_city_send=False):
    from order_sources import prepare_order_files
    def checkpoint():
        if Path(cancel_path).exists():
            raise BillCollectionError("任务已取消")
    checkpoint()
    worker_timings = {}
    # finish_and_generate 在派发前已通过 load_prepared() 完成全部分片 SHA-256 校验，此处免重复全盘哈希
    prepared = PreparedSlices(references, include_violations, checkpoint, {"timings": worker_timings},
                              verify_hashes=False)
    plan = SimpleNamespace(**plan_data)
    result = prepare_order_files(
        downloads, Path(raw), Path(generated), plan, batches,
        selected_kinds=selected_kinds,
        separation_include=separation_include,
        issue_rules=issue_rules,
        prepared_slices=prepared,
        problem_csv_only=problem_csv_only,
        export_all_city_send=export_all_city_send,
    )
    return {"result": result, "load_seconds": prepared.timings.get("load_seconds", 0.0)}


class OrderPipeline:
    def __init__(self, raw, plan, selected, cache_path, cancelled, progress=lambda _: None, *, refresh=False):
        self.raw, self.plan, self.selected = Path(raw), plan, selected
        self.include_violations, self.cancelled, self.progress = "problem" in selected, cancelled, progress
        self.cache = OrderCache(cache_path) if cache_path is not None else None
        self.refresh = True if self.cache is None else bool(refresh)
        self.spool = self.raw / "order_processed" / "prepared"
        self.spool.mkdir(parents=True, exist_ok=True)
        self.cancel_path = self.spool / ".cancelled"
        self.metrics = {"batches": 0, "downloaded": 0, "processed": 0, "cached_days": 0,
                        "obtained": 0, "download_bytes": 0, "processed_rows": 0, "stage": "collecting",
                        "collection_seconds": 0, "cache_seconds": 0}
        self.started = time.perf_counter()
        self.references, self.downloads, self.futures = [], [], []
        self.jobs, self.results, self.failures = {}, {}, {}

    def emit(self, stage=None):
        if stage:
            self.metrics["stage"] = stage
        ready = []
        for future in self.futures:
            if not future.done() or future.cancelled():
                continue
            try:
                result = self.results.get(future)
                if result is None:
                    result = future.result()
                    self.results[future] = result
                ready.append(result)
            except Exception as exc:
                if self.cancelled.is_set():
                    raise
                self.failures.setdefault(future, exc)
        self.metrics.update(processed=len(ready), processed_rows=sum(x["proof"]["waybills"] for x in ready),
                            elapsed_seconds=round(time.perf_counter() - self.started, 1))
        self.progress(dict(self.metrics))

    def _settle(self, future):
        """Record a finished local batch without aborting the platform collection."""
        try:
            value = self._wait(future)
        except Exception as exc:
            if self.cancelled.is_set():
                raise
            self.failures.setdefault(future, exc)
        else:
            self.results.setdefault(future, value)

    def _reference(self, future):
        if future in self.failures:
            return self._retry_prepare(future)
        try:
            value = self._wait(future)
        except Exception as exc:
            if self.cancelled.is_set():
                raise
            self.failures[future] = exc
            return self._retry_prepare(future)
        self.results.setdefault(future, value)
        return value

    def _retry_prepare(self, future):
        """Retry a failed local batch after every platform export has been collected."""
        job = self.jobs.get(future)
        if job is None:
            error = self.failures[future]
            detail = str(error) if isinstance(error, BillCollectionError) else type(error).__name__
            raise BillCollectionError(f"运单本地预处理失败：{detail}") from None
        label, args = job
        if self.cancelled.is_set():
            raise BillCollectionError("任务已取消")
        try:
            value = _worker_prepare(*args)
        except BillCollectionError as exc:
            raise BillCollectionError(
                f"运单批次 {label} 本地预处理失败：{exc}；"
                "平台原始文件已全部下载，重新继续任务即可复用，无需重复导出") from None
        except Exception as exc:
            raise BillCollectionError(
                f"运单批次 {label} 本地预处理失败（{type(exc).__name__}）；"
                "平台原始文件已全部下载，重新继续任务即可复用，无需重复导出") from None
        self.results[future] = value
        self.failures.pop(future, None)
        return value

    def segments(self):
        segments = []
        for day in _days(self.plan.start, self.plan.end):
            cached = (
                not self.refresh
                and self.cache is not None
                and self.cache.available(self.plan.agency_id, day, self.include_violations)
            )
            if segments and segments[-1][2] == cached and len(_days(segments[-1][0], day)) <= ORDER_BATCH_SPAN:
                segments[-1] = (segments[-1][0], day, cached)
            else:
                segments.append((day, day, cached))
        return segments

    def _wait(self, future):
        while True:
            if self.cancelled.is_set():
                self.cancel_path.touch()
                raise BillCollectionError("任务已取消")
            try:
                return future.result(timeout=.5)
            except FutureTimeout:
                self.emit("processing")

    def close(self):
        executor = getattr(self, "_executor", None)
        if executor is not None:
            self._executor = None
            if self.cancelled.is_set():
                self.cancel_path.touch()
            executor.shutdown(wait=True, cancel_futures=True)

    def collect_platform(self, runner):
        import os
        segments = self.segments()
        self.metrics["batches"] = len(segments)
        total_days = len(_days(self.plan.start, self.plan.end))
        desired_workers = max(len(segments), 3 if total_days >= 4 else 1)
        workers = max(1, min(6, desired_workers, max(2, ((os.cpu_count() or 4) * 3) // 4)))
        from payroll_fast_sheets import boost_worker_process_performance
        executor = ProcessPoolExecutor(
            max_workers=workers,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=boost_worker_process_performance,
        )
        self._executor = executor
        platform = []
        cached_batches = 0
        try:
            cached_jobs = []
            for number, (first, last, cached) in enumerate(segments, 1):
                if self.cancelled.is_set():
                    raise BillCollectionError("任务已取消")
                if cached:
                    plan = SimpleNamespace(**{**vars(self.plan), "start": first, "end": last})
                    fut = executor.submit(_cached_prepare, str(self.cache.path), self.cache.today,
                                          vars(plan), self.include_violations, str(self.spool))
                    cached_jobs.append((number, first, last, plan, fut))
                else:
                    platform.append((number, first, last))
            if cached_jobs:
                cache_started = time.perf_counter()
                for number, first, last, plan, fut in cached_jobs:
                    self.metrics["batch"] = number
                    self.emit("collecting")
                    try:
                        reference = self._wait(fut)
                    except CacheMiss:
                        platform.append((number, first, last))
                        continue
                    directory = self.raw / "issue_orders" / (first + "_" + last)
                    directory.mkdir(parents=True, exist_ok=False)
                    manifest = {"dataset": "issue_orders", "transport": "history_cache", "status": "success",
                        "agency_id": plan.agency_id, "start": first, "end": last, "time_basis": "tracking_finish",
                        "merchant_group": "物流合作商", "all_city_riders": True, "cache_derived": True,
                        "expected_waybills": reference["proof"]["waybills"],
                        "expected_waybills_by_date": reference["counts"], "cache_ttl_seconds": CACHE_SECONDS}
                    atomic_json(directory / "manifest.json", manifest)
                    self.metrics["cached_days"] += len(_days(first, last))
                    ready_future = Future()
                    ready_future.set_result(reference)
                    self.futures.append(ready_future)
                    self.downloads.append(manifest)
                    cached_batches += 1
                    self.metrics["obtained"] += 1
                    self.emit()
                self.metrics["cache_seconds"] += time.perf_counter() - cache_started
                platform.sort(key=lambda item: item[1])
            stream = getattr(runner, "orders_stream", None)
            if platform and stream is not None:
                iterator = stream(self.plan, self.raw / "issue_orders", self.selected,
                                  [(first, last) for _, first, last in platform])
                try:
                    with measurements(self.metrics.setdefault("timings", {})):
                        while True:
                            if self.cancelled.is_set():
                                raise BillCollectionError("任务已取消")
                            pending = [future for future in self.futures if not future.done()]
                            if len(pending) >= workers + 1:
                                self._settle(pending[0])
                            self.metrics["batch"] = min(self.metrics["batches"], self.metrics["obtained"] + 1)
                            started = time.perf_counter()
                            try:
                                manifest = next(iterator)
                            except StopIteration:
                                break
                            self.metrics["collection_seconds"] += time.perf_counter() - started
                            stream_total = manifest.get("total_stream_batches")
                            if isinstance(stream_total, int) and stream_total > 0:
                                self.metrics["batches"] = max(self.metrics["batches"], cached_batches + stream_total)
                            self._queue_stream(manifest, executor)
                            self.emit()
                finally:
                    try:
                        iterator.close()
                    except Exception:
                        pass
            elif platform:
                for number, first, last in platform:
                    if self.cancelled.is_set():
                        raise BillCollectionError("任务已取消")
                    pending = [future for future in self.futures if not future.done()]
                    if len(pending) >= workers + 1:
                        self._settle(pending[0])
                    self.metrics["batch"] = number
                    plan = SimpleNamespace(**{**vars(self.plan), "start": first, "end": last})
                    self.emit("collecting")
                    collection_started = time.perf_counter()
                    with measurements(self.metrics.setdefault("timings", {})):
                        manifests = runner.orders_batch(plan, self.raw / "issue_orders", self.selected)
                    self.metrics["collection_seconds"] += time.perf_counter() - collection_started
                    if len(manifests) != 1:
                        raise BillCollectionError("流水处理批次与平台下载不一致")
                    self._queue_stream(manifests[0], executor)
                    self.emit()
        except BaseException:
            self.close()
            raise

    def _settle_all_references(self):
        self.references = [self._reference(future) for future in self.futures]
        self.downloads.sort(key=lambda value: value["start"])
        self.references.sort(key=lambda value: value["proof"]["start"])

    def finish_local(self):
        try:
            self._settle_all_references()
        finally:
            self.close()
        self.emit("merging")
        load_started = time.perf_counter()
        prepared = self.load_prepared()
        self.metrics["receipt_check_seconds"] = time.perf_counter() - load_started
        self.finalize_started = time.perf_counter()
        return self.downloads, prepared, [(value["start"], value["end"]) for value in self.downloads]

    def finish_and_generate(self, generated, selected_kinds, separation_include, issue_rules,
                            *, problem_csv_only=False, export_all_city_send=False):
        self.progress = lambda _: None
        executor = self._executor
        try:
            self._settle_all_references()
            load_started = time.perf_counter()
            self.load_prepared()
            self.metrics["receipt_check_seconds"] = time.perf_counter() - load_started
            self.finalize_started = time.perf_counter()
            batches = [(value["start"], value["end"]) for value in self.downloads]
            gen_future = executor.submit(
                _worker_generate_deliverables,
                self.references, self.downloads, str(self.raw), str(generated),
                vars(self.plan), batches, selected_kinds, separation_include,
                issue_rules, self.include_violations, str(self.cancel_path),
                problem_csv_only, export_all_city_send,
            )
            outcome = self._wait(gen_future)
            self.metrics["load_seconds"] = outcome.get("load_seconds", 0.0)
            timings = self.metrics.setdefault("timings", {})
            for name, seconds in outcome.get("timings", {}).items():
                timings[name] = timings.get(name, 0) + seconds
            self.complete()
            return outcome["result"], dict(timings)
        finally:
            self.close()

    def collect(self, runner):
        self.collect_platform(runner)
        return self.finish_local()

    def _queue_stream(self, manifest, executor):
        self.downloads.append(manifest)
        self.metrics["downloaded"] += 1
        self.metrics["download_bytes"] += sum(value["bytes"] for value in manifest["file_checks"].values())
        self.metrics["obtained"] += 1
        plan = SimpleNamespace(**{**vars(self.plan), "start": manifest["start"], "end": manifest["end"]})
        args = (manifest, str(self.raw), vars(plan), self.include_violations, str(self.spool),
                str(self.cache.path) if self.cache is not None else None,
                self.cache.today if self.cache is not None else None,
                str(self.cancel_path))
        label = manifest["start"] + " 至 " + manifest["end"]
        try:
            future = executor.submit(_worker_prepare, *args)
        except Exception as exc:
            future = Future()
            future.set_exception(exc)
        self.futures.append(future)
        self.jobs[future] = (label, args)

    def load_prepared(self):
        # Validate all receipts once here; skip redundant second SHA-256 on immediate load.
        for ref in self.references:
            for kind, path in ref["files"].items():
                if file_hash(path) != ref["hashes"][kind]:
                    raise BillCollectionError("本地预处理文件完整性校验失败")
        def checkpoint():
            cancelled = getattr(self, "cancelled", None)
            if cancelled is not None and cancelled.is_set():
                raise BillCollectionError("任务已取消")
        return PreparedSlices(self.references, self.include_violations, checkpoint,
                              getattr(self, "metrics", None), verify_hashes=False)

    def complete(self):
        self.metrics["finalize_seconds"] = time.perf_counter() - self.finalize_started
        timings = self.metrics.setdefault("timings", {})
        for reference in self.references:
            for name, seconds in reference.get("timings", {}).items():
                timings[name] = timings.get(name, 0) + seconds
        self.emit("completed")
        atomic_json(self.raw / "order_processed" / "performance.json", {
            **self.metrics, "parser_seconds": round(sum(x["seconds"] for x in self.references), 3)})


