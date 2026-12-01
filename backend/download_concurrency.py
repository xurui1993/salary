"""全平台下载并发控制器：默认 3 并发 + 限流/瞬态异常自动降速与指数退避重试。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextvars
import threading
import time

DEFAULT_MAX_WORKERS = 3
DEFAULT_MAX_RETRIES = 2
BASE_BACKOFF_SECONDS = 1.5

_RATE_LIMIT_MARKERS = (
    '429',
    'too many requests',
    'rate limit',
    '限流',
    '频繁',
    '过快',
    '稍后再试',
    '502',
    '503',
    '504',
    'timed out',
    'timeout',
    '超时',
    'connection reset',
    'temporarily unavailable',
)


def is_rate_limit_or_transient(exc: BaseException) -> bool:
    """判断异常是否属于平台限流或可重试的瞬态网络/网关错误。"""
    status = getattr(exc, 'status_code', None)
    if status in (429, 502, 503, 504):
        return True
    resp = getattr(exc, 'response', None)
    if resp is not None and getattr(resp, 'status_code', None) in (429, 502, 503, 504):
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _RATE_LIMIT_MARKERS)


class AdaptiveThrottle:
    """跨工作线程共享的自适应限流门控：命中限流时自动降并发并设置冷却窗口，成功后逐步恢复。"""

    def __init__(self, max_workers: int = DEFAULT_MAX_WORKERS):
        self.max_workers = max(1, int(max_workers))
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._limit = self.max_workers
        self._in_flight = 0
        self._cooldown_until = 0.0
        self._clean_streak = 0

    @property
    def current_limit(self) -> int:
        with self._lock:
            return self._limit

    def acquire(self, cancelled=None) -> None:
        while True:
            if cancelled is not None and cancelled.is_set():
                return
            with self._cond:
                now = time.monotonic()
                if now < self._cooldown_until:
                    wait_sec = min(0.25, self._cooldown_until - now)
                    self._cond.wait(timeout=wait_sec)
                    continue
                if self._in_flight < self._limit:
                    self._in_flight += 1
                    return
                self._cond.wait(timeout=0.25)

    def release(self) -> None:
        with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            self._cond.notify_all()

    def record_success(self) -> None:
        with self._cond:
            self._clean_streak += 1
            if self._limit < self.max_workers and self._clean_streak >= 3:
                self._limit += 1
                self._clean_streak = 0
                self._cond.notify_all()

    def record_throttle(self, backoff_seconds: float) -> int:
        with self._cond:
            self._clean_streak = 0
            if self._limit > 1:
                self._limit -= 1
            self._cooldown_until = max(self._cooldown_until, time.monotonic() + backoff_seconds)
            self._cond.notify_all()
            return self._limit


def run_with_adaptive_retry(
    fn,
    *,
    throttle: AdaptiveThrottle,
    cancelled=None,
    log=None,
    label: str = '',
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_backoff: float = BASE_BACKOFF_SECONDS,
):
    """在自适应并发门控下执行单个下载任务，遇到限流/瞬态异常自动降速并重试。"""
    attempt = 0
    while True:
        throttle.acquire(cancelled)
        try:
            result = fn()
            throttle.record_success()
            return result
        except Exception as exc:
            if attempt >= max_retries or not is_rate_limit_or_transient(exc):
                raise
            if cancelled is not None and cancelled.is_set():
                raise
            delay = base_backoff * (2 ** attempt)
            new_limit = throttle.record_throttle(delay)
            attempt += 1
            if log:
                prefix = f'{label} ' if label else ''
                log(f'[限流降速] {prefix}遇到限流或超时（{exc}），并发降至 {new_limit}，{delay:.1f}s 后第 {attempt} 次重试')
        finally:
            throttle.release()


def map_concurrent(
    items: list,
    worker_fn,
    *,
    max_workers: int = DEFAULT_MAX_WORKERS,
    thread_name_prefix: str = 'download-worker',
    cancelled=None,
    log=None,
    label_fn=None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_backoff: float = BASE_BACKOFF_SECONDS,
) -> list:
    """并发执行一批下载任务并按输入顺序返回结果（默认 3 并发 + 限流自动降速重试）。"""
    if not items:
        return []
    workers = max(1, min(int(max_workers), len(items)))
    throttle = AdaptiveThrottle(workers)

    def _run_one(item):
        label = label_fn(item) if label_fn else ''
        return run_with_adaptive_retry(
            lambda: worker_fn(item),
            throttle=throttle,
            cancelled=cancelled,
            log=log,
            label=label,
            max_retries=max_retries,
            base_backoff=base_backoff,
        )

    if workers == 1:
        return [_run_one(item) for item in items]

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=thread_name_prefix) as pool:
        futures = [pool.submit(contextvars.copy_context().run, _run_one, item) for item in items]
        return [fut.result() for fut in futures]
