from __future__ import annotations

from pathlib import Path
from typing import Any


# Import from your mpf module (adjust import path if needed)
from dh.jobutils import Method


ALL_METHODS: list[Method] = [
    Method.IMAP_UNORDERED,
    Method.IMAP,
    Method.MAP,
    Method.MAP_ASYNC,
    Method.STARMAP,
    Method.STARMAP_ASYNC,
    Method.APPLY_ASYNC,
    Method.PROCESS,
    Method.THREAD,
    Method.JOBLIB,
]


def file_sha256(path: Path, buf_size: int = 262_144) -> str:
    """Compute SHA-256 hex digest of a file using a streaming buffer."""
    import hashlib

    hasher = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(buf_size):
            hasher.update(chunk)
    return hasher.hexdigest()


def collect_files(folder: Path, *, recursive: bool = True) -> list[Path]:
    """Collect regular files under folder in deterministic order."""
    iterator = folder.rglob("*") if recursive else folder.glob("*")
    files = [p for p in iterator if p.is_file()]
    files.sort()
    return files


def run_single_benchmark(
    method: Method,
    files: list[Path],
    *,
    workers: int | None,
    chunksize: int | None,
    max_in_flight: int | None,
    mp_context: str | None,
) -> dict[str, Any]:
    """Run mpf for a single method and collect timing + outcome stats."""
    import time
    from loguru import logger
    from dh.jobutils import MethodUnavailableError, MpfError, mpf, values

    t0 = time.perf_counter()
    try:
        if method in {Method.STARMAP, Method.STARMAP_ASYNC}:
            star_items = [(p, 262_144) for p in files]
            outcomes = mpf(
                file_sha256,
                star_items,
                method=method,
                workers=workers,
                chunksize=chunksize,
                max_in_flight=max_in_flight,
                mp_context=mp_context,
                ordered=False,
                on_error="collect",
            )
        else:
            outcomes = mpf(
                file_sha256,
                files,
                method=method,
                workers=workers,
                chunksize=chunksize,
                max_in_flight=max_in_flight,
                mp_context=mp_context,
                ordered=False,
                on_error="collect",
            )
        elapsed = time.perf_counter() - t0
        ok_vals = values(outcomes)
        failed_count = len(outcomes) - len(ok_vals)
        total_files = len(files)
        files_per_sec = (len(ok_vals) / elapsed) if elapsed > 0 else 0.0

        return {
            "method": method.value,
            "status": "ok",
            "elapsed_sec": round(elapsed, 6),
            "files_total": total_files,
            "files_hashed": len(ok_vals),
            "files_failed": failed_count,
            "files_per_sec": round(files_per_sec, 2),
        }
    except (MethodUnavailableError, MpfError, Exception) as exc:
        elapsed = time.perf_counter() - t0
        logger.warning("Method {} skipped/failed: {}: {}", method.value, type(exc).__name__, exc)
        return {
            "method": method.value,
            "status": "error",
            "error_type": type(exc).__name__,
            "error": str(exc),
            "elapsed_sec": round(elapsed, 6),
            "files_total": len(files),
            "files_hashed": 0,
            "files_failed": len(files),
            "files_per_sec": 0.0,
        }


def main() -> None:
    import argparse
    import json
    from loguru import logger

    parser = argparse.ArgumentParser(description="Benchmark all mpf methods hashing files in a folder and output JSON.")
    parser.add_argument("folder", type=Path, help="Target folder path to scan and hash.")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("mpf-hash-benchmark.json"),
        help="Output JSON report path (default: mpf-hash-benchmark.json).",
    )
    parser.add_argument(
        "--no-recursive",
        action="store_true",
        help="Only scan top-level files in folder (do not recurse into subdirectories).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Override worker count for all methods.",
    )
    parser.add_argument(
        "--chunksize",
        type=int,
        default=None,
        help="Override chunksize for all methods.",
    )
    parser.add_argument(
        "--max-in-flight",
        type=int,
        default=None,
        help="Override max_in_flight for all methods.",
    )
    parser.add_argument(
        "--mp-context",
        choices=["fork", "forkserver", "spawn"],
        default="fork",
        help="Multiprocessing start method (default: fork).",
    )
    parser.add_argument(
        "--stdout",
        action="store_true",
        help="Also print the JSON report to stdout.",
    )
    args = parser.parse_args()

    if not args.folder.exists() or not args.folder.is_dir():
        msg = f"Folder does not exist or is not a directory: {args.folder}"
        raise SystemExit(msg)

    files = collect_files(args.folder, recursive=not args.no_recursive)
    total_bytes = sum(p.stat().st_size for p in files)
    logger.info("Collected {} files ({} bytes) from {}", len(files), total_bytes, args.folder)

    results: list[dict[str, Any]] = []
    for method in ALL_METHODS:
        logger.info("Benchmarking method: {}", method.value)
        entry = run_single_benchmark(
            method,
            files,
            workers=args.workers,
            chunksize=args.chunksize,
            max_in_flight=args.max_in_flight,
            mp_context=args.mp_context,
        )
        results.append(entry)

    successful = [r for r in results if r["status"] == "ok"]
    fastest = min(successful, key=lambda r: r["elapsed_sec"])["method"] if successful else None

    report = {
        "folder": str(args.folder.resolve()),
        "recursive": not args.no_recursive,
        "files_count": len(files),
        "total_bytes": total_bytes,
        "mp_context": args.mp_context,
        "workers": args.workers,
        "chunksize": args.chunksize,
        "max_in_flight": args.max_in_flight,
        "fastest_method": fastest,
        "results": results,
    }

    json_text = json.dumps(report, indent=2)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json_text, encoding="utf-8")
    logger.success("Wrote benchmark report to {}", args.output)

    if args.stdout:
        print(json_text)


if __name__ == "__main__":
    raise SystemExit(main())
