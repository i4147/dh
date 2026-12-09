#!/usr/bin/env python3
"""Benchmark every mpf method by hashing all files under a folder; report as JSON.

Examples:
    python bench_mpf.py ~/storage/downloads
    python bench_mpf.py ./data --algo blake2b --repeat 5 --workers 4 -o result.json
    python bench_mpf.py ./data --methods thread,process,imap_unordered --max-files 500
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Any

from dh.jobutils import Method


READ_SIZE: int = 1024 * 1024


def hash_file(path: str, algo: str = "sha256") -> str:
    """Return the hex digest of a file (module-level so every backend can pickle it)."""
    import hashlib

    digest = hashlib.new(algo)
    with open(path, "rb") as fh:
        while block := fh.read(READ_SIZE):
            digest.update(block)
    return digest.hexdigest()


def collect_files(root: Path, pattern: str, max_files: int | None) -> list[str]:
    files: list[str] = []
    for path in sorted(root.rglob(pattern)):
        try:
            if path.is_file():
                files.append(str(path))
        except OSError:
            continue
        if max_files is not None and len(files) >= max_files:
            break
    return files


def total_bytes(files: list[str]) -> int:
    import os

    total = 0
    for name in files:
        try:
            total += os.path.getsize(name)
        except OSError:
            pass
    return total


def summarize(times: list[float], n_files: int, n_bytes: int) -> dict[str, Any]:
    import statistics

    best = min(times)
    mean = statistics.fmean(times)
    return {
        "runs_s": [round(t, 6) for t in times],
        "min_s": round(best, 6),
        "median_s": round(statistics.median(times), 6),
        "mean_s": round(mean, 6),
        "stdev_s": round(statistics.stdev(times), 6) if len(times) > 1 else 0.0,
        "files_per_s": round(n_files / best, 2) if best else None,
        "mb_per_s": round(n_bytes / 1e6 / best, 2) if best else None,
    }


def run_serial(func: Callable[..., Any], files: list[str]) -> tuple[float, dict[str, str]]:
    import time

    start = time.perf_counter()
    digests = {f: func(f) for f in files}
    return time.perf_counter() - start, digests


def bench_method(
    method: Method,
    func: Callable[..., Any],
    files: list[str],
    repeat: int,
    workers: int | None,
    chunksize: int | None,
    reference: dict[str, str],
    n_bytes: int,
) -> dict[str, Any]:
    import time
    from dh.jobutils import MethodUnavailableError, failures, mpf

    items: list[Any] = [(f,) for f in files] if method in (Method.STARMAP, Method.STARMAP_ASYNC) else files
    times: list[float] = []
    last: list = []
    try:
        for _ in range(repeat):
            start = time.perf_counter()
            last = mpf(func, items, method, workers=workers, chunksize=chunksize)
            times.append(time.perf_counter() - start)
    except MethodUnavailableError as exc:
        return {"status": "skipped", "reason": str(exc)}
    except Exception as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    failed = failures(last)
    got = {(o.item[0] if isinstance(o.item, tuple) else o.item): o.value for o in last if o.ok}
    mismatches = sum(1 for f in files if f in got and got[f] != reference.get(f))
    result: dict[str, Any] = {
        "status": "ok",
        **summarize(times, len(files), n_bytes),
        "failures": len(failed),
        "digest_mismatches": mismatches,
        "results_match_serial": not failed and mismatches == 0 and len(got) == len(files),
    }
    if failed:
        result["first_failure"] = {"item": str(failed[0].item), "error": failed[0].error}
    return result


def main(argv: list[str] | None = None) -> int:
    import argparse
    from functools import partial
    import hashlib
    import json
    import os
    import platform
    import sys
    import time

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path, help="folder whose files will be hashed (recursive)")
    parser.add_argument("-o", "--output", type=Path, help="write JSON here (default: stdout)")
    parser.add_argument("--algo", default="sha256", help="hashlib algorithm (default: sha256)")
    parser.add_argument("--pattern", default="*", help="glob pattern, e.g. '*.jpg' (default: *)")
    parser.add_argument("--max-files", type=int, help="cap the number of files")
    parser.add_argument("--repeat", type=int, default=3, help="timed runs per method (default: 3)")
    parser.add_argument(
        "--warmup", type=int, default=1, help="untimed serial passes to warm the page cache (default: 1)"
    )
    parser.add_argument("--workers", type=int, help="workers for every method (default: mpf auto)")
    parser.add_argument("--chunksize", type=int, help="chunksize for every method (default: mpf auto)")
    parser.add_argument(
        "--methods",
        default=",".join(m.value for m in Method),
        help="comma-separated subset of methods (default: all)",
    )
    args = parser.parse_args(argv)

    if not args.folder.is_dir():
        parser.error(f"not a directory: {args.folder}")
    if args.repeat < 1:
        parser.error("--repeat must be >= 1")
    if args.algo not in hashlib.algorithms_available:
        parser.error(f"unknown hash algorithm: {args.algo}")
    try:
        methods = [Method.parse(m) for m in args.methods.split(",") if m.strip()]
    except ValueError as exc:
        parser.error(str(exc))

    files = collect_files(args.folder, args.pattern, args.max_files)
    if not files:
        parser.error("no files found")
    n_bytes = total_bytes(files)
    func = partial(hash_file, algo=args.algo)

    print(f"{len(files)} files, {n_bytes / 1e6:.1f} MB", file=sys.stderr)
    for _ in range(args.warmup):
        run_serial(func, files)

    serial_times: list[float] = []
    reference: dict[str, str] = {}
    for _ in range(args.repeat):
        elapsed, reference = run_serial(func, files)
        serial_times.append(elapsed)
    baseline = summarize(serial_times, len(files), n_bytes)
    print(f"{'serial':<16} min {baseline['min_s']:.3f}s", file=sys.stderr)

    results: dict[str, Any] = {}
    for method in methods:
        res = bench_method(method, func, files, args.repeat, args.workers, args.chunksize, reference, n_bytes)
        if res["status"] == "ok" and baseline["min_s"]:
            res["speedup_vs_serial"] = round(baseline["min_s"] / res["min_s"], 2)
        results[method.value] = res
        shown = f"min {res['min_s']:.3f}s x{res['speedup_vs_serial']}" if res["status"] == "ok" else res["status"]
        print(f"{method.value:<16} {shown}", file=sys.stderr)

    ranking = sorted(
        (name for name, r in results.items() if r["status"] == "ok" and r["results_match_serial"]),
        key=lambda name: results[name]["min_s"],
    )
    report = {
        "meta": {
            "folder": str(args.folder.resolve()),
            "pattern": args.pattern,
            "algo": args.algo,
            "files": len(files),
            "bytes": n_bytes,
            "repeat": args.repeat,
            "warmup": args.warmup,
            "workers": args.workers,
            "chunksize": args.chunksize,
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "note": "Page cache is warmed first, so results mostly reflect CPU/IPC cost rather than disk speed.",
        },
        "serial": baseline,
        "methods": results,
        "ranking_fastest_first": ranking,
    }
    text = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(text + "\n")
        print(f"wrote {args.output}", file=sys.stderr)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
