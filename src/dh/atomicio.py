"""Atomic file replacement and serialization helpers (Python 3.11+).

Replacement is atomic, not a transaction across a target and its backup. Use
``lock_path`` with all cooperating writers for serialized read-modify-write.
Use trusted directories: these helpers are not a sandbox for untrusted paths.
"""

from __future__ import annotations

import bz2
import codecs
import contextlib
import csv
import dataclasses
import errno
import gzip
import importlib
import io
import json
import logging
import lzma
import os
import pickle
import secrets
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType, TracebackType
from typing import Any, BinaryIO, Literal, Self, cast

__all__: list[str] = [
    "DEFAULT_OPTIONS",
    "Options",
    "WriteResult",
    "atomic_read",
    "atomic_write",
    "atomic_write_bytes",
    "atomic_write_csv",
    "atomic_write_json",
    "atomic_write_pickle",
    "atomic_write_text",
    "atomic_write_toml",
    "atomic_write_yaml",
]

PathLike = str | os.PathLike[str]
Format = Literal["json", "yaml", "toml", "pickle", "csv", "text", "bytes", "msgpack"]
Compression = Literal["gzip", "bz2", "lzma", "zstd"]
Sync = Literal["fsync", "fdatasync", "none"]
_RAW_TYPES: tuple[Any, ...] = (bytes, bytearray, memoryview)
_IN_PLACE_ERRNOS = frozenset((
    errno.EACCES,
    errno.EPERM,
    errno.EXDEV,
    errno.ENOTSUP,
    errno.EOPNOTSUPP,
    errno.ENOSYS,
    errno.EROFS,
))


class _Unset:
    __slots__ = ()

    def __repr__(self) -> str:
        return "<UNSET>"


_UNSET = _Unset()


@dataclass(frozen=True)
class Options:
    """Write settings. Explicit ``mode`` and ``mode_from`` override ``preserve_mode``.

    ``preserve_times`` copies both access and modification times. ``fallback``
    restages in the target directory on a cross-device replacement failure.
    Independently, ``in_place_fallback`` opts into a non-atomic write on selected
    filesystem errors, for example on restricted Android shared storage.
    With a backup, ``rollback_on_fallback_error`` attempts best-effort restore.
    ``verify`` checks staged bytes before publication, or the final bytes after
    an in-place write. Directory syncing is best-effort.
    """

    encoding: str = "utf-8"
    errors: str = "strict"
    newline: str | None = None
    as_json: bool | None = None
    indent: int | None = 2
    sort_keys: bool = False
    ensure_ascii: bool = False
    trailing_newline: bool = True
    format: Format | None = None
    serializer: Callable[[Any], bytes] | None = None
    json_default: Callable[[Any], Any] | None = None
    json_kwargs: dict[str, Any] = field(default_factory=dict)
    bom: bool = False
    compression: Compression | None = None
    compresslevel: int | None = None
    mode: int | None = None
    mode_from: PathLike | None = None
    preserve_times: bool = False
    dir_mode: int | None = None
    backup: bool | PathLike = False
    backup_suffix: str = ".bak"
    reflink: bool = False
    mkdir: bool = True
    fsync: bool = True
    fsync_dir: bool = True
    sync: Sync = "fsync"
    tmp_dir: PathLike | None = None
    fallback: bool = True
    rollback_on_fallback_error: bool = True
    exclusive: bool = False
    keep_tmp_on_error: bool = False
    retry: int = 0
    retry_delay: float = 0.1
    update: Callable[[bytes | None], Any] | None = None
    skip_unchanged: bool = False
    follow_symlinks: bool = True
    lock: contextlib.AbstractContextManager[Any] | None = None
    lock_path: PathLike | None = None
    lock_timeout: float | None = None
    validate: Callable[[Any], bool] | None = None
    pre_write_hook: Callable[[Any], Any] | None = None
    post_write_hook: Callable[[Path], None] | None = None
    verify: bool = False
    dry_run: bool = False
    logger: logging.Logger | None = None
    on_error: Callable[[BaseException], None] | None = None
    on_success: Callable[[WriteResult], None] | None = None
    suppress_errors: bool = False
    preserve_mode: bool = True
    new_file_mode: int = 0o666  # Used when no mode is copied or set; subject to umask.
    in_place_fallback: bool = False


DEFAULT_OPTIONS = Options()
_OPT_KEYS = frozenset(f.name for f in dataclasses.fields(Options))


@dataclass
class WriteResult:
    """Outcome of a write. ``tmp_path`` records the staging filename, not a live file."""

    path: Path
    bytes_written: int = 0
    written: bool = True
    skipped: bool = False
    dry_run: bool = False
    backup_path: Path | None = None
    tmp_path: Path | None = None
    elapsed: float = 0.0
    format: str | None = None
    failed: bool = False
    error: BaseException | None = None
    used_in_place_fallback: bool = False  # Also true for a failed fallback attempt.

    def __bool__(self) -> bool:
        return not self.failed


class _PathLock:
    def __init__(self, path: PathLike, timeout: float | None = None) -> None:
        self.path = Path(path)
        self.timeout = timeout
        self._fh: BinaryIO | None = None

    def __enter__(self) -> Self:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        start = time.monotonic()
        try:
            while True:
                try:
                    if sys.platform == "win32":
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._fh = fh
                    return self
                except OSError as exc:
                    if exc.errno not in (
                        errno.EACCES,
                        errno.EAGAIN,
                        errno.EDEADLK,
                        errno.EWOULDBLOCK,
                    ):
                        raise
                    if self.timeout is not None and time.monotonic() - start >= self.timeout:
                        raise TimeoutError(f"Could not acquire lock on {self.path!s} within {self.timeout}s") from exc
                    time.sleep(0.05)
        except BaseException:
            fh.close()
            raise

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._fh is not None:
            # Closing the descriptor releases the OS lock.
            self._fh.close()
            self._fh = None


def _resolve_lock(opts: Options) -> contextlib.AbstractContextManager[Any]:
    if opts.lock is not None:
        return opts.lock
    if opts.lock_path is not None:
        return _PathLock(opts.lock_path, timeout=opts.lock_timeout)
    return contextlib.nullcontext()


def _optional_module(name: str, package: str, feature: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        raise ImportError(f"{feature} requires the `{package}` package") from exc


def _json_default(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    if isinstance(obj, (set, frozenset)):
        return list(obj)
    if isinstance(obj, os.PathLike):
        return os.fspath(obj)
    isoformat = getattr(obj, "isoformat", None)
    if callable(isoformat):
        return isoformat()
    raise TypeError(f"Cannot serialize {type(obj).__name__}")


def _make_json_default(
    user_default: Callable[[Any], Any] | None,
) -> Callable[[Any], Any]:
    if user_default is None:
        return _json_default

    def composed(obj: Any) -> Any:
        try:
            return user_default(obj)
        except TypeError:
            return _json_default(obj)

    return composed


def _is_encoding(name: str) -> bool:
    try:
        codecs.lookup(name)
    except LookupError:
        return False
    return True


def _encode(text: str, opts: Options) -> bytes:
    encoding = opts.encoding
    if opts.bom and not encoding.lower().replace("_", "-").endswith("-sig"):
        if _is_encoding(encoding + "-sig"):
            encoding += "-sig"
        elif codecs.lookup(encoding).name == "utf-8":
            encoding = "utf-8-sig"
    return text.encode(encoding, opts.errors)


def _apply_newline(text: str, newline: str | None) -> str:
    if newline is None or newline == "":
        return text
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", newline)


def _serialize_via_format(data: Any, fmt: Format, opts: Options) -> bytes:
    if fmt == "json":
        # Let json_kwargs override defaults without passing duplicate keywords.
        kwargs: dict[str, Any] = {
            "indent": opts.indent,
            "sort_keys": opts.sort_keys,
            "ensure_ascii": opts.ensure_ascii,
            "default": _make_json_default(opts.json_default),
        }
        kwargs.update(opts.json_kwargs)
        text = json.dumps(data, **kwargs)
        return _encode(text + "\n" if opts.trailing_newline else text, opts)
    if fmt == "yaml":
        yaml = _optional_module("yaml", "PyYAML", "format='yaml'")
        text = yaml.safe_dump(data, sort_keys=opts.sort_keys, allow_unicode=not opts.ensure_ascii)
        return _encode(text, opts)
    if fmt == "toml":
        tomli_w = _optional_module("tomli_w", "tomli-w", "format='toml'")
        return _encode(tomli_w.dumps(data), opts)
    if fmt == "pickle":
        return pickle.dumps(data)
    if fmt == "csv":
        with io.StringIO(newline="") as buf:
            csv.writer(buf).writerows(data)
            text = buf.getvalue()
        return _encode(_apply_newline(text, opts.newline), opts)
    if fmt == "msgpack":
        msgpack = _optional_module("msgpack", "msgpack", "format='msgpack'")
        return cast(bytes, msgpack.packb(data, use_bin_type=True))
    if fmt == "text":
        if not isinstance(data, str):
            raise TypeError(f"format='text' requires str, got {type(data).__name__}")
        text = data
        if opts.trailing_newline and not text.endswith(("\n", "\r")):
            text += "\n"
        return _encode(_apply_newline(text, opts.newline), opts)
    if fmt == "bytes":
        if not isinstance(data, _RAW_TYPES):
            raise TypeError(f"format='bytes' requires bytes-like, got {type(data).__name__}")
        return bytes(data)
    raise ValueError(f"Unknown format: {fmt!r}")


def _serialize_inner(data: Any, opts: Options) -> bytes:
    if opts.serializer is not None:
        payload = opts.serializer(data)
        if not isinstance(payload, _RAW_TYPES):
            raise TypeError(f"serializer must return bytes-like, got {type(payload).__name__}")
        return bytes(payload)
    if opts.format is not None:
        return _serialize_via_format(data, opts.format, opts)
    as_json = opts.as_json
    if as_json is None:
        as_json = not isinstance(data, (*_RAW_TYPES, str))
    if as_json:
        return _serialize_via_format(data, "json", opts)
    if isinstance(data, _RAW_TYPES):
        return bytes(data)
    if isinstance(data, str):
        return _encode(_apply_newline(data, opts.newline), opts)
    raise TypeError(f"Cannot write {type(data).__name__} as text; use as_json=True or format=")


def _compress(data: bytes, compression: Compression, level: int | None) -> bytes:
    if compression == "gzip":
        return gzip.compress(data, compresslevel=level if level is not None else 9, mtime=0)
    if compression == "bz2":
        return bz2.compress(data, compresslevel=level if level is not None else 9)
    if compression == "lzma":
        return lzma.compress(data, preset=level)
    if compression == "zstd":
        zstd = _optional_module("zstandard", "zstandard", "compression='zstd'")
        return cast(
            bytes,
            zstd.ZstdCompressor(level=level if level is not None else 3).compress(data),
        )
    raise ValueError(f"Unknown compression: {compression!r}")


def _decompress(data: bytes, compression: Compression) -> bytes:
    if compression == "gzip":
        return gzip.decompress(data)
    if compression == "bz2":
        return bz2.decompress(data)
    if compression == "lzma":
        return lzma.decompress(data)
    if compression == "zstd":
        zstd = _optional_module("zstandard", "zstandard", "compression='zstd'")
        return cast(bytes, zstd.ZstdDecompressor().decompress(data))
    raise ValueError(f"Unknown compression: {compression!r}")


def _serialize(data: Any, opts: Options) -> bytes:
    payload = _serialize_inner(data, opts)
    if opts.compression is not None:
        return _compress(payload, opts.compression, opts.compresslevel)
    return payload


def _do_sync(fd: int, sync: Sync) -> None:
    if sync == "none":
        return
    if sync == "fdatasync" and hasattr(os, "fdatasync"):
        os.fdatasync(fd)
    else:
        os.fsync(fd)


def _fsync_dir(directory: Path) -> None:
    if os.name != "posix":
        return
    with contextlib.suppress(OSError):
        fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _reflink(src: Path, dst: Path) -> None:
    if sys.platform != "linux":
        raise OSError(errno.ENOTSUP, "Linux reflink not supported on this platform")
    import fcntl

    ficlone = 0x40049409
    with src.open("rb") as source, dst.open("wb") as destination:
        fcntl.ioctl(destination.fileno(), ficlone, source.fileno())
    shutil.copystat(src, dst)


def _backup(src: Path, dst: Path, opts: Options) -> None:
    if src.resolve() == dst.resolve():
        raise shutil.SameFileError(f"Backup path refers to the target: {dst}")
    try:
        same = src.samefile(dst)
    except FileNotFoundError:
        same = False
    if same:
        raise shutil.SameFileError(f"Backup path refers to the target: {dst}")

    fd, filename = tempfile.mkstemp(prefix=".atomicio-backup-", dir=dst.parent)
    tmp = Path(filename)
    try:
        try:
            if opts.reflink:
                try:
                    _reflink(src, tmp)
                except OSError:
                    shutil.copy2(src, tmp)
            else:
                shutil.copy2(src, tmp)
            if opts.fsync:
                _do_sync(fd, opts.sync)
        finally:
            os.close(fd)
        os.replace(tmp, dst)
        if opts.fsync and opts.fsync_dir and opts.sync != "none":
            _fsync_dir(dst.parent)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _retry_replace(tmp: Path, target: Path, opts: Options) -> None:
    attempts = max(1, opts.retry + 1)
    for attempt in range(1, attempts + 1):
        try:
            if opts.exclusive:
                # No unsafe check-then-replace fallback if hard links fail.
                os.link(tmp, target)
            else:
                os.replace(tmp, target)
        except OSError as exc:
            if attempt == attempts or exc.errno in (errno.EEXIST, errno.EXDEV):
                raise
            time.sleep(opts.retry_delay * attempt)
        else:
            return


def _existing_file(target: Path, *, follow_symlinks: bool) -> os.stat_result | None:
    try:
        existing = target.stat()
    except FileNotFoundError:
        return None
    if stat.S_ISREG(existing.st_mode):
        return existing
    if not follow_symlinks and target.is_symlink():
        return None  # The link itself can be replaced without opening its referent.
    if stat.S_ISDIR(existing.st_mode):
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), target)
    raise OSError(errno.EINVAL, "Refusing to write to a non-regular file", target)


def _replacement_mode(opts: Options, existing: os.stat_result | None) -> int | None:
    if opts.mode is not None:
        return opts.mode
    if opts.mode_from is not None:
        return stat.S_IMODE(Path(opts.mode_from).stat().st_mode)
    if opts.preserve_mode and existing is not None:
        return stat.S_IMODE(existing.st_mode)
    return None


def _replace_atomically(
    target: Path,
    payload: bytes,
    opts: Options,
    *,
    existing: os.stat_result | None,
    mode: int | None,
) -> Path:
    parent = target.parent
    tmp_dir = Path(opts.tmp_dir) if opts.tmp_dir is not None else parent
    # Fixed-length prefix also works for targets near the filename length limit.
    tmp = tmp_dir / f".atomicio-{secrets.token_hex(16)}.tmp"
    access = os.O_RDWR if opts.verify else os.O_WRONLY
    flags = access | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600 if mode is not None else opts.new_file_mode)
    committed = False
    try:
        with os.fdopen(fd, "w+b" if opts.verify else "wb") as file:
            file.write(payload)
            file.flush()
            if opts.verify:
                file.seek(0)
                if file.read() != payload:
                    raise OSError(
                        errno.EIO,
                        f"Verification failed: staged bytes differ for {target}",
                    )
            if mode is not None:
                os.chmod(tmp, mode)
            if opts.preserve_times and existing is not None:
                os.utime(tmp, ns=(existing.st_atime_ns, existing.st_mtime_ns))
            if opts.fsync:
                _do_sync(file.fileno(), opts.sync)
        try:
            _retry_replace(tmp, target, opts)
        except OSError as exc:
            if not opts.fallback or exc.errno != errno.EXDEV or tmp_dir == parent:
                raise
            # Restage on the target filesystem without opening the destination.
            replacement = _replace_atomically(
                target,
                payload,
                dataclasses.replace(opts, tmp_dir=None),
                existing=existing,
                mode=mode,
            )
            committed = True
            return replacement
        committed = True
    finally:
        if committed or not opts.keep_tmp_on_error:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
    if opts.fsync and opts.fsync_dir and opts.sync != "none":
        _fsync_dir(parent)
        if tmp_dir != parent:
            _fsync_dir(tmp_dir)
    return tmp


def _write_in_place(
    target: Path,
    payload: bytes,
    opts: Options,
    *,
    existing: os.stat_result | None,
    mode: int | None,
    backup_path: Path | None,
) -> None:
    """Write directly, without truncating before the opened inode is checked."""
    if target.is_symlink():
        raise OSError(errno.ELOOP, "In-place fallback refuses to replace a symlink", target)
    access = os.O_RDWR if opts.verify else os.O_WRONLY
    flags = access | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    if existing is None:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(target, flags, opts.new_file_mode)
    with os.fdopen(fd, "r+b" if opts.verify else "wb") as file:
        opened = os.fstat(file.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise OSError(errno.EINVAL, "In-place fallback requires a regular file", target)
        if existing is not None and not os.path.samestat(opened, existing):
            raise OSError(errno.EAGAIN, "Target changed before in-place fallback", target)
        try:
            file.write(payload)
            file.flush()
            file.truncate(len(payload))
            if opts.verify:
                file.seek(0)
                if file.read() != payload:
                    raise OSError(errno.EIO, "In-place verification failed", target)
            # Leaving an existing inode in place already preserves its mode.
            if mode is not None and (opts.mode is not None or opts.mode_from is not None):
                os.chmod(target, mode)
            if opts.preserve_times and existing is not None:
                os.utime(target, ns=(existing.st_atime_ns, existing.st_mtime_ns))
            if opts.fsync:
                _do_sync(file.fileno(), opts.sync)
        except OSError as exc:
            if opts.rollback_on_fallback_error and backup_path is not None and existing is not None:
                try:
                    with backup_path.open("rb") as backup_file:
                        file.seek(0)
                        shutil.copyfileobj(backup_file, file)
                        file.flush()
                        file.truncate()
                    if stat.S_IMODE(os.fstat(file.fileno()).st_mode) != stat.S_IMODE(existing.st_mode):
                        os.chmod(target, stat.S_IMODE(existing.st_mode))
                    if opts.preserve_times:
                        os.utime(target, ns=(existing.st_atime_ns, existing.st_mtime_ns))
                    if opts.fsync:
                        _do_sync(file.fileno(), opts.sync)
                except OSError as restore_error:
                    exc.add_note(f"Could not restore {target} from {backup_path}: {restore_error}")
            raise
    if existing is None and opts.fsync and opts.fsync_dir and opts.sync != "none":
        _fsync_dir(target.parent)


def _resolve_options(opt: Any, kwargs: dict[str, Any]) -> Options:
    base = DEFAULT_OPTIONS
    overrides: dict[str, Any] = {}
    if isinstance(opt, Options):
        base = opt
    elif isinstance(opt, bool):
        overrides["backup"] = opt
    elif isinstance(opt, int):
        overrides["mode"] = opt
    elif isinstance(opt, str):
        overrides["encoding" if _is_encoding(opt) else "mode_from"] = opt
    elif isinstance(opt, os.PathLike):
        overrides["mode_from"] = opt
    elif hasattr(opt, "__enter__") and hasattr(opt, "__exit__"):
        overrides["lock"] = opt
    elif opt is not None:
        raise TypeError(f"Unsupported opt value: {type(opt).__name__}")
    for key, value in kwargs.items():
        if key not in _OPT_KEYS:
            raise TypeError(f"Unknown option: {key!r}")
        overrides[key] = value
    return dataclasses.replace(base, **overrides) if overrides else base


def _notify_success(opts: Options, result: WriteResult, start: float) -> WriteResult:
    result.elapsed = time.monotonic() - start
    if opts.on_success is not None:
        with contextlib.suppress(Exception):
            opts.on_success(result)
    return result


def atomic_write(
    path: PathLike,
    data: Any = _UNSET,
    opt: Any = None,
    *,
    update: Callable[[bytes | None], Any] | None = None,
    **kwargs: Any,
) -> WriteResult:
    """Serialize data and publish it with an atomic replacement.

    Pass ``update`` instead of data to compute new data from the old bytes.
    By default symlinks are resolved before writing. With ``follow_symlinks=False``
    the final directory entry is replaced, but metadata, backup, and update can
    still use a regular-file referent. Use a separate, stable path for the lock.
    ``in_place_fallback=True`` can leave partial content on failure; it is
    disabled for exclusive writes and does not replace symlink entries.
    """
    opts = _resolve_options(opt, kwargs)
    if update is not None:
        if opts.update is not None:
            raise TypeError("Specify `update=` either as a kwarg or inside Options, not both")
        opts = dataclasses.replace(opts, update=update)
    if opts.update is not None:
        if data is not _UNSET:
            raise TypeError("Provide either `data` or `update=`, not both")
    elif data is _UNSET:
        raise TypeError("atomic_write() requires `data` or `update=`")

    target = Path(os.path.realpath(path)) if opts.follow_symlinks else Path(path)
    start = time.monotonic()
    result = WriteResult(path=target, written=False, dry_run=opts.dry_run, format=opts.format)
    try:
        backup_path: Path | None = None
        if opts.backup is True:
            backup_path = target.with_name(target.name + opts.backup_suffix)
        elif opts.backup is not False:
            backup_path = Path(opts.backup)
        if opts.lock is None and opts.lock_path is not None:
            lock_path = Path(opts.lock_path).resolve()
            if lock_path == target.resolve() or (backup_path is not None and lock_path == backup_path.resolve()):
                raise ValueError("lock_path must be separate from the target and backup")
        # A dry run does not create a lock file (or its parent).
        lock_cm = _resolve_lock(opts) if not opts.dry_run or opts.lock is not None else contextlib.nullcontext()
        with lock_cm:
            if opts.exclusive and not opts.dry_run:
                # Fast failure only. The hard-link publish still enforces exclusivity.
                try:
                    target.lstat()
                except FileNotFoundError:
                    pass
                else:
                    raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), target)
            existing = _existing_file(target, follow_symlinks=opts.follow_symlinks)
            if opts.update is not None:
                payload_data = opts.update(target.read_bytes() if existing is not None else None)
            else:
                payload_data = data
            if opts.pre_write_hook is not None:
                payload_data = opts.pre_write_hook(payload_data)
            if opts.validate is not None and not opts.validate(payload_data):
                raise ValueError("validate() returned False; refusing to write")
            payload = _serialize(payload_data, opts)
            result.bytes_written = len(payload)
            if opts.dry_run:
                return _notify_success(opts, result, start)
            if opts.skip_unchanged and existing is not None and not target.is_symlink():
                with contextlib.suppress(OSError):
                    if target.read_bytes() == payload:
                        result.skipped = True
                        return _notify_success(opts, result, start)
            mode = _replacement_mode(opts, existing)
            if opts.mkdir:
                target.parent.mkdir(
                    parents=True,
                    exist_ok=True,
                    mode=opts.dir_mode if opts.dir_mode is not None else 0o777,
                )
            if backup_path is not None and existing is not None:
                _backup(target, backup_path, opts)
                result.backup_path = backup_path
            try:
                result.tmp_path = _replace_atomically(target, payload, opts, existing=existing, mode=mode)
            except OSError as exc:
                if not opts.in_place_fallback or opts.exclusive or exc.errno not in _IN_PLACE_ERRNOS:
                    raise
                result.used_in_place_fallback = True
                _write_in_place(
                    target,
                    payload,
                    opts,
                    existing=existing,
                    mode=mode,
                    backup_path=result.backup_path,
                )
            result.written = True
            if opts.post_write_hook is not None:
                with contextlib.suppress(Exception):
                    opts.post_write_hook(target)
            _notify_success(opts, result, start)
            if opts.logger is not None:
                opts.logger.debug("atomic_write: wrote %d bytes to %s", len(payload), target)
            return result
    except BaseException as exc:
        if opts.on_error is not None:
            with contextlib.suppress(Exception):
                opts.on_error(exc)
        if isinstance(exc, OSError):
            result.failed = True
            result.error = exc
            result.elapsed = time.monotonic() - start
            if opts.logger is not None:
                opts.logger.debug("atomic_write: OSError for %s: %s", target, exc)
            if opts.suppress_errors:
                return result
        raise


def _atomic_write(
    target: Path,
    content: str,
    *,
    preserve_mode: bool,
    preserve_mtime: bool,
) -> None:
    """Compatibility helper: write exact UTF-8 text and return ``None``.

    ``preserve_mtime`` preserves both atime and mtime, as in the caller's
    original helper. The parent must exist. Replace the final path entry,
    not a symlink's referent. New files default to owner-only permissions.
    """
    atomic_write_text(
        target,
        content,
        trailing_newline=False,
        newline="",
        preserve_mode=preserve_mode,
        preserve_times=preserve_mtime,
        new_file_mode=0o600,
        follow_symlinks=False,
        mkdir=False,
        fallback=False,
        fsync=False,
    )


def atomic_read(
    path: PathLike,
    *,
    format: Format | None = None,
    compression: Compression | None = None,
    encoding: str = "utf-8",
    errors: str = "strict",
    deserializer: Callable[[bytes], Any] | None = None,
) -> Any:
    """Read and optionally deserialize a file. Only unpickle trusted data."""
    raw = Path(path).read_bytes()
    if compression is not None:
        raw = _decompress(raw, compression)
    if deserializer is not None:
        return deserializer(raw)
    if format is None or format == "bytes":
        return raw
    if format == "pickle":
        return pickle.loads(raw)
    if format == "msgpack":
        msgpack = _optional_module("msgpack", "msgpack", "format='msgpack'")
        return msgpack.unpackb(raw, raw=False)
    text = raw.decode(encoding, errors)
    if format == "text":
        return text
    if format == "json":
        return json.loads(text)
    if format == "yaml":
        yaml = _optional_module("yaml", "PyYAML", "format='yaml'")
        return yaml.safe_load(text)
    if format == "toml":
        import tomllib

        return tomllib.loads(text)
    if format == "csv":
        with io.StringIO(text, newline="") as buf:
            return list(csv.reader(buf))
    raise ValueError(f"Unknown format: {format!r}")


def atomic_write_text(path: PathLike, text: str, **kwargs: Any) -> WriteResult:
    kwargs.setdefault("format", "text")
    return atomic_write(path, text, **kwargs)


def atomic_write_bytes(path: PathLike, data: bytes, **kwargs: Any) -> WriteResult:
    kwargs.setdefault("format", "bytes")
    return atomic_write(path, data, **kwargs)


def atomic_write_json(path: PathLike, obj: Any, **kwargs: Any) -> WriteResult:
    kwargs.setdefault("format", "json")
    return atomic_write(path, obj, **kwargs)


def atomic_write_yaml(path: PathLike, obj: Any, **kwargs: Any) -> WriteResult:
    kwargs.setdefault("format", "yaml")
    return atomic_write(path, obj, **kwargs)


def atomic_write_toml(path: PathLike, obj: Any, **kwargs: Any) -> WriteResult:
    kwargs.setdefault("format", "toml")
    return atomic_write(path, obj, **kwargs)


def atomic_write_pickle(path: PathLike, obj: Any, **kwargs: Any) -> WriteResult:
    kwargs.setdefault("format", "pickle")
    return atomic_write(path, obj, **kwargs)


def atomic_write_csv(path: PathLike, rows: Any, **kwargs: Any) -> WriteResult:
    kwargs.setdefault("format", "csv")
    return atomic_write(path, rows, **kwargs)
