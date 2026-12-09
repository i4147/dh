from __future__ import annotations

import importlib.util
import os

import pytest

from dh.jobutils import Method, mpf_task
from typing import Any, NoReturn

POSIX: bool = os.name == "posix"
HAS_JOBLIB: bool = importlib.util.find_spec("joblib") is not None

POOL_METHODS: list[Any] = [
    Method.MAP,
    Method.IMAP,
    Method.IMAP_UNORDERED,
    Method.APPLY_ASYNC,
    Method.MAP_ASYNC,
]
EXECUTOR_METHODS: list[Any] = [Method.PROCESS, Method.THREAD]
ALL_METHODS: list[list[Any]] = [
    *POOL_METHODS,
    *EXECUTOR_METHODS,
    Method.STARMAP,
    Method.STARMAP_ASYNC,
    pytest.param(Method.JOBLIB, marks=pytest.mark.skipif(not HAS_JOBLIB, reason="joblib not installed")),
]
STAR: set[Any] = {Method.STARMAP, Method.STARMAP_ASYNC}


# Module-level so they are picklable for every backend.
def square(x: int) -> int:
    return x * x


def square_star(x: int) -> int:
    return x * x


def fail_on_3(x: int) -> int:
    if x == 3:
        msg = "boom"
        raise ValueError(msg)
    return x * x


def add(a: int, b: int) -> int:
    return a + b


def die(code: int = 9) -> None:
    os._exit(code)


def sleepy(x: float) -> float:
    import time

    time.sleep(x)
    return x


def unpicklable_result() -> object:
    import threading

    return threading.Lock()


def prep(method: Method, data: list[int]) -> list:
    """starmap methods need tuple items."""
    return [(d,) for d in data] if method in STAR else list(data)


# --------------------------------------------------------------------------- #
# Method.parse / helpers
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("imap", Method.IMAP),
        ("IMAP-UNORDERED", Method.IMAP_UNORDERED),
        ("imap unordered", Method.IMAP_UNORDERED),
        ("ThreadPoolExecutor", Method.THREAD),
        ("concurrent.futures.ProcessPoolExecutor", Method.PROCESS),
        ("mp.pool.starmap_async", Method.STARMAP_ASYNC),
        (Method.JOBLIB, Method.JOBLIB),
    ],
)
def test_method_parse(raw: str, expected: Any) -> None:
    assert Method.parse(raw) is expected


def test_method_parse_unknown() -> None:
    with pytest.raises(ValueError, match="unknown method"):
        Method.parse("banana")


def test_values_and_failures() -> None:
    from dh.jobutils import Outcome, failures, values

    outs = [Outcome(0, "a", value=1), Outcome(1, "b", error="x"), Outcome(2, "c", value=3)]
    assert values(outs) == [1, 3]
    assert [o.index for o in failures(outs)] == [1]


def test_outcome_ok_flag() -> None:
    from dh.jobutils import Outcome

    assert Outcome(0, 1, value=2).ok
    assert not Outcome(0, 1, error="e").ok


@pytest.mark.parametrize("kw", [{"workers": 0}, {"chunksize": 0}, {"max_in_flight": 0}, {"maxtasksperchild": 0}])
def test_invalid_numeric_args(kw: Any) -> None:
    from dh.jobutils import mpf

    with pytest.raises(ValueError, match=">= 1"):
        mpf(square, [1, 2, 3], Method.THREAD, **kw)


def test_invalid_progress_and_on_error() -> None:
    from dh.jobutils import mpf

    with pytest.raises(ValueError, match="progress"):
        mpf(square, [1], Method.THREAD, progress="bogus")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="on_error"):
        mpf(square, [1], Method.THREAD, on_error="nope")  # type: ignore[arg-type]


def test_resolve_workers_caps_to_total() -> None:
    import dh.jobutils as M

    assert M._resolve_workers(Method.PROCESS, None, 1) == 1
    assert M._resolve_workers(Method.THREAD, 50, 3) == 3


def test_default_in_flight_keeps_every_worker_busy() -> None:
    """Regression: the old Termux cap (24 items) was smaller than one chunk."""
    import dh.jobutils as M

    workers, chunk, total = 6, 32, 10_000
    in_flight = M._resolve_max_in_flight(None, workers, chunk, total)
    assert in_flight // chunk >= workers


# --------------------------------------------------------------------------- #
# Core behaviour across every backend
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("method", ALL_METHODS)
def test_results_in_order(method: str) -> None:
    from dh.jobutils import mpf, values

    data = list(range(40))
    out = mpf(square, prep(method, data), method, workers=2)
    assert [o.index for o in out] == data
    assert values(out) == [x * x for x in data]
    assert all(o.ok for o in out)


@pytest.mark.parametrize("method", ALL_METHODS)
def test_failures_collected(method: str) -> None:
    from dh.jobutils import failures, mpf, values

    data = list(range(10))
    out = mpf(fail_on_3, prep(method, data), method, workers=2)
    bad = failures(out)
    assert len(bad) == 1
    assert bad[0].index == 3
    assert bad[0].error == "ValueError: boom"
    assert "Traceback" in (bad[0].traceback or "")
    assert values(out) == [x * x for x in data if x != 3]


@pytest.mark.parametrize("method", ALL_METHODS)
def test_on_error_raise(method: str) -> None:
    from dh.jobutils import TaskError, mpf

    with pytest.raises(TaskError) as ei:
        mpf(fail_on_3, prep(method, list(range(10))), method, workers=2, on_error="raise")
    assert ei.value.outcome.index == 3
    assert "boom" in str(ei.value)


@pytest.mark.parametrize("method", ALL_METHODS)
def test_empty_input(method: str) -> None:
    from dh.jobutils import mpf

    assert mpf(square, [], method) == []


@pytest.mark.parametrize("method", ALL_METHODS)
def test_generator_input(method: str) -> None:
    from dh.jobutils import mpf, values

    data = list(range(15))
    gen = (x for x in prep(method, data))
    out = mpf(square, gen, method, workers=2)
    assert values(out) == [x * x for x in data]


@pytest.mark.parametrize("method", ALL_METHODS)
def test_unordered_returns_all(method: str) -> None:
    from dh.jobutils import mpf

    data = list(range(30))
    out = mpf(square, prep(method, data), method, workers=2, ordered=False)
    assert sorted(o.index for o in out) == data


@pytest.mark.parametrize("method", [Method.IMAP_UNORDERED, Method.PROCESS, Method.THREAD])
@pytest.mark.parametrize("chunksize", [1, 3, 100])
def test_chunksize_variants(method: str, chunksize: Any) -> None:
    from dh.jobutils import mpf, values

    out = mpf(square, list(range(25)), method, workers=2, chunksize=chunksize)
    assert values(out) == [x * x for x in range(25)]


@pytest.mark.parametrize("method", [Method.PROCESS, Method.THREAD, Method.APPLY_ASYNC])
def test_small_max_in_flight(method: str) -> None:
    from dh.jobutils import mpf, values

    out = mpf(square, list(range(20)), method, workers=2, max_in_flight=1)
    assert values(out) == [x * x for x in range(20)]


@pytest.mark.parametrize("method", [Method.PROCESS, Method.IMAP_UNORDERED])
def test_maxtasksperchild(method: str) -> None:
    """Regression: ProcessPoolExecutor rejects max_tasks_per_child with fork."""
    from dh.jobutils import mpf, values

    out = mpf(square, list(range(20)), method, workers=2, maxtasksperchild=2)
    assert values(out) == [x * x for x in range(20)]


def test_string_method_name() -> None:
    from dh.jobutils import mpf, values

    assert values(mpf(square, [1, 2, 3], "thread")) == [1, 4, 9]


def test_default_method_is_imap_unordered() -> None:
    from dh.jobutils import mpf, values

    assert values(mpf(square, [1, 2, 3], workers=2)) == [1, 4, 9]


# --------------------------------------------------------------------------- #
# Method-specific behaviour
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("method", sorted(STAR))
def test_starmap_unpacks_args(method: str) -> None:
    from dh.jobutils import mpf, values

    out = mpf(add, [(1, 2), [3, 4], (5, 6)], method, workers=2)
    assert values(out) == [3, 7, 11]


@pytest.mark.parametrize("method", sorted(STAR))
def test_starmap_rejects_non_sequences(method: str) -> None:
    from dh.jobutils import mpf

    with pytest.raises(TypeError, match="tuple/list"):
        mpf(add, [(1, 2), 3], method)


@pytest.mark.parametrize("method", [Method.PROCESS, *POOL_METHODS])
def test_lambda_rejected_for_pickling_methods(method: str) -> None:
    from dh.jobutils import mpf

    with pytest.raises(TypeError, match="cannot be pickled"):
        mpf(lambda x: x, [1, 2], method)


@pytest.mark.parametrize(
    "method", [Method.THREAD, pytest.param(Method.JOBLIB, marks=pytest.mark.skipif(not HAS_JOBLIB, reason="joblib"))]
)
def test_lambda_ok_for_unpickled_methods(method: str) -> None:
    from dh.jobutils import mpf, values

    assert values(mpf(lambda x: x + 1, [1, 2, 3], method, workers=2)) == [2, 3, 4]


@pytest.mark.skipif(HAS_JOBLIB, reason="only meaningful without joblib")
def test_joblib_unavailable_error() -> None:
    import dh.jobutils as M
    from dh.jobutils import mpf

    with pytest.raises(M.MethodUnavailableError):
        mpf(square, [1], Method.JOBLIB)


@pytest.mark.parametrize("method", [Method.THREAD, Method.PROCESS])
def test_progress_backend_missing_is_non_fatal(method: str) -> None:
    from dh.jobutils import mpf, values

    # Whatever is installed, a progress request must never break the run.
    out = mpf(square, list(range(5)), method, progress="rich")
    assert values(out) == [x * x for x in range(5)]


@pytest.mark.skipif(not POSIX, reason="needs fork/os._exit semantics")
def test_dead_worker_marks_outcomes_failed_not_hang() -> None:
    from dh.jobutils import mpf

    out = mpf(die, [1, 2, 3, 4], Method.PROCESS, workers=2, chunksize=1)
    assert len(out) == 4
    assert all(not o.ok for o in out)


def test_thread_runs_concurrently() -> None:
    import time
    from dh.jobutils import mpf

    start = time.perf_counter()
    out = mpf(sleepy, [0.2] * 8, Method.THREAD, workers=8)
    assert time.perf_counter() - start < 1.0  # serial would be 1.6 s
    assert all(o.ok for o in out)


@pytest.mark.skipif(not POSIX, reason="fork")
def test_keyboard_interrupt_propagates_and_closes_progress(monkeypatch: Any) -> None:
    import dh.jobutils as M
    from dh.jobutils import mpf

    events: list[str] = []

    class Bar:
        def advance(self, n: int = 1) -> NoReturn:
            raise KeyboardInterrupt

        def close(self) -> None:
            events.append("closed")

    monkeypatch.setattr(M, "_make_progress", lambda *a, **k: Bar())
    with pytest.raises(KeyboardInterrupt):
        mpf(square, list(range(10)), Method.PROCESS, workers=2, progress="tqdm")
    assert events == ["closed"]


def test_not_completed_items_are_filled(monkeypatch: Any) -> None:
    """If a backend raises mid-run, unfinished items become failed outcomes."""
    import dh.jobutils as M
    from dh.jobutils import mpf

    def broken_runner(*_a: Any, **_k: Any):
        from dh.jobutils import Outcome

        yield Outcome(0, 0, value=0)
        msg = "backend exploded"
        raise RuntimeError(msg)

    monkeypatch.setattr(M, "_select_runner", broken_runner)
    out = mpf(square, [0, 1, 2], Method.THREAD)
    assert out[0].ok
    assert [o.ok for o in out] == [True, False, False]
    assert "backend exploded" in (out[1].error or "")
    assert out[2].item == 2  # source item preserved

    with pytest.raises(M.MpfError, match="aborted"):
        mpf(square, [0, 1, 2], Method.THREAD, on_error="raise")


def test_logging_toggle_does_not_leak_state() -> None:
    from dh.jobutils import mpf, values

    mpf(square, [1, 2], Method.THREAD, logging=True)
    # Module logging is switched back off afterwards; a second plain call must still work.
    assert values(mpf(square, [1, 2], Method.THREAD)) == [1, 4]


# --------------------------------------------------------------------------- #
# @mpf_task / TaskHandle / gather
# --------------------------------------------------------------------------- #


@mpf_task
def t_inc(x: int) -> int:
    return x + 1


@mpf_task(method="process")
def p_inc(x: int) -> int:
    return x + 1


@mpf_task(method="process")
def p_die() -> None:
    os._exit(9)


@mpf_task(method="process")
def p_unpicklable() -> object:
    import threading

    return threading.Lock()


@mpf_task
def t_fail(x: int) -> int:
    msg = f"bad {x}"
    raise RuntimeError(msg)


def test_task_thread_single_call() -> None:
    h = t_inc(1)
    assert h.result(timeout=5) == 2
    assert h.done()
    assert h.outcome.ok


@pytest.mark.skipif(not POSIX, reason="fork")
def test_task_process_single_call() -> None:
    assert p_inc(41).result(timeout=10) == 42


def test_task_failure_raises_task_error_but_outcome_does_not() -> None:
    from dh.jobutils import TaskError

    h = t_fail(7)
    with pytest.raises(TaskError, match="bad 7"):
        h.result(timeout=5)
    out = h.outcome  # regression: must not raise for failed tasks
    assert not out.ok
    assert out.error == "RuntimeError: bad 7"


def test_task_result_timeout() -> None:
    @mpf_task
    def slow() -> int:
        import time

        time.sleep(0.5)
        return 1

    h = slow()
    with pytest.raises(TimeoutError):
        h.result(timeout=0.01)
    assert h.result(timeout=5) == 1


@pytest.mark.skipif(not POSIX, reason="fork")
def test_task_dead_process_reports_exit_code() -> None:
    h = p_die()
    out = h.outcome
    assert not out.ok
    assert "WorkerExited" in (out.error or "")
    assert "9" in (out.error or "")


@pytest.mark.skipif(not POSIX, reason="fork")
def test_task_unpicklable_result_is_error_not_hang() -> None:
    out = p_unpicklable().outcome
    assert not out.ok


def test_gather_collect_and_raise() -> None:
    import dh.jobutils as M
    from dh.jobutils import TaskError

    good = [t_inc(i) for i in range(3)]
    bad = [t_fail(1)]
    results, errors = M.gather_tasks([*good, *bad], timeout=5)
    assert results == [1, 2, 3]
    assert len(errors) == 1
    assert isinstance(errors[0], TaskError)

    with pytest.raises(TaskError):
        M.gather_tasks([t_fail(2), t_inc(1)], timeout=5, on_error="raise")
    with pytest.raises(ValueError, match="on_error"):
        M.gather_tasks([], on_error="x")  # type: ignore[arg-type]


def test_concurrency_limit_enforced() -> None:
    import threading
    import dh.jobutils as M

    lock = threading.Lock()
    state = {"now": 0, "peak": 0}

    @mpf_task(workers=2)
    def work() -> None:
        import time

        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1

    handles = [work() for _ in range(8)]
    M.gather_tasks(handles, timeout=10)
    assert state["peak"] <= 2


@pytest.mark.skipif(not POSIX, reason="fork")
def test_process_task_limit_bounds_children() -> None:
    """Regression: the semaphore used to be copied into each forked child."""
    import time
    import dh.jobutils as M

    @mpf_task(method="process", workers=2)
    def snooze() -> float:
        time.sleep(0.3)
        return 1.0

    start = time.perf_counter()
    handles = [snooze() for _ in range(4)]
    M.gather_tasks(handles, timeout=20)
    # 4 tasks at 2-wide parallelism need two waves (>= ~0.6 s); an ineffective limit finishes in ~0.3 s.
    assert time.perf_counter() - start >= 0.55


def test_active_and_join_tasks() -> None:
    import dh.jobutils as M

    @mpf_task
    def nap() -> None:
        import time

        time.sleep(0.2)

    h = nap()
    assert any(w.is_alive() for w in M.active_tasks())
    M.join_tasks(timeout=5)
    assert h.done()
    assert M.active_tasks() == [] or all(not w.is_alive() for w in M.active_tasks())


def test_task_map_defaults_and_explicit_method() -> None:
    from dh.jobutils import values

    assert values(t_inc.map([1, 2, 3], workers=2)) == [2, 3, 4]

    # Regression: an explicit THREAD on the decorator must be honoured by .map (lambdas are
    # unpicklable, so a silent switch to a process pool would raise TypeError).
    @mpf_task(method=Method.THREAD)
    def inc(x: int) -> int:
        return x + 1

    assert values(inc.map([1, 2, 3], workers=2)) == [2, 3, 4]


def test_task_wraps_metadata() -> None:
    assert t_inc.__name__ == "t_inc"
    assert t_inc.__wrapped__ is not None


def test_task_invalid_limits() -> None:
    with pytest.raises(ValueError, match=">= 1"):
        mpf_task(workers=0)(square)
