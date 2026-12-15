"""pytest test-suite for dh.py (the optimized single-file module).

Run from the directory that contains both files::

    pytest dh_test.py -v

The suite covers: constants, lazy imports, utils, runcmd, atomicio, the
rich-based color helpers, binary detection, the mpf parallel runner, the
mpf_task decorator, and the debug-logging plumbing.

Optional backends are tested only when installed (rich is required;
PyYAML / tomli-w / msgpack / joblib / tqdm are autodetected).
"""

from __future__ import annotations

import io
import json as real_json
import logging
import os
import pickle as real_pickle
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import dh as mm  # noqa: E402

HERE = str(Path(__file__).resolve().parent)


# ---------------------------------------------------------------------------
# module-level workers (required for pickling in process/pool methods)
# ---------------------------------------------------------------------------
def inc(x: int) -> int:
    return x + 1


def add(a: int, b: int) -> int:
    return a + b


def boom(x: int) -> int:
    raise ValueError("kaboom")


def div10(x: int) -> int:
    return 10 // x


def minus_one(x: int) -> int:
    return x - 1


minus_one_task = mm.mpf_task(minus_one)  # bare decorator form

def slow_half_second() -> int:
    time.sleep(0.5)
    return 42


@mm.mpf_task(method="thread", workers=2)
def square(x: int) -> int:
    return x * x


@mm.mpf_task(method="imap")
def cube(x: int) -> int:
    return x**3


@mm.mpf_task(method="process")
def times_ten(x: int) -> int:
    return x * 10


# ===========================================================================
# constants
# ===========================================================================
class TestConstants:
    def test_tables_exist_and_sane(self):
        assert mm.SHEBANG_MAP["python"] == ".py"
        assert mm.SHEBANG_MAP["bash"] == ".sh"
        assert ".py" in mm.TEXT_EXT
        assert ".png" in mm.BINARY_EXT
        assert ".png" not in mm.TEXT_EXT
        assert ".md" not in mm.BINARY_EXT
        assert "dockerfile" in mm.TEXT_FILENAMES
        assert ".jpg" in mm.IMAGE_EXT
        assert mm.PKG_MAPPING["PIL"] == "Pillow"
        assert mm.PKG_MAPPING["cv2"] == "opencv_python"
        assert mm.MIME2EXT["application/json"] == [".json"]
        assert mm.MIME2EXT["application/gzip"][0] == ".gz"
        assert ".ttf" in mm.FONT_EXT
        assert "os" in mm.STDLIB
        assert "import" in mm.PY_KEYWORDS
        assert "print" in mm.BUILTIN_NAMES

    def test_tunable_constants(self):
        assert mm.CHUNK_SIZE == 32768
        assert mm.THRESHOLD == 2_097_152
        assert mm.MAX_WORKERS == 4
        assert mm.SDCARD == "/sdcard"
        assert mm.EMULATED == "/storage/emulated/0"
        assert mm.SKIP_DIRS >= {".git", "__pycache__"}

    def test_ansi_codes(self):
        assert mm.BOLD == "\x1b[1m"
        assert mm.RED == "\x1b[31m"
        assert mm.RESET == "\x1b[0m"

    def test_binary_signatures_sorted(self):
        sigs = mm.BINARY_SIGNATURES
        assert sigs == tuple(sorted(sigs, key=len, reverse=True))
        assert b"\x89PNG\r\n\x1a\n" in sigs
        assert b"\x7fELF" in sigs
        assert b"MZ" in sigs


# ===========================================================================
# lazy imports / module __getattr__
# ===========================================================================
LEAN_CODE = """
import sys
import dh

# Modules dh must NOT import eagerly.  (urllib.parse and ast are
# intentionally absent from this list: the stdlib pathlib pulls in
# urllib.parse, and dataclasses imports ast on Python 3.12+ -- both of
# those stay eager by design because the module needs them at import time.)
heavy = [
    "rich", "rich.console", "rich.color", "rich.style", "rich.text",
    "shutil", "tempfile", "multiprocessing", "concurrent.futures",
    "subprocess", "importlib.metadata", "csv", "json", "pickle",
    "random", "hashlib", "secrets", "bz2", "lzma", "gzip", "colorsys",
]
leaked = [m for m in heavy if m in sys.modules]
assert not leaked, f"import dh leaked: {leaked}"
"""


class TestLazyImports:
    def test_import_stays_lean(self):
        proc = subprocess.run(
            [sys.executable, "-c", LEAN_CODE], cwd=HERE, capture_output=True, text=True
        )
        assert proc.returncode == 0, proc.stderr

    def test_json_proxy_works_and_swaps(self):
        assert mm.json.dumps({"a": [1, 2]}) == real_json.dumps({"a": [1, 2]})
        assert mm.json is real_json  # swapped to the real module after use

    def test_pickle_proxy(self):
        assert mm.pickle.loads(mm.pickle.dumps([1, 2, 3])) == [1, 2, 3]
        assert mm.pickle is real_pickle

    def test_csv_proxy(self):
        import csv as real_csv

        buf = io.StringIO()
        mm.csv.writer(buf).writerows([(1, "x")])
        assert buf.getvalue() == "1,x\r\n"
        assert mm.csv is real_csv

    def test_rich_reexports_are_lazy(self):
        proc = subprocess.run(
            [sys.executable, "-c", (
                "import sys, dh\n"
                "assert 'rich' not in sys.modules\n"
                "assert dh.Console.__module__ == 'rich.console'\n"
                "assert dh.Color.__module__ == 'rich.color'\n"
                "assert dh.Style.__module__ == 'rich.style'\n"
                "assert dh.Text.__module__ == 'rich.text'\n"
                "assert 'rich' in sys.modules\n"
                "from dh import Console as C2\n"
                "assert C2 is dh.Console\n"
            )],
            cwd=HERE, capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stderr

    def test_metadata_reexport(self):
        proc = subprocess.run(
            [sys.executable, "-c", (
                "import dh, importlib.metadata as md\n"
                "assert dh.metadata is md\n"
            )],
            cwd=HERE, capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stderr

    def test_unknown_attribute_raises(self):
        with pytest.raises(AttributeError, match="has no attribute"):
            mm.definitely_not_an_attribute  # noqa: B018

    def test_decorating_does_not_import_multiprocessing(self):
        proc = subprocess.run(
            [sys.executable, "-c", (
                "import sys, dh\n"
                "@dh.mpf_task(method='imap')\n"
                "def f(x):\n"
                "    return x\n"
                "assert 'multiprocessing' not in sys.modules\n"
                "assert [o.value for o in f.map([1, 2])] == [1, 2]\n"
            )],
            cwd=HERE, capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stderr


# ===========================================================================
# utils
# ===========================================================================
class TestUtils:
    def test_split_name_and_suffix(self):
        assert mm.split_name("file.tar.gz") == ("file", ".tar.gz")
        assert mm.split_name("noext") == ("noext", "")
        assert mm.suffix("archive.tar.gz") == ".gz"
        assert mm.suffix("noext") == ""
        assert mm.suffix(".dotfile") == ""

    def test_normalize(self):
        assert mm.normalize_name("My_Module.py") == "my-module-py"
        assert mm.normalize_filename('a<b>:"c|d?e*f') == "a_b___c_d_e_f"
        assert mm.normalize_path("/storage/emulated/0/foo") == Path("/sdcard/foo")

    def test_fsz(self):
        assert mm.fsz(0) == "0 B"
        assert mm.fsz(1536) == " 1.50 KB"
        assert mm.fsz(-1536) == "- 1.50 KB"
        assert mm.fsz(1024**2, rounded=True) == "1 M"
        assert mm.fsz(1024**3) == " 1.00 GB"
        with pytest.raises(ValueError):
            mm.fsz(None)

    def test_format_time(self):
        assert mm.format_time(0) == "0s"
        assert mm.format_time(0.0005) == "500µs"
        assert mm.format_time(0.5) == "500.00ms"
        assert mm.format_time(30) == "30s"
        assert mm.format_time(65) == "1m, 5s"
        assert mm.format_time(3600) == "1h"
        assert mm.format_time(90000) == "1d, 1h"
        assert mm.format_time(3000000) == "1.16 months"

    def test_contains_asian(self):
        assert mm.contains_asian("hello 你好")
        assert mm.contains_asian("привет")
        assert mm.contains_asian("안녕")
        assert not mm.contains_asian("plain ascii")

    def test_clean_terminal_transcript(self):
        assert mm.clean_terminal_transcript("\x1b[31mred\x1b[0m") == "red\n"
        # two backspace pairs each erase one char: 'line' + 2xBS -> 'li' + 'new'
        assert mm.clean_terminal_transcript("line\x08\x08new\r\n") == "linew\n"
        assert mm.clean_terminal_transcript("a\rb\rc\n") == "c\n"
        assert mm.clean_terminal_transcript("\x00ctrl\n\n\n\nx\n") == "ctrl\n\nx\n"

    def test_remove_blank_lines(self):
        assert mm.remove_blank_lines("a\n\n\nb\n") == "a\n\nb\n"
        assert mm.remove_blank_lines("x\n\n\n\ny") == "x\n\ny"

    def test_reverse_dict(self):
        assert mm.reverse_dict({"a": 1, "b": 2}) == {1: "a", 2: "b"}
        assert mm.reverse_dict({"a": 1, "b": 1}) == {1: ["a", "b"]}

    def test_is_valid_url(self):
        assert mm.is_valid_url("https://example.com")
        assert mm.is_valid_url("http://ab.cd")
        assert not mm.is_valid_url("ftp://example.com")
        assert not mm.is_valid_url("https://x")
        assert not mm.is_valid_url("https://www.ab")
        assert not mm.is_valid_url(None)
        assert not mm.is_valid_url("")

    def test_is_within(self):
        assert mm.is_within("/a/b/c", "/a")
        assert not mm.is_within("/x/c", "/a")

    def test_get_random_filename(self, tmp_path):
        p = mm.get_random_filename(length=8, ext="txt", prefix="pre_", suffix="_suf")
        assert p.name.startswith("pre_") and p.name.endswith("_suf.txt")
        assert len(p.stem) == len("pre_") + 8 + len("_suf")
        taken = mm.get_random_filename(length=2, alphabet="ab", unique_against=set())
        assert taken.name[:2] in {"aa", "ab", "ba", "bb"}
        with pytest.raises(RuntimeError):
            # 'aa' with alphabet 'a' can never be unique
            mm.get_random_filename(length=2, alphabet="a", unique_against={"aa"}, max_attempts=3)
        with pytest.raises(ValueError):
            mm.get_random_filename(max_attempts=0)
        with pytest.raises(ValueError):
            mm.get_random_filename(alphabet="")
        with pytest.raises(ValueError):
            mm.get_random_filename(prefix="bad/dir")

    def test_iter_lines_and_read_lines(self, tmp_path):
        f = tmp_path / "lines.txt"
        f.write_bytes(b"\xef\xbb\xbffirst\nsecond\n")
        assert list(mm.iter_lines(f)) == ["first\n", "second\n"]
        assert list(mm.iter_lines(f, keep_ends=False)) == ["first", "second"]
        assert mm.read_lines(f, ke=False) == ["first", "second"]
        assert mm.read_lines(tmp_path / "missing.txt") == []
        assert mm._finish_lines("a\nb\n", True) == ["a\n", "b\n"]
        assert mm._finish_lines("a\nb\n\n", True) == ["a\n", "b\n", "\n"]
        assert mm._finish_lines("a\nb\n", False) == ["a", "b", ""]

    def test_append_text_and_write(self, tmp_path):
        f = tmp_path / "app.txt"
        assert mm.append_text(f, "one") is True
        assert mm.append_text(f, "two") is True
        assert f.read_text() == "one\ntwo"
        assert mm.append_text(tmp_path, "nope") is False  # dir
        w = tmp_path / "sub" / "w.txt"
        assert mm.write_text_file(w, "data") is True
        assert mm.write_text_file(w, "other") is False  # exists, no overwrite
        assert mm.write_text_file(w, "other", overwrite=True) is True
        assert w.read_text() == "other"
        assert mm.write_text_file(w, 123) is False  # not a str

    def test_unique_path_and_clean_fname(self, tmp_path):
        f = tmp_path / "name.txt"
        f.write_text("x")
        u = mm.unique_path(f)
        assert u.name == "name_1.txt"
        assert mm.clean_fname(Path("name_12.txt")).name == "name.txt"
        assert mm.unique_path(tmp_path / "missing.txt").name == "missing.txt"

    def test_get_files_family(self, tmp_path):
        (tmp_path / "x.py").write_text("print(1)\n")
        (tmp_path / "notes.md").write_text("# hi\n")
        (tmp_path / "img.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 40)
        (tmp_path / "noext").write_text("#!/usr/bin/env python3\nprint(2)\n")
        (tmp_path / ".git").mkdir()
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "deep.txt").write_text("deep\n")

        names = lambda paths: sorted(p.name for p in paths)  # noqa: E731
        assert names(mm.get_files(tmp_path)) == ["deep.txt", "img.png", "noext", "notes.md", "x.py"]
        assert names(mm.get_pyfiles(tmp_path)) == ["noext", "x.py"]
        assert names(mm.get_files(tmp_path, ext=["md"])) == ["notes.md"]
        assert names(mm.get_files(tmp_path, nobinary=True)) == ["deep.txt", "noext", "notes.md", "x.py"]
        assert names(mm.walk_files(tmp_path, [".txt"])) == ["deep.txt"]
        assert names(mm.walker(tmp_path, exts=["txt"])) == ["deep.txt"]
        assert names(mm.walkfiles(tmp_path)) == ["deep.txt", "img.png", "noext", "notes.md", "x.py"]
        # get_dirs includes the root directory itself (iter_entries yields it first)
        assert names(mm.get_dirs(tmp_path)) == ["sub", tmp_path.name]
        assert mm.walk_paths(str(tmp_path / "*.md")) != []
        assert names(mm.walk_paths([tmp_path])) == ["deep.txt", "img.png", "noext", "notes.md", "x.py"]

    def test_should_skip_and_git(self, tmp_path):
        (tmp_path / ".git").mkdir()
        assert mm.should_skip(tmp_path / ".git" / "config") is True
        assert mm.should_skip(tmp_path / "plain.txt") is False
        assert mm.is_git_repo(tmp_path) is True
        assert mm.is_git_repo(tmp_path / "sub_ne") is False

    def test_gsz(self, tmp_path):
        f = tmp_path / "f.bin"
        f.write_bytes(b"\x00" * 100)
        assert mm.gsz(f) == 100
        assert mm.gsz(tmp_path) == 100
        assert mm.gsz(tmp_path / "missing") == 0

    def test_get_file_age(self, tmp_path):
        f = tmp_path / "f.txt"
        f.write_text("x")
        age = mm.get_file_age(f)
        assert isinstance(age, float) and age >= 0
        assert "sec" in mm.get_file_age(f, str_mode=True)
        assert mm.get_file_age(tmp_path / "missing") == 0.0
        assert mm.get_file_age(tmp_path / "missing", True) == "0 sec"
        assert mm.get_file_age(tmp_path) == -1.0  # a directory is not a regular file
        assert mm.get_file_age(tmp_path, True) == "0 sec"

    def test_get_sha256(self, tmp_path):
        f = tmp_path / "data.bin"
        f.write_bytes(b"abc")
        assert mm.get_sha256(f) == (
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        )

    def test_is_image(self, tmp_path):
        png = tmp_path / "p.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n")
        assert mm.is_image(png) is True
        assert mm.is_image(tmp_path / "p.md") is False

    def test_is_python_file(self, tmp_path):
        good = tmp_path / "good.py"
        good.write_text("print('hi')\n")
        assert mm.is_python_file(good) is True
        # NOTE: a .py file is trusted by extension (same as the original);
        # content is only inspected for files without a known suffix.
        shebang = tmp_path / "noext"
        shebang.write_text("#!/usr/bin/env python3\nprint(2)\n")
        assert mm.is_python_file(shebang) is True
        nobin = tmp_path / "nobin"
        nobin.write_bytes(bytes(range(256)))
        assert mm.is_python_file(nobin) is False
        assert mm.is_python_file(tmp_path / "no_such.py") is False
        assert mm.is_python_file(nobin) is False
        empty = tmp_path / "empty.py"
        empty.write_text("")
        assert mm.is_python_file(empty) is False  # zero size

    def test_is_text_file(self, tmp_path):
        txt = tmp_path / "x.txt"
        txt.write_text("hello")
        assert mm.is_text_file(txt) is True
        bin_ext = tmp_path / "x.zip"
        bin_ext.write_bytes(b"PK\x03\x04")
        assert mm.is_text_file(bin_ext) is False
        unknown = tmp_path / "x.unknownext"
        unknown.write_text("plain words, definitely text, quite long enough here")
        assert mm.is_text_file(unknown) is True  # uses _check_binary_chunk now
        with pytest.raises(FileNotFoundError):
            mm.is_text_file(tmp_path / "missing.abc")
        with pytest.raises(ValueError):
            mm.is_text_file(tmp_path)

    def test_require_dir(self, tmp_path):
        mm.require_dir(tmp_path)
        with pytest.raises(FileNotFoundError):
            mm.require_dir(tmp_path / "missing")
        f = tmp_path / "f.txt"
        f.write_text("x")
        with pytest.raises(NotADirectoryError):
            mm.require_dir(f)

    def test_installed_packages(self):
        pkgs = mm.get_installed_pkgs()
        assert "pytest" in pkgs
        assert "rich" in pkgs
        packages = mm.get_installed_packages()
        assert packages.get("rich")
        assert packages == dict(sorted(packages.items()))

    def test_copy_paste(self, monkeypatch):
        seen = {}

        def ok_runcmd(cmd, show_output=True, timeout=None, stdin=None, cwd=None, env=None):
            seen["cmd"] = cmd
            seen["stdin"] = stdin
            return (0, "copied\n", "")

        monkeypatch.setattr(mm, "runcmd", ok_runcmd)
        assert mm.copy("hello") is True
        assert seen["cmd"] == ["termux-clipboard-set"]
        assert seen["stdin"] == "hello"
        assert mm.paste() == "copied\n"
        assert seen["cmd"] == ["termux-clipboard-get"]

        monkeypatch.setattr(
            mm, "runcmd", lambda *a, **k: (127, "", "Command not found")
        )
        assert mm.copy("hello") is False
        assert mm.paste() == ""
        assert mm.copy(None) is False


class TestRunCmd:
    def test_basic_and_output_captured(self):
        code, out, err = mm.runcmd(["echo", "hi"], show_output=False)
        assert code == 0 and out == "hi\n" and err == ""

    def test_missing_command(self):
        assert mm.runcmd(["__definitely_missing_cmd__"], show_output=False)[0] == 127

    def test_timeout(self):
        code, _, err = mm.runcmd(["sleep", "5"], show_output=False, timeout=0.2)
        assert code == 124
        assert "timed out" in err

    def test_stdin(self):
        code, out, _ = mm.runcmd(["cat"], stdin="piped", show_output=False)
        assert (code, out) == (0, "piped\n")  # transcript cleaner appends newline

    def test_env_and_cwd(self, tmp_path):
        code, out, _ = mm.runcmd(
            ["sh", "-c", "echo $VVAR; pwd"], env={"VVAR": "42"}, cwd=tmp_path, show_output=False
        )
        assert code == 0
        assert "42" in out
        assert str(tmp_path) in out

    def test_validation(self):
        with pytest.raises(TypeError):
            mm.runcmd("echo hi")  # a string is rejected on purpose
        with pytest.raises(ValueError):
            mm.runcmd([])
        with pytest.raises(ValueError):
            mm.runcmd([""])
        with pytest.raises(TypeError):
            mm.runcmd(["echo", 1])
        with pytest.raises(ValueError):
            mm.runcmd(["echo"], timeout=-1)
        with pytest.raises(TypeError):
            mm.runcmd(["echo"], stdin=1.5)
        with pytest.raises(TypeError):
            mm.runcmd(["echo"], env={1: "x"})

    def test_exepath(self, monkeypatch):
        monkeypatch.setenv("PATH", f"/usr/bin{os.pathsep}/bin")
        p = mm._exepath("sh")
        assert p is not None and p.name == "sh"
        assert mm._exepath("__no_such_binary_zz__") is None


# ===========================================================================
# atomicio (kept as-is; tested through the public API)
# ===========================================================================
class TestAtomicIO:
    def test_text_bytes_json_roundtrip(self, tmp_path):
        j = tmp_path / "a.json"
        assert mm.atomic_write(j, {"z": 1, "a": [True, None]}) is True
        assert mm.atomic_read(j, format="json") == {"a": [True, None], "z": 1}
        mm.atomic_write_text(tmp_path / "a.txt", "line")
        assert mm.atomic_read(tmp_path / "a.txt", format="text") == "line\n"
        mm.atomic_write_bytes(tmp_path / "a.bin", b"\x00\x01")
        assert mm.atomic_read(tmp_path / "a.bin") == b"\x00\x01"

    def test_defaults_autodetect(self, tmp_path):
        p = tmp_path / "auto.txt"
        assert mm.atomic_write(p, "raw text") is True
        assert p.read_text() == "raw text"  # plain str keeps exact contents
        p2 = tmp_path / "auto.bin"
        assert mm.atomic_write(p2, b"raw-bytes") is True
        assert p2.read_bytes() == b"raw-bytes"
        p3 = tmp_path / "auto.json"
        assert mm.atomic_write(p3, {"k": 1}) is True
        assert real_json.loads(p3.read_text()) == {"k": 1}

    def test_skip_unchanged(self, tmp_path):
        p = tmp_path / "s.txt"
        mm.atomic_write_text(p, "same")
        assert mm.atomic_write_text(p, "same", skip_unchanged=True) is None
        assert mm.atomic_write_text(p, "different", skip_unchanged=True) is True

    def test_pickle_csv_roundtrip(self, tmp_path):
        p = tmp_path / "p.pkl"
        mm.atomic_write_pickle(p, {"n": [1, 2]})
        assert mm.atomic_read(p, format="pickle") == {"n": [1, 2]}
        c = tmp_path / "c.csv"
        mm.atomic_write_csv(c, [(1, "x"), (2, "y")])
        assert mm.atomic_read(c, format="csv") == [["1", "x"], ["2", "y"]]

    def test_yaml_toml_msgpack_optional(self, tmp_path):
        yaml = pytest.importorskip("yaml")
        y = tmp_path / "y.yaml"
        mm.atomic_write_yaml(y, {"a": 1})
        assert yaml.safe_load(y.read_text()) == {"a": 1}
        tomli_w = pytest.importorskip("tomli_w")
        t = tmp_path / "t.toml"
        mm.atomic_write_toml(t, {"a": 1})
        import tomllib

        assert tomllib.loads(t.read_text()) == {"a": 1}
        msgpack = pytest.importorskip("msgpack")
        m = tmp_path / "m.msgpack"
        mm.atomic_write(m, {"k": 1}, format="msgpack")
        assert msgpack.unpackb(m.read_bytes(), raw=False) == {"k": 1}

    def test_serializer_and_deserializer(self, tmp_path):
        p = tmp_path / "s.bin"
        mm.atomic_write(p, "data", serializer=lambda s: s.encode() + b"!")
        assert p.read_bytes() == b"data!"
        assert mm.atomic_read(p, deserializer=lambda b: b.decode().upper()) == "DATA!"

    def test_wrong_type_raises(self, tmp_path):
        # a serializer must return bytes-like output
        with pytest.raises(TypeError):
            mm.atomic_write(tmp_path / "x", "data", serializer=lambda s: "not-bytes")
        # format='text' insists on str
        with pytest.raises(TypeError):
            mm.atomic_write(tmp_path / "x", 42, format="text")
        with pytest.raises(ValueError):
            mm.atomic_write(tmp_path / "x", "oops", format="bogus")

    def test_mkdir_and_raise_on_error(self, tmp_path):
        deep = tmp_path / "a" / "b" / "c.json"
        assert mm.atomic_write(deep, {"ok": True}) is True
        with pytest.raises(OSError):
            mm.atomic_write(Path("/proc/definitely/not/writable.json"), "x", raise_on_error=True, fallback=False)

    def test_no_leftover_tmp_files(self, tmp_path):
        target = tmp_path / "clean.txt"
        mm.atomic_write_text(target, "data")
        leftovers = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
        assert leftovers == []


# ===========================================================================
# cprint (rich-based colors)
# ===========================================================================
class TestCprint:
    @pytest.fixture(autouse=True)
    def _no_color_env(self, monkeypatch):
        monkeypatch.delenv("NO_COLOR", raising=False)

    def test_colored_exact_ansi(self):
        got = mm.colored("hello", color="red", bold=True, no_color=False)
        assert got == "\x1b[1;31mhello\x1b[0m"

    def test_colored_no_color_passthrough(self, monkeypatch):
        monkeypatch.setenv("NO_COLOR", "1")
        assert mm.colored("hello", color="red") == "hello"

    def test_colored_explicit_no_color(self):
        assert mm.colored("hello", color="red", no_color=True) == "hello"

    def test_cstr(self):
        got = mm.cstr("a", "b", color="blue")
        assert got.startswith("\x1b[") and "a b" in got and got.endswith("\x1b[0m")

    def test_cprint_to_buffer(self):
        buf = io.StringIO()
        mm.cprint("hi there", color="green", end="", file=buf, force_terminal=True)
        assert "hi there" in buf.getvalue()

    def test_cprint_legacy_compat(self):
        buf = io.StringIO()
        mm.cprint_compat("hi", "red", end="", file=buf, force_terminal=True)
        assert "hi" in buf.getvalue()
        buf2 = io.StringIO()
        mm.cprint_compat("hi", "red", "on_blue", end="", file=buf2, force_terminal=True)
        assert "hi" in buf2.getvalue()

    def test_color_spec_variants(self):
        for spec in ("red", "bright_green", (255, 0, 0), 42, "rgb(1,2,3)", "cube(5,0,0)",
                     "gray(10)", "ansi(100)", "grey", "light_red"):
            assert mm._resolve_color(spec) is not None
        assert mm._resolve_color(mm.Ansi.RED) == mm._resolve_color(1)
        assert mm._resolve_color(mm.Cube.BLUE) == mm._resolve_color(int(mm.Cube.BLUE))

    def test_color_spec_errors(self):
        with pytest.raises(ValueError):
            mm._resolve_color("not-a-real-color-xyz")
        with pytest.raises(ValueError):
            mm._resolve_color((1, 2))  # bad tuple arity
        with pytest.raises(ValueError):
            mm._resolve_color(256)
        with pytest.raises(TypeError):
            mm._resolve_color(3.5)

    def test_ansi_conversions(self):
        assert mm.ansi_to_rgb(0) == (0, 0, 0)
        assert mm.ansi_to_rgb(196) == (255, 0, 0)
        assert mm.ansi_to_rgb(232) == (8, 8, 8)
        assert 16 <= mm.rgb_to_ansi256(0, 0, 0) <= 231
        assert 16 <= mm.rgb_to_ansi256(255, 255, 255) <= 255
        assert 232 <= mm.rgb_to_ansi256(128, 128, 128) <= 255  # grey ramp
        with pytest.raises(ValueError):
            mm.ansi_to_rgb(256)
        with pytest.raises(ValueError):
            mm.rgb_to_ansi256(-1, 0, 0)

    def test_cube_gray_helpers(self):
        assert mm.cube(5, 0, 0) == 196
        assert mm.gray(0) == 232
        assert mm.gray(23) == 255
        with pytest.raises(ValueError):
            mm.cube(6, 0, 0)
        with pytest.raises(ValueError):
            mm.gray(24)

    def test_blend_and_lerp(self):
        assert mm.lerp(0, 10, 0.5) == 5
        blended = mm.blend((0, 0, 0), (255, 255, 255), 0.5)
        assert blended.startswith("#") and len(blended) == 7

    def test_rainbow_fixed_palette(self, monkeypatch, capsys):
        monkeypatch.setenv("PALETTE_NUM", "0")
        mm.rainbow("hello")
        out = capsys.readouterr().out
        assert out.strip() != ""

    def test_type_writer(self, capsys):
        mm.type_writer("abc", speed=0)
        out = capsys.readouterr().out
        assert "abc" in out


# ===========================================================================
# isbinary
# ===========================================================================
class TestIsBinary:
    def test_known_signatures(self):
        assert mm.is_binary_string(b"\x89PNG\r\n\x1a\n" + b"x" * 30)
        assert mm.is_binary_string(b"\x7fELF" + b"\x02" * 40)
        assert mm.is_binary_string(b"MZ\x90\x00" + b"\x00" * 60)
        assert mm.is_binary_string(b"PK\x03\x04" + b"junkjunkjunkjunk")

    def test_plain_text(self):
        assert not mm.is_binary_string(b"just plain text\nwith lines\nnothing fancy\n")
        assert not mm.is_binary_string(b"def main():\n    return 0\n" * 3)
        assert not mm.is_binary_string(b"")

    def test_has_binary_extension(self):
        assert mm.has_binary_extension("movie.mp4")
        assert mm.has_binary_extension("arch.tar.gz")
        assert mm.has_binary_extension(b"film.mp4")
        assert mm.has_binary_extension("/deep/path/file.zip")
        assert not mm.has_binary_extension("notes.md")
        assert not mm.has_binary_extension("noext")
        assert not mm.has_binary_extension("script.py")

    def test_is_binary_files(self, tmp_path):
        png = tmp_path / "img.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"d" * 50)
        txt = tmp_path / "note.txt"
        txt.write_text("words " * 20)
        unknown_bin = tmp_path / "noextbin"
        unknown_bin.write_bytes(bytes(range(256)))
        assert mm.is_binary(png) is True
        assert mm.is_binary(txt) is False
        assert mm.is_binary(unknown_bin) is True

    def test_is_binary_extension_gate(self, tmp_path):
        # a text file that merely carries a binary extension
        fake = tmp_path / "fake.png"
        fake.write_text("this is really just text, not an image at all, promise")
        assert mm.is_binary(fake) is True  # extension shortcut
        assert mm.is_binary(fake, check_extensions=False) is False  # content says text

    def test_get_starting_chunk(self, tmp_path):
        f = tmp_path / "d.bin"
        f.write_bytes(b"0123456789abcdef")
        assert mm.get_starting_chunk(f, 8) == b"01234567"

    def test_cache_and_clear(self, tmp_path):
        f = tmp_path / "c.txt"
        f.write_text("cached content " * 10)
        assert mm.is_binary(f) is False
        f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 30)
        mm._clear_cache()
        assert mm.is_binary(f) is True

    def test_check_binary_chunk_alias(self):
        assert mm._check_binary_chunk(b"plain text here") is False
        assert mm._check_binary_chunk(b"\x7fELF" + b"\x02" * 40) is True
        assert mm._check_binary_chunk(b"MZ\x90\x00" + b"\x00" * 60) is True


# ===========================================================================
# mpf parallel runner
# ===========================================================================
class TestMpf:
    def test_thread(self):
        assert mm.values(mm.mpf(inc, [1, 2, 3], method="thread")) == [2, 3, 4]

    def test_executor_process(self):
        assert mm.values(mm.mpf(inc, [1, 2, 3], method="process")) == [2, 3, 4]

    @pytest.mark.parametrize("method", ["imap", "imap_unordered", "map", "map_async", "apply_async"])
    def test_pool_methods(self, method):
        assert mm.values(mm.mpf(inc, [1, 2, 3], method=method)) == [2, 3, 4]

    @pytest.mark.parametrize("method", ["starmap", "starmap_async"])
    def test_star_methods(self, method):
        assert mm.values(mm.mpf(add, [(1, 2), (3, 4)], method=method)) == [3, 7]

    def test_joblib(self):
        pytest.importorskip("joblib")
        assert mm.values(mm.mpf(inc, [1, 2, 3], method="joblib")) == [2, 3, 4]

    def test_result_ordering(self):
        res = mm.mpf(inc, [10, 20, 30], method="imap_unordered")
        assert [o.item for o in res] == [10, 20, 30]
        assert [o.value for o in res] == [11, 21, 31]
        assert [o.index for o in res] == [0, 1, 2]

    def test_empty_and_generator_inputs(self):
        assert mm.mpf(inc, [], method="imap") == []
        assert mm.values(mm.mpf(inc, (i for i in range(3)), method="thread")) == [1, 2, 3]

    def test_error_collection(self):
        res = mm.mpf(div10, [1, 0, 2], method="thread")
        assert mm.values(res) == [10, 5]  # 10//1 and 10//2; 10//0 fails
        fails = mm.failures(res)
        assert len(fails) == 1
        assert fails[0].item == 0
        assert "ZeroDivision" in fails[0].error
        assert fails[0].traceback

    def test_error_values_when_raising(self):
        with pytest.raises(mm.TaskError) as excinfo:
            mm.mpf(boom, [1, 2], method="thread", on_error="raise")
        assert "kaboom" in str(excinfo.value)
        assert excinfo.value.outcome.item in (1, 2)  # thread order is not deterministic

    def test_progress_backends(self):
        for prog in ("tqdm", "rich"):
            assert mm.values(mm.mpf(inc, [1, 2], method="thread", progress=prog)) == [2, 3]

    def test_progress_missing_backend_falls_back(self, monkeypatch):
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name in ("tqdm", "rich.progress"):
                raise ImportError(name)
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        assert mm.values(mm.mpf(inc, [1, 2], method="thread", progress="tqdm")) == [2, 3]

    def test_lambda_not_picklable_for_pool(self):
        with pytest.raises(TypeError, match="pickled"):
            mm.mpf(lambda x: x, [1], method="imap")

    def test_validation(self):
        with pytest.raises(ValueError):
            mm.mpf(inc, [1], method="no-such-method")
        with pytest.raises(ValueError):
            mm.mpf(inc, [1], on_error="explode")
        with pytest.raises(ValueError):
            mm.mpf(inc, [1], progress="spinner")
        with pytest.raises(ValueError):
            mm.mpf(inc, [1], workers=0)
        with pytest.raises(ValueError):
            mm.mpf(inc, [1], maxtasksperchild=0)
        with pytest.raises(TypeError):
            mm.mpf(add, [1, 2], method="starmap")  # items must be tuples

    def test_method_parse(self):
        assert mm.Method.parse("thread") is mm.Method.THREAD
        assert mm.Method.parse("THREAD") is mm.Method.THREAD
        assert mm.Method.parse("imap-unordered") is mm.Method.IMAP_UNORDERED
        assert mm.Method.parse("cf.ThreadPoolExecutor") is mm.Method.THREAD
        assert mm.Method.parse("concurrent.futures.thread_pool_executor") is mm.Method.THREAD
        with pytest.raises(ValueError, match="choose from"):
            mm.Method.parse("bogus")

    def test_values_failures_helpers(self):
        outcomes = [mm.Outcome(0, "a", value=1), mm.Outcome(1, "b", error="x")]
        assert mm.values(outcomes) == [1]
        assert [o.item for o in mm.failures(outcomes)] == ["b"]
        assert outcomes[0].ok is True and outcomes[1].ok is False

    def test_outcome_frozen(self):
        o = mm.Outcome(0, "a", value=1)
        with pytest.raises(Exception):  # FrozenInstanceError subclasses AttributeError
            o.value = 2  # type: ignore[misc]


# ===========================================================================
# mpf_task decorator
# ===========================================================================
class TestMpfTaskDecorator:
    def test_map_parallel(self):
        assert mm.values(square.map([1, 2, 3, 4])) == [1, 4, 9, 16]

    def test_map_overrides(self):
        assert mm.values(square.map([1, 2, 3], workers=1, ordered=True)) == [1, 4, 9]

    def test_pool_method_decorator(self):
        assert mm.values(cube.map([1, 2, 3])) == [1, 8, 27]

    def test_background_call_handle(self):
        handle = square(21)
        assert isinstance(handle, mm.TaskHandle)
        assert handle.result() == 441
        assert handle.done() is True
        assert handle.outcome.ok is True

    def test_submit_alias(self):
        assert square.submit(5).result() == 25

    def test_fn_direct_call(self):
        assert square.fn(7) == 49
        assert square.fn is square._func

    def test_wraps_metadata(self):
        assert square.__name__ == "square"
        assert cube.__name__ == "cube"

    def test_background_failure_raises_task_error(self):
        @mm.mpf_task(method="thread")
        def bad(x):
            raise RuntimeError("bg boom")

        with pytest.raises(mm.TaskError, match="bg boom"):
            bad(1).result()

    def test_handle_timeout(self):
        runner = mm.mpf_task(slow_half_second, method="thread")
        with pytest.raises(TimeoutError):
            runner().result(0.05)
        mm.join_tasks()

    def test_process_isolated_single_call(self):
        handle = times_ten(9)
        assert handle.result() == 90

    def test_bare_decorator_form(self):
        # bare form (no parentheses), module-level so it stays picklable
        assert mm.values(minus_one_task.map([3, 4])) == [2, 3]
        assert minus_one_task(10).result() == 9

    def test_decorator_option_validation(self):
        with pytest.raises(ValueError):
            mm.mpf_task(workers=0)(inc)  # options validated at decoration
        with pytest.raises(ValueError):
            mm.mpf_task(max_in_flight=0)(inc)

    def test_runner_is_picklable_when_module_level(self):
        import pickle

        clone = pickle.loads(pickle.dumps(square._target()))
        assert clone(3) == 9

    def test_active_and_join_tasks(self):
        runner = mm.mpf_task(slow_half_second, method="thread")
        runner()
        assert len(mm.active_tasks()) >= 1
        mm.join_tasks()
        assert mm.active_tasks() == []


# ===========================================================================
# logging / debug mode
# ===========================================================================
@pytest.fixture()
def clean_logger_state():
    """Keep the module logger/gate pristine across logging tests."""
    before_handlers = list(mm.LOG.handlers)
    before_level = mm.LOG.level
    before_gate = mm._DebugGate.enabled
    yield mm
    mm._DebugGate.enabled = before_gate
    mm.LOG.setLevel(before_level)
    for h in list(mm.LOG.handlers):
        if h not in before_handlers:
            mm.LOG.removeHandler(h)


class TestLogging:
    def test_module_logger_setup(self):
        assert mm.LOG.name == "dh"
        assert any(isinstance(h, logging.NullHandler) for h in mm.LOG.handlers)

    def test_silent_by_default(self, monkeypatch, capsys, clean_logger_state):
        monkeypatch.setattr(logging.getLogger(), "handlers", [])
        monkeypatch.setattr(mm._DebugGate, "enabled", False)
        mm.LOG.error("should be swallowed")
        assert capsys.readouterr().err == ""

    def test_enable_debug(self, monkeypatch, clean_logger_state):
        monkeypatch.setattr(logging.getLogger(), "handlers", [])
        buf = io.StringIO()
        mm.enable_debug(buf)
        mm.LOG.debug("visible now")
        assert "visible now" in buf.getvalue()
        assert mm.LOG.level == logging.DEBUG
        assert mm._DebugGate.enabled is True

    def test_managed_logging_restores(self, clean_logger_state):
        gate_before = mm._DebugGate.enabled
        level_before = mm.LOG.level
        with mm._managed_logging(True):
            assert mm._DebugGate.enabled is True
            assert mm.LOG.level == logging.DEBUG
        assert mm._DebugGate.enabled is gate_before
        assert mm.LOG.level == level_before
        with mm._managed_logging(False):
            assert mm._DebugGate.enabled is gate_before

    def test_mpf_failure_logs_error(self, caplog, clean_logger_state):
        with caplog.at_level(logging.DEBUG, logger="dh"):
            mm.mpf(boom, [1, 2], method="thread")
        assert any("kaboom" in r.message for r in caplog.records if r.levelno == logging.ERROR)
        assert any(r.levelno == logging.DEBUG for r in caplog.records)  # tracebacks

    def test_read_lines_warns(self, caplog, clean_logger_state):
        with caplog.at_level(logging.WARNING, logger="dh"):
            assert mm.read_lines("/definitely/not/here.txt") == []
        assert any("Failed to read" in r.message for r in caplog.records)

    def test_lazy_import_errors_are_debug_logged(self, tmp_path, caplog, clean_logger_state):
        with caplog.at_level(logging.DEBUG, logger="dh"):
            mm.append_text(tmp_path / "no-dir-xyz" / "f.txt", "x") is False
        assert any("append_text" in r.message for r in caplog.records)


# ===========================================================================
# simple logger (kept for backwards compatibility)
# ===========================================================================
class TestSimpleLogger:
    def test_thresholds(self, capsys):
        log = mm._StderrLogger()
        log.debug("d")
        assert "DEBUG: d" not in capsys.readouterr().err  # below default INFO threshold
        log.error("e")
        assert "ERROR: e" in capsys.readouterr().err
        log.add(None, level="DEBUG")
        log.debug("d2")
        assert "DEBUG: d2" in capsys.readouterr().err
        log.remove()  # exists and does nothing

    def test_module_level_logger_instance(self):
        assert isinstance(mm.logger, mm._StderrLogger)


# ===========================================================================
# import cost (soft regression guard)
# ===========================================================================
class TestImportCost:
    def test_import_time(self):
        proc = subprocess.run(
            [sys.executable, "-c", "import time; t=time.perf_counter(); import dh; print((time.perf_counter()-t)*1000)"],
            cwd=HERE, capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stderr
        elapsed = float(proc.stdout.strip())
        print(f"\ndh import time: {elapsed:.0f} ms")
        assert elapsed < 5000, f"import took {elapsed:.0f} ms"
