from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
import concurrent.futures as cf
import contextlib
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
import importlib.util
import math
import multiprocessing as mp
import os
import pickle
import queue
import signal
import traceback
from typing import TYPE_CHECKING, Any, Generator, Generic, Literal, Protocol, TypeAlias, TypeVar, cast

from loguru import logger


if TYPE_CHECKING:
    from multiprocessing.pool import Pool as MpPool

__all__: list[str] = [
    "Method",
    "MethodUnavailableError",
    "MpfError",
    "Outcome",
    "TaskError",
    "failures",
    "mpf",
    "values",
]

T = TypeVar("T")
R = TypeVar("R")
ProgressKind: TypeAlias = Literal["tqdm", "rich"]
StartMethod: TypeAlias = Literal["fork", "forkserver", "spawn"]
ErrorMode: TypeAlias = Literal["collect", "raise"]
Packed: TypeAlias = tuple[int, Any]
Chunk: TypeAlias = list[Packed]


@dataclass(frozen=True, slots=True)
class Outcome(Generic[T, R]):
    index: int
    item: T
    value: R | None = None
    error: str | None = None
    traceback: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


AnyOutcome: TypeAlias = Outcome[Any, Any]


class MpfError(Exception):
    pass


class MethodUnavailableError(MpfError, RuntimeError):
    pass


class TaskError(MpfError):
    def __init__(self, outcome: Outcome[Any, Any]) -> None:
        super().__init__(f"{outcome.item!r}: {outcome.error}")
        self.outcome = outcome


class Method(StrEnum):
    JOBLIB = "joblib"
    INTERPRETER = "interpreter"
    PROCESS = "process"
    THREAD = "thread"
    MAP = "map"
    IMAP = "imap"
    IMAP_UNORDERED = "imap_unordered"
    STARMAP = "starmap"
    APPLY_ASYNC = "apply_async"
    MAP_ASYNC = "map_async"
    STARMAP_ASYNC = "starmap_async"

    @classmethod
    def parse(cls, value: Method | str) -> Method:
        if isinstance(value, cls):
            return value
        key = value.strip().lower().replace("-", "_").replace(" ", "_")
        for prefix in ("concurrent.futures.", "multiprocessing.pool.", "mp.pool.", "cf.", "mp."):
            key = key.removeprefix(prefix)
        for suffix in ("_pool_executor", "poolexecutor", "_executor", "executor", "_pool", "pool"):
            key = key.removesuffix(suffix)
        try:
            return cls(key)
        except ValueError:
            choices = ", ".join(member.value for member in cls)
            msg = f"unknown method {value!r}; choose from: {choices}"
            raise ValueError(msg) from None


STAR_METHODS: frozenset[Method] = frozenset({Method.STARMAP, Method.STARMAP_ASYNC})
EXECUTOR_METHODS: frozenset[Method] = frozenset({Method.PROCESS, Method.THREAD, Method.INTERPRETER})
UNPICKLED_METHODS: frozenset[Method] = frozenset({Method.THREAD, Method.JOBLIB})


def values(outcomes: Iterable[Outcome[T, R]]) -> list[R]:
    """Collect successful result values, discarding failures."""
    return [cast("R", outcome.value) for outcome in outcomes if outcome.ok]


def failures(outcomes: Iterable[Outcome[T, R]]) -> list[Outcome[T, R]]:
    """Collect failed outcomes while preserving their input order."""
    return [outcome for outcome in outcomes if not outcome.ok]


@dataclass(frozen=True, slots=True)
class _Task:
    func: Callable[..., Any]
    star: bool = False

    def run(self, index: int, item: Any) -> AnyOutcome:
        try:
            value = self.func(*item) if self.star else self.func(item)
        except Exception as exc:
            return Outcome(
                index,
                item,
                error=f"{type(exc).__name__}: {exc}",
                traceback=traceback.format_exc(),
            )
        return Outcome(index, item, value=value)

    def __call__(self, packed: Packed) -> AnyOutcome:
        return self.run(*packed)


def _run_chunk(task: _Task, chunk: Chunk) -> list[AnyOutcome]:
    return [task.run(index, item) for index, item in chunk]


def _failed(chunk: Chunk, exc: BaseException) -> list[AnyOutcome]:
    message = f"{type(exc).__name__}: {exc}"
    return [Outcome(index, item, error=message) for index, item in chunk]


def _ignore_sigint() -> None:
    with contextlib.suppress(ValueError):
        signal.signal(signal.SIGINT, signal.SIG_IGN)


def _is_termux() -> bool:
    return "TERMUX_VERSION" in os.environ or os.path.isdir("/data/data/com.termux/files/usr")


def _cpu_count() -> int:
    counter = getattr(os, "process_cpu_count", os.cpu_count)
    return max(1, counter() or 1)


def _resolve_mp_context(mp_context: StartMethod | None) -> Any:
    if mp_context is not None:
        return mp.get_context(mp_context)
    if os.name == "posix" and "fork" in mp.get_all_start_methods():
        return mp.get_context("fork")
    return mp.get_context()


def _resolve_workers(method: Method, requested: int | None, total: int) -> int:
    if requested is not None:
        if requested < 1:
            msg = "workers must be >= 1"
            raise ValueError(msg)
        return min(requested, total)
    cpus = _cpu_count()
    if method is Method.THREAD:
        cap = 16 if _is_termux() else 32
        default = min(cap, cpus * 2 + 2)
    else:
        cap = 6 if _is_termux() else 8
        default = min(cap, cpus)
    return max(1, min(default, total))


def _resolve_chunksize(method: Method, requested: int | None, total: int, workers: int) -> int:
    if requested is not None:
        if requested < 1:
            msg = "chunksize must be >= 1"
            raise ValueError(msg)
        return requested
    if method in {Method.THREAD, Method.APPLY_ASYNC}:
        return 1
    max_chunk = 32 if _is_termux() else 64
    return max(1, min(max_chunk, math.ceil(total / max(1, workers * 4))))


def _resolve_max_in_flight(
    requested: int | None,
    workers: int,
    chunksize: int,
    total: int,
) -> int:
    if requested is not None:
        if requested < 1:
            msg = "max_in_flight must be >= 1"
            raise ValueError(msg)
        return min(requested, total)
    default_cap = max(workers * 2, workers * chunksize * 2)
    termux_cap = max(workers * 3, 24)
    return min(total, default_cap, termux_cap) if _is_termux() else min(total, default_cap)


def _iter_chunks(packed: Iterable[Packed], chunksize: int) -> Iterator[Chunk]:
    chunk: Chunk = []
    for entry in packed:
        chunk.append(entry)
        if len(chunk) >= chunksize:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def _iter_windowed(packed: Iterable[Packed], window_size: int) -> Iterator[list[Packed]]:
    step = max(1, window_size)
    window: list[Packed] = []
    for entry in packed:
        window.append(entry)
        if len(window) >= step:
            yield window
            window = []
    if window:
        yield window


def _check_available(method: Method) -> None:
    if method is Method.INTERPRETER and not hasattr(cf, "InterpreterPoolExecutor"):
        msg = "InterpreterPoolExecutor requires Python 3.14+"
        raise MethodUnavailableError(msg)
    if method is Method.JOBLIB and importlib.util.find_spec("joblib") is None:
        msg = "joblib is not installed (pip install 'joblib>=1.4')"
        raise MethodUnavailableError(msg)


def _check_picklable(task: _Task, method: Method) -> None:
    try:
        pickle.dumps(task)
    except Exception as exc:
        msg = (
            f"{method.value}: {task.func!r} cannot be pickled ({exc}); "
            "use a module-level function, or the 'thread' / 'joblib' method"
        )
        raise TypeError(msg) from exc


def _check_star_items(items: Iterable[Any]) -> None:
    for position, item in enumerate(items):
        if not isinstance(item, tuple | list):
            msg = f"starmap methods need tuple/list items, got {type(item).__name__} at position {position}"
            raise TypeError(msg)


def _run_joblib(
    task: _Task,
    packed: Iterable[Packed],
    workers: int,
    backend: str | None,
    max_in_flight: int,
) -> Iterator[AnyOutcome]:
    from joblib import Parallel, delayed

    effective_backend = backend or ("threading" if _is_termux() and backend is None else None)
    with Parallel(n_jobs=workers, backend=effective_backend, return_as="generator_unordered") as parallel:
        for window in _iter_windowed(packed, max_in_flight):
            yield from parallel(delayed(task)(item) for item in window)


def _make_executor(method: Method, workers: int, mp_ctx: Any, maxtasksperchild: int | None) -> cf.Executor:
    match method:
        case Method.PROCESS:
            kwargs: dict[str, Any] = {
                "max_workers": workers,
                "mp_context": mp_ctx,
                "initializer": _ignore_sigint,
            }
            if maxtasksperchild is not None:
                kwargs["max_tasks_per_child"] = maxtasksperchild
            return cf.ProcessPoolExecutor(**kwargs)
        case Method.THREAD:
            return cf.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mpf")
        case Method.INTERPRETER:
            factory = cf.InterpreterPoolExecutor
            return factory(max_workers=workers)
    msg = f"not an executor method: {method}"
    raise AssertionError(msg)


def _abort_executor(executor: cf.Executor) -> None:
    executor.shutdown(wait=False, cancel_futures=True)
    terminate = getattr(executor, "terminate_workers", None)
    if callable(terminate):
        with contextlib.suppress(Exception):
            terminate()


def _run_executor(
    method: Method,
    task: _Task,
    packed: Iterable[Packed],
    workers: int,
    chunksize: int,
    mp_ctx: Any,
    max_in_flight: int,
    maxtasksperchild: int | None,
) -> Iterator[AnyOutcome]:
    executor = _make_executor(method, workers, mp_ctx, maxtasksperchild)
    max_inflight_chunks = max(1, math.ceil(max_in_flight / max(1, chunksize)))
    pending: dict[cf.Future[list[AnyOutcome]], Chunk] = {}
    chunks = _iter_chunks(packed, chunksize)

    try:
        while True:
            while len(pending) < max_inflight_chunks:
                try:
                    chunk = next(chunks)
                except StopIteration:
                    break
                fut = executor.submit(_run_chunk, task, chunk)
                pending[fut] = chunk

            if not pending:
                break

            done, _ = cf.wait(pending, return_when=cf.FIRST_COMPLETED)
            for fut in done:
                chunk = pending.pop(fut)
                try:
                    outcomes = fut.result()
                except Exception as exc:
                    outcomes = _failed(chunk, exc)
                yield from outcomes
    except BaseException:
        _abort_executor(executor)
        raise
    else:
        executor.shutdown(wait=True)


def _on_apply_error(results: queue.SimpleQueue[AnyOutcome], index: int, item: Any, exc: BaseException) -> None:
    results.put(Outcome(index, item, error=f"{type(exc).__name__}: {exc}"))


def _apply_async(
    pool: MpPool,
    task: _Task,
    packed: Iterable[Packed],
    max_in_flight: int,
) -> Iterator[AnyOutcome]:
    results: queue.SimpleQueue[AnyOutcome] = queue.SimpleQueue()
    inflight = 0
    for index, item in packed:
        while inflight >= max_in_flight:
            yield results.get()
            inflight -= 1
        pool.apply_async(
            task.run,
            (index, item),
            callback=results.put,
            error_callback=partial(_on_apply_error, results, index, item),
        )
        inflight += 1
    while inflight > 0:
        yield results.get()
        inflight -= 1


def _dispatch_pool(
    pool: MpPool,
    method: Method,
    task: _Task,
    packed: Iterable[Packed],
    chunksize: int,
    max_in_flight: int,
) -> Iterator[AnyOutcome]:
    match method:
        case Method.MAP:
            yield from pool.map(task, list(packed), chunksize)
        case Method.IMAP:
            for window in _iter_windowed(packed, max_in_flight):
                yield from pool.imap(task, window, chunksize)
        case Method.IMAP_UNORDERED:
            for window in _iter_windowed(packed, max_in_flight):
                yield from pool.imap_unordered(task, window, chunksize)
        case Method.STARMAP:
            yield from pool.starmap(task.run, list(packed), chunksize)
        case Method.MAP_ASYNC:
            yield from pool.map_async(task, list(packed), chunksize).get()
        case Method.STARMAP_ASYNC:
            yield from pool.starmap_async(task.run, list(packed), chunksize).get()
        case Method.APPLY_ASYNC:
            yield from _apply_async(pool, task, packed, max_in_flight)
        case _:
            msg = f"not a pool method: {method}"
            raise AssertionError(msg)


def _run_pool(
    method: Method,
    task: _Task,
    packed: Iterable[Packed],
    workers: int,
    chunksize: int,
    mp_ctx: Any,
    max_in_flight: int,
    maxtasksperchild: int | None,
) -> Iterator[AnyOutcome]:
    pool = mp_ctx.Pool(
        processes=workers,
        initializer=_ignore_sigint,
        maxtasksperchild=maxtasksperchild,
    )
    try:
        yield from _dispatch_pool(pool, method, task, packed, chunksize, max_in_flight)
    except BaseException:
        pool.terminate()
        raise
    else:
        pool.close()
    finally:
        pool.join()


def _select_runner(
    method: Method,
    task: _Task,
    packed: Iterable[Packed],
    workers: int,
    chunksize: int,
    mp_ctx: Any,
    backend: str | None,
    max_in_flight: int,
    maxtasksperchild: int | None,
) -> Generator[AnyOutcome, None, None]:
    if method is Method.JOBLIB:
        yield from _run_joblib(task, packed, workers, backend, max_in_flight)
        return
    if method in EXECUTOR_METHODS:
        yield from _run_executor(method, task, packed, workers, chunksize, mp_ctx, max_in_flight, maxtasksperchild)
        return
    yield from _run_pool(method, task, packed, workers, chunksize, mp_ctx, max_in_flight, maxtasksperchild)


class _Progress(Protocol):
    def advance(self, count: int = 1) -> None: ...
    def close(self) -> None: ...


class _NullProgress:
    def advance(self, count: int = 1) -> None:
        return None

    def close(self) -> None:
        return None


class _TqdmProgress:
    def __init__(self, total: int | None, description: str) -> None:
        from tqdm import tqdm

        self._bar = tqdm(total=total, desc=description, unit="item", dynamic_ncols=True)

    def advance(self, count: int = 1) -> None:
        self._bar.update(count)

    def close(self) -> None:
        self._bar.close()


class _RichProgress:
    def __init__(self, total: int | None, description: str) -> None:
        from rich.console import Console
        from rich.progress import (
            BarColumn,
            MofNCompleteColumn,
            Progress,
            SpinnerColumn,
            TextColumn,
            TimeElapsedColumn,
            TimeRemainingColumn,
        )

        columns = (
            (SpinnerColumn(), TextColumn("[progress.description]{task.description}"), TimeElapsedColumn())
            if total is None
            else (
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                MofNCompleteColumn(),
                TimeElapsedColumn(),
                TimeRemainingColumn(),
            )
        )
        self._progress = Progress(*columns, console=Console(stderr=True))
        self._task = self._progress.add_task(description, total=total)
        self._progress.start()

    def advance(self, count: int = 1) -> None:
        self._progress.advance(self._task, count)

    def close(self) -> None:
        self._progress.stop()


def _make_progress(kind: ProgressKind | None, total: int | None, description: str) -> _Progress:
    if kind is None:
        return _NullProgress()
    try:
        if kind == "tqdm":
            return _TqdmProgress(total, description)
        return _RichProgress(total, description)
    except ImportError:
        logger.warning("progress backend {!r} is not installed; continuing without progress", kind)
        return _NullProgress()


def _log_failure(outcome: AnyOutcome) -> None:
    logger.error("{!r}: {}", outcome.item, outcome.error)
    if outcome.traceback:
        logger.debug("traceback for {!r}:\n{}", outcome.item, outcome.traceback)


def mpf(
    func: Callable[..., R],
    items: Iterable[T],
    method: Method | str = Method.IMAP_UNORDERED,
    *,
    workers: int | None = None,
    chunksize: int | None = None,
    max_in_flight: int | None = None,
    maxtasksperchild: int | None = None,
    progress: ProgressKind | None = None,
    ordered: bool = True,
    on_error: ErrorMode = "collect",
    mp_context: StartMethod | None = None,
    backend: str | None = None,
    description: str = "Processing",
) -> list[Outcome[T, R]]:
    """Execute tasks with the selected backend and collect typed success or failure outcomes."""
    chosen = Method.parse(method)
    if progress not in (None, "tqdm", "rich"):
        msg = f"progress must be None, 'tqdm' or 'rich', got {progress!r}"
        raise ValueError(msg)
    if on_error not in ("collect", "raise"):
        msg = f"on_error must be 'collect' or 'raise', got {on_error!r}"
        raise ValueError(msg)
    if maxtasksperchild is not None and maxtasksperchild < 1:
        msg = "maxtasksperchild must be >= 1"
        raise ValueError(msg)

    _check_available(chosen)
    mp_ctx = _resolve_mp_context(mp_context)

    if isinstance(items, Sequence):
        total: int | None = len(items)
        if total == 0:
            return []
        if chosen in STAR_METHODS:
            _check_star_items(items)
        packed_iter: Iterator[Packed] = enumerate(items)
        items_by_index: dict[int, Any] | None = None
    else:
        materialized = list(items)
        total = len(materialized)
        if total == 0:
            return []
        if chosen in STAR_METHODS:
            _check_star_items(materialized)
        packed_iter = enumerate(materialized)
        items_by_index = None

    task = _Task(func, chosen in STAR_METHODS)
    if chosen not in UNPICKLED_METHODS:
        _check_picklable(task, chosen)

    count = _resolve_workers(chosen, workers, total)
    size = _resolve_chunksize(chosen, chunksize, total, count)
    inflight_limit = _resolve_max_in_flight(max_in_flight, count, size, total)

    if isinstance(items, Sequence) and not ordered:
        items_by_index = dict(enumerate(items))

    logger.debug(
        "mpf start: method={} workers={} chunksize={} max_in_flight={} items={} ctx={}",
        chosen.value,
        count,
        size,
        inflight_limit,
        total,
        getattr(mp_ctx, "get_start_method", lambda: "default")(),
    )

    seen: dict[int, AnyOutcome] = {}
    bar = _make_progress(progress, total, description)
    runner = _select_runner(
        chosen,
        task,
        packed_iter,
        count,
        size,
        mp_ctx,
        backend,
        inflight_limit,
        maxtasksperchild,
    )

    try:
        with contextlib.closing(runner):
            for outcome in runner:
                seen[outcome.index] = outcome
                bar.advance()
                if not outcome.ok:
                    _log_failure(outcome)
                    if on_error == "raise":
                        raise TaskError(outcome)
    except TaskError:
        raise
    except KeyboardInterrupt:
        logger.warning("interrupted; workers were shut down")
        raise
    except Exception as exc:
        logger.error("{} aborted: {}: {}", chosen.value, type(exc).__name__, exc)
        if on_error == "raise":
            msg = f"{chosen.value} aborted: {exc}"
            raise MpfError(msg) from exc
        for idx in range(total):
            if idx not in seen:
                src_item = items[idx] if isinstance(items, Sequence) else (items_by_index or {}).get(idx)
                seen[idx] = Outcome(idx, src_item, error=f"not completed: {type(exc).__name__}: {exc}")
                bar.advance()
    finally:
        bar.close()

    results = [seen[i] for i in range(total) if i in seen] if ordered else list(seen.values())
    if ordered and len(results) < total:
        known = {o.index for o in results}
        results.extend(o for idx, o in sorted(seen.items()) if idx not in known)

    return cast("list[Outcome[T, R]]", results)
