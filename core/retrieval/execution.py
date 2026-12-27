"""同进程的检索任务上限与 Store/混合子任务共享的额度。"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from threading import BoundedSemaphore, Condition
from time import monotonic
from typing import Any

from core.settings import AppConfig


class RetrievalBusyError(RuntimeError):
    """检索执行器或共享额度已饱和，调用方可稍后重试。"""


class BoundedExecutor:
    """提交前限流，不能只依赖 ThreadPoolExecutor 的线程数上限。"""

    def __init__(self, workers: int, name: str) -> None:
        self._slots = BoundedSemaphore(workers)
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=name)
        self._name = name

    def submit(self, fn: Callable, *args: Any, **kwargs: Any) -> Future:
        if not self._slots.acquire(blocking=False):
            raise RetrievalBusyError(f"{self._name} 执行器已饱和")
        try:
            future = self._pool.submit(copy_context().run, fn, *args, **kwargs)
        except BaseException:
            self._slots.release()
            raise
        future.add_done_callback(self._release)
        return future

    def _release(self, _: Future) -> None:
        self._slots.release()


# Store 线程会等待混合结果，两层必须分池，避免父任务占满子任务的执行资源。
STORE_POOL = BoundedExecutor(16, "kemo-federated")
HYBRID_POOL = BoundedExecutor(16, "kemo-hybrid")
_QUOTA = Condition()
_IN_USE: dict[tuple[str, ...], set[_Lease]] = {}
_CURRENT: ContextVar[_Lease | None] = ContextVar("retrieval_lease", default=None)


class _Lease:
    def __init__(self, deadline: float, keys: tuple[tuple[str, ...], ...]) -> None:
        self.deadline = deadline
        self.keys = keys
        self.children: list[Future] = []
        self.detached = False

    def finish(self) -> None:
        # 不在 Future 回调中等待另一个任务；最后一个真实完成的子任务归还额度。
        with _QUOTA:
            self.detached = True
            pending = [future for future in self.children if not future.done()]
            self.children.clear()
            self._pending = len(pending)
            if not pending:
                self._release()
            else:
                _QUOTA.notify_all()
        for future in pending:
            future.add_done_callback(self._child_done)

    def _child_done(self, _: Future) -> None:
        with _QUOTA:
            self._pending -= 1
            if not self._pending:
                self._release()

    def _release(self) -> None:
        for key in self.keys:
            _IN_USE[key].remove(self)
            if not _IN_USE[key]:
                del _IN_USE[key]
        _QUOTA.notify_all()


@contextmanager
def query_capacity(
    settings: AppConfig, deadline: float, *, embedding: bool = True, store: bool = False,
) -> Iterator[_Lease]:
    """外层 Store 只申请一次；嵌套混合查询登记子任务，不重复占用额度。"""
    parent = _CURRENT.get()
    if parent is not None and not store:
        yield parent
        return

    config = settings.federation
    provider = settings.kemo.base_url.rstrip("/").casefold()
    limits = {(provider,): config.provider_concurrency}
    if embedding:
        limits[provider, settings.models.embedding] = config.embedding_concurrency
    lease = _Lease(deadline, tuple(limits))
    with _QUOTA:
        while True:
            now = monotonic()
            if now >= deadline:
                raise TimeoutError("等待检索额度超时")
            full = [
                _IN_USE[key] for key, limit in limits.items()
                if len(_IN_USE.get(key, ())) >= limit
            ]
            if not full:
                break
            # 只有受限 Store 池允许等待正常作业。全部被超时作业占用时立即拒绝。
            if not store or any(
                all(job.detached or job.deadline <= now for job in jobs) for jobs in full
            ):
                raise RetrievalBusyError("检索 provider 或 embedding 额度已饱和")
            wake = min(job.deadline for jobs in full for job in jobs if not job.detached and job.deadline > now)
            _QUOTA.wait(timeout=min(deadline, wake) - now)
        for key in limits:
            _IN_USE.setdefault(key, set()).add(lease)
    token = _CURRENT.set(lease)
    try:
        yield lease
    finally:
        _CURRENT.reset(token)
        lease.finish()
