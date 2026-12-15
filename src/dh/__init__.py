"""
import mymodule as mm

@mm.mpf_task(method="imap_unordered", workers=4)
def square(x: int) -> int:
    return x * x

outcomes = square.map([1, 2, 3])       # parallel map -> list[Outcome]
print(mm.values(outcomes))             # [1, 4, 9]

handle = square(21)                    # background single call
print(handle.result())                 # 441 (TaskHandle)

print(square.fn(5))                    # plain synchronous call -> 25

"""

from __future__ import annotations

import builtins
import codecs
import contextlib
import dataclasses
from dataclasses import dataclass
import errno
import functools
from functools import lru_cache, partial, wraps
import importlib
import io
import keyword
import logging
import math
import os
import re
import stat
import sys
import threading
import time
import traceback  # free: already imported by logging; used by the job helper
from collections import defaultdict
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from enum import IntEnum, StrEnum
from pathlib import Path
from string import ascii_letters, digits
from types import ModuleType
from typing import (
    IO,
    TYPE_CHECKING,
    Any,
    Final,
    Generic,
    Literal,
    ParamSpec,
    Protocol,
    TypeAlias,
    TypeVar,
    cast,
    overload,
)

if TYPE_CHECKING:  # rich is loaded lazily at call time; for type checkers only:
    from rich.color import Color, ColorParseError
    from rich.console import Console
    from rich.style import Style
    from rich.text import Text

# ---------------------------------------------------------------------------
# Lazy import machinery
# ---------------------------------------------------------------------------


class _LazyModule(ModuleType):
    """Placeholder module that imports the real module on first use.

    Used for stdlib modules the atomicio section references as globals
    (csv/json/pickle/tempfile) so that a plain ``import mymodule`` does not
    pay for them until a matching write/read actually happens.
    """

    def __getattr__(self, attr: str) -> Any:
        real = importlib.import_module(self.__name__)
        host = sys.modules.get(__package__ or __name__) or sys.modules.get(__name__)
        if host is not None and getattr(host, self.__name__, None) is self:
            setattr(host, self.__name__, real)  # swap proxy for the real module
        return getattr(real, attr)


def _lazy(name: str) -> ModuleType:
    """Return a lazy stand-in for ``name`` (never imports until first use)."""
    proxy = _LazyModule(name)
    proxy.__doc__ = f"Lazy loader for the '{name}' module."
    return proxy


csv = _lazy("csv")  # noqa: E401  (atomicio uses these at global scope)
json = _lazy("json")  # noqa: E401
pickle = _lazy("pickle")  # noqa: E401
tempfile = _lazy("tempfile")  # noqa: E401


# Lazy re-exports of the rich classes (and importlib.metadata) that used to
# be importable from this module.  Keeps ``from mymodule import Console`` etc.
# working while avoiding a rich import until it is actually needed.
_LAZY_EXPORTS: Final[dict[str, tuple[str, str]]] = {
    "Color": ("rich.color", "Color"),
    "ColorParseError": ("rich.color", "ColorParseError"),
    "Console": ("rich.console", "Console"),
    "Style": ("rich.style", "Style"),
    "Text": ("rich.text", "Text"),
}


def __getattr__(name: str) -> Any:
    spec = _LAZY_EXPORTS.get(name)
    if spec is not None:
        module_path, attr = spec
        try:
            module = importlib.import_module(module_path)
        except ImportError as exc:  # pragma: no cover - depends on env
            raise ImportError(f"{name!r} requires the 'rich' package") from exc
        value = getattr(module, attr)
        globals()[name] = value
        return value
    if name == "metadata":
        from importlib import metadata as _metadata

        globals()[name] = _metadata
        return _metadata
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    """Include the lazy re-exports so dir()/tab-completion see them."""
    return sorted(set(globals()) | set(_LAZY_EXPORTS) | {"metadata"})


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOG: logging.Logger = logging.getLogger(__name__)
LOG.addHandler(logging.NullHandler())  # library etiquette: no output unless configured


class _DebugGate(logging.Filter):
    """Silence module logs until debug is requested (or the app configures logging).

    Keeps the pre-single-file default quiet: errors are recorded for debug
    mode only, exactly like the old loguru ``logger.disable(__name__)``
    behaviour, while still respecting applications that set up handlers.
    """

    enabled = False

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        return self.enabled or bool(logging.root.handlers)


LOG.addFilter(_DebugGate())


def enable_debug(stream: io.IOBase | None = None) -> logging.Logger:
    """Enable DEBUG-level logging for this module (writes to *stream*).

    Without arguments this attaches a stderr handler (unless the
    application has already configured logging) and sets the module logger
    to DEBUG, which surfaces every error mymodule swallows internally.
    Returns the module logger for further tweaking.
    """
    stream = sys.stderr if stream is None else stream
    _DebugGate.enabled = True
    LOG.setLevel(logging.DEBUG)
    if not logging.root.handlers and not any(
        isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is stream for h in LOG.handlers
    ):
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(name)s %(levelname)s: %(message)s"))
        LOG.addHandler(handler)
    return LOG


# ---------------------------------------------------------------------------
# Shared type aliases / small constants
# ---------------------------------------------------------------------------
# fmt: off
T = TypeVar("T")
R = TypeVar("R")
P = ParamSpec("P")

PathLike = str | os.PathLike[str]
_RAW: tuple[Any, ...] = (bytes, bytearray, memoryview)
_ANDROID_ROOTS: tuple[str, str] = ("/sdcard", "/storage/emulated/0")
_IN_PLACE_ERRNOS = frozenset(
    {
        errno.EACCES,
        errno.EPERM,
        errno.EXDEV,
        errno.ENOTSUP,
        errno.EOPNOTSUPP,
        errno.ENOSYS,
        errno.EROFS,
    }
)
# ============================ CONSTANTS ============================
# The lookup tables below (SHEBANG_MAP .. _UTF8_INC) are copied
# verbatim from the original multi-file module.
# ==================================================================

SHEBANG_MAP: dict[str, str] = {"python": ".py", "python2": ".py", "python3": ".py", "bash": ".sh", "sh": ".sh", "zsh": ".sh", "fish": ".sh", "dash": ".sh", "ksh": ".sh", "tcsh": ".sh", "csh": ".sh", "perl": ".pl", "perl5": ".pl", "ruby": ".rb", "lua": ".lua", "tcl": ".tcl", "expect": ".exp", "awk": ".awk", "gawk": ".awk", "nawk": ".awk", "sed": ".sed", "make": ".mk", "gmake": ".mk", "node": ".js", "nodejs": ".js", "deno": ".js", "php": ".php", "php-cgi": ".php", "racket": ".rkt", "guile": ".scm", "clisp": ".lisp", "sbcl": ".lisp", "ccl": ".lisp", "octave": ".m", "Rscript": ".R", "R": ".R", "swipl": ".pl", "yap": ".pl", "ghc": ".hs", "runghc": ".hs", "erlc": ".erl", "escript": ".erl", "elixir": ".exs", "mix": ".exs", "scala": ".scala", "kotlin": ".kt", "dart": ".dart", "swift": ".swift", "crystal": ".cr", "nim": ".nim", "zig": ".zig", "v": ".v", "go": ".go", "rustc": ".rs", "cargo": ".rs", "julia": ".jl", "coffee": ".coffee", "csharp": ".cs", "dotnet": ".cs", "fsharp": ".fsx", "groovy": ".groovy", "gradle": ".gradle", "haxe": ".hx", "neko": ".neko", "valac": ".vala", "genie": ".gs", "meson": ".build", "ninja": ".ninja", "cmake": ".cmake", "qmake": ".pro", "scons": ".sconstruct", "waf": ".wscript", "autoconf": ".ac", "automake": ".am", "m4": ".m4", "bison": ".y", "yacc": ".y", "flex": ".l", "lex": ".l", "ant": ".xml", "mvn": ".xml", "sbt": ".sbt", "lein": ".clj", "boot": ".clj", "clojure": ".clj", "lisp": ".lisp", "scheme": ".scm", "chicken": ".scm", "csi": ".scm", "csc": ".scm", "bigloo": ".scm", "stklos": ".scm", "gosh": ".scm", "kawa": ".scm", "sisc": ".scm", "mit-scheme": ".scm", "tinyscheme": ".scm", "prolog": ".pl", "gprolog": ".pl", "mercury": ".m", "sqlite3": ".sql", "psql": ".sql", "mysql": ".sql", "isql": ".sql", "osql": ".sql", "tsql": ".sql", "bc": ".bc", "dc": ".dc", "factor": ".factor", "gforth": ".fs", "lush": ".lsh", "newlisp": ".lsp", "picolisp": ".lsp", "rebol": ".r", "red": ".red", "io": ".io", "self": ".self", "smalltalk": ".st", "gst": ".st", "squeak": ".st", "pharo": ".st", "cuis": ".st", "scratch": ".sb3", "pure": ".pure", "q": ".q", "k": ".k", "j": ".ijs", "apl": ".apl", "gnuapl": ".apl", "dzyn": ".dzyn", "bqn": ".bqn", "uiua": ".ua", "purescript": ".purs", "idris": ".idr", "agda": ".agda", "coq": ".v", "isabelle": ".thy", "lean": ".lean", "smt": ".smt2", "z3": ".smt2", "cvc4": ".smt2", "cvc5": ".smt2", "vampire": ".vampire", "eprover": ".eprover", "spass": ".spass", "tptp": ".tptp", "maude": ".maude", "elf": ".elf", "twelf": ".elf", "abella": ".abella", "lambda-prolog": ".lprolog", "minikanren": ".mk", "core.logic": ".clj", "datalog": ".dl", "souffle": ".dl", "clingo": ".lp", "gringo": ".lp", "dlv": ".dlv", "xsb": ".P", "eclipse": ".ecl", "sicstus": ".pl", "swi-prolog": ".pl", "yap-prolog": ".pl", "gnu-prolog": ".pl", "b-prolog": ".pl", "ciao": ".pl", "tuprolog": ".pl", "jiprolog": ".pl", "logtalk": ".lgt", "visual-prolog": ".pro", "pdc-prolog": ".pro", "amzi": ".pro", "arity": ".pro", "lpa": ".pro", "micro-prolog": ".pro", "poplog": ".pop", "pop-11": ".pop", "prolog++": ".pp", "object-prolog": ".op", "flora-2": ".flr", "er-go": ".ergo", "fril": ".fril", "godel": ".gdl", "hal": ".hal", "mozilla": ".moz", "oz": ".oz", "mz": ".mz", "scheme48": ".scm", "scsh": ".scm", "stalin": ".scm", "larceny": ".scm", "mosh": ".scm", "ypsilon": ".scm", "iron-scheme": ".scm", "sagittarius": ".scm", "foment": ".scm", "chibi": ".scm", "picrin": ".scm", "cyclone": ".scm", "gerbil": ".scm", "gambit": ".scm", "typed-racket": ".rkt", "lazy-racket": ".rkt", "frracket": ".rkt", "scribble": ".scrbl", "slideshow": ".scrbl", "pollen": ".pm", "raco": ".rkt", "planet": ".plt", "snow": ".snow"}
BINARY_EXT: Final[frozenset[str]] = frozenset({".3ds", ".3g2", ".3ga", ".3gp", ".3gp2", ".3gpp", ".3gpp2", ".669", ".7z", ".a", ".aa", ".aac", ".aax", ".aaxc", ".ac3", ".accdb", ".ace", ".adf", ".adp", ".adts", ".aep", ".aif", ".aifc", ".aiff", ".aiffc", ".alac", ".alz", ".amr", ".ape", ".apk", ".apng", ".appimage", ".arc", ".arj", ".arrow", ".arw", ".asf", ".astc", ".au", ".avi", ".avif", ".avifs", ".avro", ".awb", ".axa", ".axv", ".bdmv", ".bik", ".bin", ".bk2", ".blend", ".bmp", ".br", ".bz2", ".bz3", ".cab", ".caf", ".cb7", ".cbr", ".cbt", ".cbz", ".cdi", ".chm", ".class", ".clpi", ".cmx", ".com", ".conda", ".cpi", ".cpio", ".cr2", ".cr3", ".cramfs", ".crw", ".cur", ".db", ".dbf", ".dcr", ".dds", ".deb", ".dff", ".dib", ".divx", ".djv", ".djvu", ".dll", ".dmg", ".dms", ".dng", ".doc", ".docm", ".docx", ".dotm", ".dotx", ".dsf", ".dts", ".dtshd", ".dv", ".dvb", ".dwg", ".dxb", ".dylib", ".elf", ".eot", ".epub", ".exe", ".exr", ".f4a", ".f4b", ".f4v", ".feather", ".fits", ".flac", ".flc", ".fli", ".flv", ".fpx", ".gba", ".gif", ".gih", ".glb", ".gsm", ".gz", ".gzip", ".h261", ".h263", ".h264", ".hdf", ".hdf5", ".hdp", ".heic", ".heif", ".hfe", ".icb", ".icns", ".ico", ".iff", ".ilbm", ".img", ".iso", ".it", ".j2c", ".j2k", ".jar", ".jfif", ".jng", ".jp2", ".jpc", ".jpe", ".jpeg", ".jpf", ".jpg", ".jpg2", ".jpgm", ".jpgv", ".jpm", ".jxl", ".jxr", ".k25", ".kar", ".kdc", ".ktx", ".ktx2", ".lbm", ".lha", ".loas", ".lrv", ".lrz", ".lwo", ".lwob", ".lz", ".lz4", ".lzh", ".lzma", ".lzo", ".m15", ".m1v", ".m2a", ".m2t", ".m2ts", ".m2v", ".m3a", ".m4a", ".m4b", ".m4p", ".m4r", ".m4v", ".mat", ".mdb", ".mdi", ".med", ".mid", ".midi", ".minipsf", ".minix", ".mj2", ".mjp2", ".mjpeg", ".mjpg", ".mk3d", ".mka", ".mks", ".mkv", ".mmr", ".mng", ".mo", ".mo3", ".mobi", ".moov", ".mov", ".movie", ".mp+", ".mp2", ".mp2a", ".mp3", ".mp4", ".mp4a", ".mp4v", ".mpe", ".mpeg", ".mpg", ".mpg4", ".mpga", ".mpls", ".mrw", ".msgpack", ".msi", ".mtm", ".mxmf", ".n64", ".nds", ".nef", ".nes", ".node", ".npy", ".npz", ".nrw", ".nsv", ".o", ".odi", ".odp", ".ods", ".odt", ".oga", ".ogg", ".ogm", ".ogv", ".onnx", ".opus", ".ora", ".orf", ".otf", ".pack", ".pages", ".pak", ".parquet", ".pcap", ".pcapng", ".pcd", ".pct", ".pcx", ".pdf", ".pef", ".pfb", ".pfr", ".pfx", ".pic", ".pickle", ".pict", ".pict1", ".pict2", ".pkl", ".png", ".potm", ".potx", ".ppt", ".pptm", ".pptx", ".psb", ".psd", ".psf", ".psflib", ".psid", ".pub", ".pya", ".pyc", ".pyo", ".pyv", ".qm", ".qcow2", ".qcp", ".qoi", ".qt", ".qtif", ".qtvr", ".ra", ".raf", ".rar", ".ras", ".raw", ".rax", ".rgb", ".rle", ".rlib", ".rmeta", ".rmi", ".rom", ".rpm", ".rv", ".rvx", ".rw2", ".rz", ".s3m", ".sav", ".saver", ".sdb", ".sfc", ".sgi", ".shada", ".shn", ".shp", ".shx", ".sid", ".slo", ".smc", ".smk", ".smv", ".snappy", ".snd", ".snf", ".snk", ".so", ".speex", ".sqlite", ".sqlite3", ".sr2", ".srf", ".sun", ".svgz", ".swf", ".swo", ".swp", ".tak", ".tar", ".tga", ".tgz", ".tif", ".tiff", ".traineddata", ".tta", ".ttc", ".ttf", ".udf", ".ufoz", ".ult", ".usdz", ".vdi", ".vhd", ".viv", ".vivo", ".vmdk", ".vsmacros", ".vob", ".voc", ".wasm", ".wav", ".wbmp", ".wdp", ".weba", ".webm", ".webp", ".whl", ".wm", ".wma", ".wmf", ".wmv", ".woff", ".woff2", ".wv", ".wvc", ".x3f", ".xcf", ".xif", ".xls", ".xlsb", ".xlsm", ".xlsx", ".xltm", ".xltx", ".xm", ".xwd", ".xz", ".z", ".zip", ".zoo", ".zst"})
TEXT_EXT: Final[frozenset[str]] = frozenset({".adoc", ".afm", ".alias", ".ansitxt", ".api", ".applescript", ".asc", ".asciidoc", ".asdl", ".asm", ".ass", ".asx", ".atom", ".awk", ".bash", ".bat", ".bdf", ".bnf", ".bzl", ".c", ".c-diff", ".cargo", ".cbproj", ".cc", ".cfg", ".cgi", ".charsets", ".cheat", ".cjs", ".cl", ".clj", ".cljc", ".cljs", ".cmake", ".cmd", ".coffee", ".conf", ".conffiles", ".config", ".control", ".cpp", ".cppcheck", ".cs", ".csh", ".csproj", ".css", ".css_t", ".csv", ".ctypes", ".cu", ".cuh", ".cxx", ".d", ".dae", ".dart", ".def", ".deps", ".desktop", ".diff", ".docker", ".dockerfile", ".dsv", ".dxf", ".edn", ".el", ".elv", ".ent", ".env.example", ".env.local", ".eps", ".epsf", ".epsi", ".erl", ".ex", ".exs", ".f", ".f03", ".f08", ".f77", ".f90", ".f95", ".faq", ".fb2", ".fish", ".flow", ".gemspec", ".geojson", ".gep", ".githook", ".glade", ".glsl", ".go", ".gpl", ".gql", ".gradle", ".graphql", ".gresource", ".groovy", ".gyp", ".gypi", ".h", ".hbs", ".hh", ".hhc", ".hhp", ".hint", ".hpp", ".hpp11", ".hrl", ".htm", ".html", ".html_t", ".hxx", ".ics", ".inc", ".info", ".info-1", ".info-2", ".info-3", ".ini", ".ipynb", ".ispc", ".its", ".java", ".jinja", ".jinja2", ".jl", ".js", ".js_t", ".json", ".json-tmlanguage", ".json5", ".jsonc", ".jsonl", ".jst", ".jsx", ".jwt", ".jy", ".keymap", ".kml", ".kt", ".kts", ".kv", ".l", ".la", ".lark", ".latex", ".less", ".lisp", ".list", ".ll", ".lock", ".log", ".lst", ".ltx", ".lua", ".m", ".m3u", ".m3u8", ".m4", ".make", ".makefile", ".markdown", ".markdown-it", ".maven", ".md", ".mdown", ".me", ".menu", ".metainfo", ".mhtml", ".mjs", ".mkd", ".mkdn", ".ml", ".mli", ".mll", ".mly", ".mm", ".modulemap", ".mypy.ini", ".nanorc", ".ndjson", ".nim", ".nims", ".ninja", ".nix", ".nu", ".opts", ".org", ".pas", ".patch", ".patches", ".pc", ".pem", ".pfa", ".php", ".php3", ".php4", ".php5", ".phtml", ".pl", ".pm", ".pnpmfile.cjs", ".po", ".pod", ".policy", ".postinst", ".postrm", ".prf", ".pri", ".pro", ".prop", ".properties", ".props", ".proto", ".ps", ".ps1", ".pxd", ".pxi", ".py", ".pyf", ".pygments", ".pyi", ".pyw", ".pyx", ".qdoc", ".qdocconf", ".qdocinc", ".qhcp", ".qhp", ".ql", ".qml", ".qmltypes", ".qph", ".qrc", ".r", ".rake", ".rb", ".rc", ".rej", ".rest", ".restructuredtext", ".rnc", ".rng", ".ron", ".rs", ".rss", ".rst", ".rtf", ".ru", ".s", ".sage", ".sass", ".sc", ".scala", ".scfg", ".scm", ".scons", ".scpls", ".scss", ".sed", ".service", ".settings", ".sfd", ".sgml", ".sh", ".sha256sum", ".shell", ".sip", ".sip5", ".sln", ".snippets", ".spec", ".sql", ".srt", ".ss", ".stderr", ".storyboard", ".sty", ".stylus", ".sum", ".svg", ".swg", ".swift", ".syntax", ".t", ".tab", ".tac", ".tag", ".targets", ".tcc", ".tcl", ".tcsh", ".td", ".template", ".tex", ".text", ".textile", ".theme", ".thrift", ".tmlanguage", ".tmpl", ".tmtheme", ".toml", ".tpl", ".tsv", ".tsx", ".ttx", ".txt", ".typed", ".ui", ".uri", ".v", ".valgrindrc", ".vapi", ".vb", ".vbs", ".vcf", ".vcxproj", ".vcxproj.filters", ".version", ".vim", ".vlc", ".wax", ".webmanifest", ".wmx", ".wvx", ".xbm", ".xclangspec", ".xcscheme", ".xcsettings", ".xdy", ".xhtml", ".xml", ".xpm", ".xresources", ".xsd", ".xsl", ".xslt", ".xyz", ".y", ".yaml", ".yml", ".yy", ".zathurarc", ".zig", ".zsh"})
TEXT_FILENAMES: Final[frozenset[str]] = frozenset({".authors", ".babelrc", ".bashrc", ".browserslistrc", ".changelog", ".clang-format", ".clang-tidy", ".contributors", ".copying", ".dockerignore", ".editorconfig", ".env", ".eslintignore", ".eslintrc", ".flake8", ".gitattributes", ".gitconfig", ".gitignore", ".gitmodules", ".hgignore", ".hgrc", ".history", ".install", ".license", ".notice", ".npmrc", ".prettierignore", ".prettierrc", ".pylintrc", ".readme", ".todo", ".yapf", ".yarnrc", ".zshrc", "authors", "changelog", "cmakelists.txt", "contributors", "copying", "dockerfile", "gemfile", "history", "install", "license", "makefile", "notice", "pipfile", "rakefile", "readme", "todo"})
IMAGE_EXT: Final[frozenset[str]] = frozenset({".ai", ".avif", ".bmp", ".cdr", ".eps", ".exr", ".gif", ".heic", ".heif", ".ico", ".jp2", ".jpeg", ".jpg", ".jxl", ".pcx", ".pic", ".png", ".psb", ".psd", ".raw", ".rle", ".svg", ".tga", ".tif", ".tiff", ".webp", ".wmf", ".xbm", ".xcf", ".xpm"})
PKG_MAPPING: dict[str, str] = {"icu": "pyicu", "AFQ": "pyAFQ", "AG_fft_tools": "agpy", "ANSI": "pexpect", "Adafruit": "Adafruit_Libraries", "App": "Zope2", "Asterisk": "py_Asterisk", "BB_jekyll_hook": "bitbucket_jekyll_hook", "Banzai": "Banzai_NGS", "BeautifulSoupTests": "BeautifulSoup", "BioSQL": "biopython", "BuildbotStatusShields": "BuildbotEightStatusShields", "ComputedAttribute": "ExtensionClass", "Crypto": "pycryptodome", "Cryptodome": "pycryptodomex", "FiftyOneDegrees": "51degrees_mobile_detector_v3_wrapper", "GeoBaseMain": "GeoBasesDev", "IPython": "ipython", "Kittens": "astro_kittens", "Levenshtein": "python_Levenshtein", "MySQL-python": "MySQLdb", "MySQLdb": "MySQL-python", "OpenGL": "PyOpenGL", "OpenSSL": "pyOpenSSL", "PIL": "Pillow", "PyWCSTools": "astLib", "Pyxides": "astro_pyxis", "QtCore": "PySide", "S3": "s3cmd", "SCons": "pystick", "Stemmer": "PyStemmer", "TopZooTools": "topzootools", "TreeDisplay": "DocumentTemplate", "WorkingWithDocumentConversion": "aspose_pdf_java_for_python", "aadb": "auto_adjust_display_brightness", "abakaffe": "abakaffe_cli", "abiosgaming": "abiosgaming.py", "abiquo": "abiquo_api", "abl": "abl.vpath", "abo": "abo_generator", "abris_transform": "abris", "abstract": "abstract.jwrotator", "abu": "abu.admin", "ac_flask": "AC_Flask_HipChat", "acg": "anikom15", "acme": "acme.hello", "acted": "acted.projects", "action": "ActionServer", "actionbar": "actionbar.panel", "activehomed": "afn", "activepapers": "ActivePapers.Py", "address_book": "address_book_lansry", "adi": "adi.trash", "adict": "aDict2", "aditam": "aditam.core", "adiumsh": "adium_sh", "adjector": "AdjectorTracPlugin", "adkit": "Banner_Ad_Toolkit", "admin_tools": "django_admin_tools", "adminishcategories": "adminish_categories", "adminsortable": "django_admin_sortable", "adspygoogle": "adspygoogle.adwords", "advancedcaching": "agtl", "adytum": "Adytum_PyMonitor", "affinitic": "affinitic.zamqp", "afpy": "afpy.xap", "agatesql": "agate_sql", "ageliaco": "ageliaco.recipe.csvconfig", "agent_http": "agent.http", "agora": "Agora_Service_Provider", "agoraplex": "agoraplex.themes.sphinx", "agsci": "agsci.blognewsletter", "agx": "agx.transform.xmi2uml", "aimes": "aimes.skeleton", "aio": "aio.signals", "aiohs2": "aio_hs2", "aioroutes": "aio_routes", "aios3": "aio_s3", "airbrake": "airbrake_flask", "airflow": "apache-airflow", "airship": "airship_steamcloud", "akamai": "edgegrid_python", "alation": "alation_api", "alba_client": "alba_client_python", "alburnum": "alburnum_maas_client", "alchemist": "alchemist.ui", "alchemyapi": "alchemyapi_python", "alerta": "alerta_server", "alexandria_upload": "Alexandria_Upload_Utils", "alibaba": "alibaba_python_sdk", "aliyun": "aliyun_python_sdk", "aliyuncli": "alicloudcli", "aliyunsdkacs": "aliyun_python_sdk_acs", "aliyunsdkbatchcompute": "aliyun_python_sdk_batchcompute", "aliyunsdkbsn": "aliyun_python_sdk_bsn", "aliyunsdkbss": "aliyun_python_sdk_bss", "aliyunsdkcdn": "aliyun_python_sdk_cdn", "aliyunsdkcms": "aliyun_python_sdk_cms", "aliyunsdkcore": "aliyun_python_sdk_core", "aliyunsdkcrm": "aliyun_python_sdk_crm", "aliyunsdkcs": "aliyun_python_sdk_cs", "aliyunsdkdrds": "aliyun_python_sdk_drds", "aliyunsdkecs": "aliyun_python_sdk_ecs", "aliyunsdkess": "aliyun_python_sdk_ess", "aliyunsdkft": "aliyun_python_sdk_ft", "aliyunsdkmts": "aliyun_python_sdk_mts", "aliyunsdkocs": "aliyun_python_sdk_ocs", "aliyunsdkoms": "aliyun_python_sdk_oms", "aliyunsdkossadmin": "aliyun_python_sdk_ossadmin", "aliyunsdkr-kvstore": "aliyun_python_sdk_r_kvstore", "aliyunsdkram": "aliyun_python_sdk_ram", "aliyunsdkrds": "aliyun_python_sdk_rds", "aliyunsdkrisk": "aliyun_python_sdk_risk", "aliyunsdkros": "aliyun_python_sdk_ros", "aliyunsdkslb": "aliyun_python_sdk_slb", "aliyunsdksts": "aliyun_python_sdk_sts", "aliyunsdkubsms": "aliyun_python_sdk_ubsms", "aliyunsdkyundun": "aliyun_python_sdk_yundun", "allattachments": "AllAttachmentsMacro", "allocine": "allocine_wrapper", "allowedsites": "django_allowedsites", "alm": "alm.solrindex", "aloft": "aloft.py", "alpacalib": "alpaca", "alphabetic": "alphabetic_simple", "alphasms": "alphasms_client", "altered": "altered.states", "alterootheme": "alterootheme.lazydays", "alurinium": "alurinium_image_processing", "alxlib": "alx", "amara3": "amara3_xml", "amazon": "python_amazon_simple_product_api", "ambikesh1349-1": "ambikesh1349_1", "ambilight": "AmbilightParty", "amifs": "amifs_core", "amiorganizer": "ami_organizer", "amitu": "amitu_zutils", "amltlearn": "AMLT_learn", "amocrm": "amocrm_api", "amqpdispatcher": "amqp_dispatcher", "amqpstorm": "AMQP_Storm", "analytics": "analytics_python", "analyzedir": "AnalyzeDirectory", "ancientsolutions": "ancientsolutions_crypttools", "anderson_paginator": "anderson.paginator", "android_clean_app": "android_resource_remover", "anel_power_control": "AnelPowerControl", "angus": "angus_sdk_python", "annalist_root": "Annalist", "annogesiclib": "ANNOgesic", "ansible-role-apply": "ansible_role_apply", "ansibledebugger": "ansible_playbook_debugger", "ansibledocgen": "ansible_docgen", "ansibleflow": "ansible_flow", "ansibleinventorygrapher": "ansible_inventory_grapher", "ansiblelint": "ansible_lint", "ansiblerolesgraph": "ansible_roles_graph", "ansibletools": "ansible_tools", "anthill": "anthill.tal.macrorenderer", "anthrax": "AnthraxImage", "antisphinx": "antiweb", "antispoofing": "antispoofing.evaluation", "antlr4": "antlr4_python_alt", "anybox": "anybox.scripts.odoo", "apiclient": "google_api_python_client", "apitools": "google_apitools", "apm": "arpm", "app_data": "django_appdata", "appconf": "django_appconf", "appd": "AppDynamicsREST", "appdynamics_bindeps": "appdynamics_bindeps_osx_x64", "appdynamics_proxysupport": "appdynamics_proxysupport_osx_x64", "appium": "Appium_Python_Client", "appliapps": "applibase", "appserver": "broadwick", "archetypes": "archetypes.schemaextender", "arm": "ansible_role_manager", "armor": "armor_api", "armstrong": "armstrong.utils.celery", "arstecnica": "arstecnica.sqlalchemy.async", "article-downloader": "article_downloader", "artifactcli": "artifact_cli", "arvados": "arvados_python_client", "arvados_cwl": "arvados_cwl_runner", "arvnodeman": "arvados_node_manager", "asana_to_github": "AsanaToGithub", "asciibinary": "AsciiBinaryConverter", "asd": "AdvancedSearchDiscovery", "askbot": "askbot_tuanpa", "asnhistory": "asnhistory_redis", "aspen_jinja2_renderer": "aspen_jinja2", "aspen_tornado_engine": "aspen_tornado", "asprise_ocr_api": "asprise_ocr_sdk_python_api", "aspy": "aspy.yaml", "asterisk": "asterisk_ami", "asts": "add_asts", "asymmetricbase": "asymmetricbase.utils", "asyncirc": "asyncio_irc", "asyncmongoorm": "asyncmongoorm_je", "asyncssh": "asyncssh_unofficial", "athletelist": "athletelistyy", "atm": "automium", "atmosphere": "atmosphere_python_client", "atom": "gdata", "atomic": "AtomicWrite", "atomisator": "atomisator.readers", "atreal": "atreal.usersinout", "atsim": "atsim.potentials", "attractsdk": "attract_sdk", "audio": "audio.wave", "aufrefer": "auf_refer", "auslfe": "auslfe.formonline.content", "auspost": "auspost_apis", "auth0": "auth0_python", "auth_server_client": "AuthServerClient", "authorize": "AuthorizeSauce", "authzpolicy": "AuthzPolicyPlugin", "autobahn": "autobahn_rce", "avatar": "geonode_avatar", "awebview": "android_webview", "azure": "azure_storage", "b2gcommands": "b2g_commands", "b2gperf": "b2gperf_v2.2", "b2gpopulate": "b2gpopulate_v2.2", "b3j0f": "b3j0f.utils", "babel": "Babel", "babelglade": "BabelGladeExtractor", "backplane": "backplane2_pyclient", "backport_abcoll": "backport_collections", "backports": "backports.statistics", "badgekit": "badgekit_api_client", "badlinks": "BadLinksPlugin", "bael": "bael.project", "baidu": "baidupy", "balrog": "buildtools", "baluhn": "baluhn_redux", "bamboo": "bamboo_server", "bambu": "bambu_sites", "banana": "banana.maya", "bang": "bangtext", "barcode": "barcode_generator", "bark": "bark_ssg", "barking_owl": "BarkingOwl", "bart": "bart_py", "basalt": "basalt_tasks", "base62": "base_62", "basemap": "basemap_Jim", "bash": "bash_toolbelt", "bashutils": "Python_Bash_Utils", "basic_http": "BasicHttp", "basil": "basil_daq", "batchapps": "azure_batch_apps", "bcrypt": "python_bcrypt", "beaker": "Beaker", "beetsplug": "beets", "begin": "begins", "benchit": "bench_it", "beproud": "beproud.utils", "bfillings": "burrito_fillings", "bigjob": "BigJob", "billboard": "billboard.py", "binstar_build_client": "anaconda_build", "binstar_client": "anaconda_client", "biocommons": "biocommons.dev", "birdh-slimousebuilder": "birdh-slimousebuilder.recipe.supervisor", "blender26-meshio": "pymeshio", "borg": "borg.localrole", "bow": "bagofwords", "bpdb": "bpython", "bqapi": "bisque_api", "braces": "django_braces", "briefscaster": "briefs_caster", "brisa_media_server/plugins": "brisa_media_server_plugins", "brkt_requests": "brkt_sdk", "broadcastlogging": "broadcast_logging", "brocadetool": "brocade_tool", "bronto": "bronto_python", "brownie": "Brownie", "browsermobproxy": "browsermob_proxy", "brubeckmysql": "brubeck_mysql", "brubeckoauth": "brubeck_oauth", "brubeckservice": "brubeck_service", "brubeckuploader": "brubeck_uploader", "bs4": "beautifulsoup4", "bson": "pymongo", "bst": "bst.pygasus.wsgi", "btable": "btable_py", "btapi": "bananatag_api", "btceapi": "btce_api", "btcebot": "btce_bot", "btsync": "btsync.py", "buck": "buck.pprint", "bud": "bud.nospam", "budy": "budy_api", "buffer": "buffer_alpaca", "buggd": "bug.gd", "bugle": "bugle_sites", "bugspots": "bug_spots", "bugzilla": "python_bugzilla", "bugzscout": "bugzscout_py", "buildTools": "ajk_ios_buildTools", "buildnotifylib": "BuildNotify", "buildout": "buildout.variables", "buildslave": "buildbot_slave", "builtins": "pies2overrides", "bumper": "bumper_lib", "bumple": "bumple_downloader", "bundesliga": "bundesliga_cli", "bundlemaker": "bundlemanager", "burpui": "burp_ui", "busyflow": "busyflow.pivotal", "buttercms-django": "buttercms_django", "buzz": "buzz_python_client", "bvc": "buildout_versions_checker", "bvggrabber": "bvg_grabber", "byond": "BYONDTools", "bzETL": "Bugzilla_ETL", "bzlib": "bugzillatools", "bzrlib": "bzr_pqm", "c2c": "c2c.versions", "c2c_recipe_facts": "c2c.recipe.facts", "cabalgata": "cabalgata_zookeeper", "cache_utils": "django_cache_utils", "captcha": "django_recaptcha", "cartridge": "Cartridge", "cassandra": "cassandra_driver", "cassandralauncher": "CassandraLauncher", "cc42": "42qucc", "cerberus": "Cerberus", "cfnlint": "cfn-lint", "chameleon": "Chameleon", "charmtools": "charm_tools", "chef": "PyChef", "chip8": "c8d", "chm": "pychm", "cjson": "python_cjson", "classytags": "django_classy_tags", "cld2": "pycld2", "cloghandler": "ConcurrentLogHandler", "clonevirtualenv": "virtualenv_clone", "cloud-insight": "al_cloudinsight", "cloud_admin": "adminapi", "cloudservers": "python_cloudservers", "clusterconsole": "cerebrod", "cms": "django_cms", "colander": "ba_colander", "colors": "ansicolors", "compile": "bf_lc3", "compose": "docker_compose", "compressor": "django_compressor", "concurrent": "futures", "configargparse": "ConfigArgParse", "constraint": "python-constraint", "contracts": "PyContracts", "corebio": "weblogo", "couchapp": "Couchapp", "couchdb": "CouchDB", "couchdbcurl": "couchdb_python_curl", "courseradownloader": "coursera_dl", "cow": "cow_framework", "creole": "python_creole", "creoleparser": "Creoleparser", "crispy_forms": "django_crispy_forms", "cronlog": "python_crontab", "ctff": "tff", "cups": "pycups", "curator": "elasticsearch_curator", "curl": "pycurl", "cv2": "opencv_python", "daemon": "python_daemon", "dare": "DARE", "dateutil": "python_dateutil", "dawg": "DAWG", "deb822": "python_debian", "decouple": "python-decouple", "demo": "webunit", "demosongs": "PySynth", "deployer": "juju_deployer", "depot": "filedepot", "devtools": "tg.devtools", "dgis": "2gis", "dh-slimtmlparser": "pyDH-SLIMTMLParser", "digitalocean": "python_digitalocean", "discord": "discord.py", "distribute_setup": "ez_setup", "distutils2": "Distutils2", "django": "Django", "django_hstore": "amitu_hstore", "djangobower": "django_bower", "djcelery": "django_celery", "djkombu": "django_kombu", "djorm_pgarray": "djorm_ext_pgarray", "dns": "dnspython", "docgen": "ansible_docgenerator", "docker": "docker_py", "dogpile": "dogpile.core", "dogshell": "dogapi", "dot_parser": "pydot3k", "dotenv": "python-dotenv", "dpkt": "dpkt_fix", "dsml": "python_ldap", "durationfield": "django_durationfield", "dzclient": "datazilla", "easybuild": "easybuild_framework", "editor": "python_editor", "elasticluster": "azure_elasticluster_current", "elftools": "pyelftools", "elixir": "Elixir", "em": "empy", "enchant": "pyenchant", "encutils": "cssutils", "engineio": "python_engineio", "enum": "enum34", "ephem": "pyephem", "errorreporter": "abl.errorreporter", "esplot": "beaker_es_plot", "example": "adrest", "examples": "tweepy", "ez_setup": "pycassa", "fabfile": "Fabric", "faker": "Faker", "fedora": "python_fedora", "ffmpeg": "ffmpeg_python", "fias": "ailove_django_fias", "fiftyone_degrees": "51degrees_mobile_detector", "fitz": "pymupdf", "five": "five.pt", "flasher": "android_flasher", "flask": "Flask", "flask_frozen": "Frozen_Flask", "flask_redis": "Flask_And_Redis", "flaskext": "Flask_Bcrypt", "flvscreen": "vnc2flv", "followit": "django_followit", "forge": "pyforge", "formencode": "FormEncode", "formtools": "django_formtools", "fourch": "4ch", "franz": "allegrordf", "freetype": "freetype_py", "frontmatter": "python_frontmatter", "ftpcloudfs": "ftp_cloudfs", "functional": "pyfunctional", "funtests": "librabbitmq", "fuse": "fusepy", "fuzzy": "Fuzzy", "gabbi": "tiddlyweb", "gen_3dwallet": "3d_wallet_generator", "gendimen": "android_gendimen", "genshi": "Genshi", "geohash": "python_geohash", "geonode": "GeoNode", "geoserver": "gsconfig", "geraldo": "Geraldo", "getenv": "django_getenv", "geventwebsocket": "gevent_websocket", "gflags": "python_gflags", "git": "GitPython", "github": "PyGithub", "github3": "github3.py", "gitpy": "git_py", "globusonline": "globusonline_transfer_api_client", "google": "protobuf", "grace-dizmo": "grace_dizmo", "grammar": "anovelmous_grammar", "grapheneapi": "graphenelib", "greplin": "scales", "grokcore": "grokcore.component", "gslib": "gsutil", "hamcrest": "PyHamcrest", "harpy": "HARPy", "hawk": "PyHawk_with_a_single_extra_commit", "haystack": "django_haystack", "hgext": "mercurial", "hggit": "hg_git", "hglib": "python_hglib", "ho": "pisa", "hola": "amarokHola", "hoover": "Hoover", "hostlist": "python_hostlist", "htmloutput": "nosehtmloutput", "hvad": "django_hvad", "hydra": "hydra-core", "i99fix": "199Fix", "igraph": "python_igraph", "imdb": "IMDbPY", "impala": "impyla", "inmemorystorage": "ambition_inmemorystorage", "ipaddress": "backport_ipaddress", "jaraco": "jaraco.util", "jinja2": "Jinja2", "jiracli": "jira_cli", "johnny": "johnny_cache", "jpype": "JPype1", "jsonfield": "django_jsonfield", "jstools": "aino_jstools", "jupyterpip": "jupyter_pip", "jwt": "PyJWT", "kazoo": "asana_kazoo", "kernprof": "line_profiler", "keyczar": "python_keyczar", "keyedcache": "django_keyedcache", "keystoneclient": "python_keystoneclient", "kickstarter": "kickstart", "krbV": "krbv", "krbv": "krbV", "kss": "kss.core", "kuyruk": "Kuyruk", "langconv": "AdvancedLangConv", "lava": "lava_utils_interface", "lazr": "lazr.uri", "ldaplib": "adpasswd", "lib2or3": "2or3", "lib3to2": "3to2", "libaito": "Aito", "libbe": "bugs_everywhere", "libbucket": "bucket", "libcloud": "apache_libcloud", "libfuturize": "future", "libgenerateDS": "generateDS", "libmproxy": "mitmproxy", "libsvm": "7lk_ocr_deploy", "lisa": "lisa_server", "loadingandsaving": "aspose_words_java_for_python", "locust": "locustio", "logbook": "Logbook", "logentries": "buildbot_status_logentries", "logilab": "logilab_mtconverter", "magic": "python_magic", "mako": "Mako", "manifestparser": "ManifestDestiny", "marionette": "marionette_client", "markdown": "Markdown", "marks": "pytest_marks", "markupsafe": "MarkupSafe", "mavnative": "pymavlink", "memcache": "python_memcached", "metacomm": "AllPairs", "metaphone": "Metafone", "metlog": "metlog_py", "mezzanine": "Mezzanine", "migrate": "sqlalchemy_migrate", "mimeparse": "python_mimeparse", "minitage": "minitage.recipe.common", "missingdrawables": "android_missingdrawables", "mkrst_themes": "2lazy2rest", "mockredis": "mockredispy", "modargs": "python_modargs", "model_utils": "django_model_utils", "models": "asposestorage", "moksha": "moksha.wsgi", "moneyed": "py_moneyed", "mongoalchemy": "MongoAlchemy", "monthdelta": "MonthDelta", "mopidy": "Mopidy", "mopytools": "MoPyTools", "mptt": "django_mptt", "mpv": "python-mpv", "mrbob": "mr.bob", "msgpack": "msgpack_python", "mutations": "aino_mutations", "mws": "amazon_mws", "mysql": "mysql_connector_repackaged", "native_tags": "django_native_tags", "ndg": "ndg_httpsclient", "nereid": "trytond_nereid", "nested": "baojinhuan", "nester": "bssm_pythonSig", "novaclient": "python_novaclient", "nude": "nudepy", "oauth2_provider": "alauda_django_oauth", "oauth2client": "oauth2client", "odf": "odfpy", "ometa": "Parsley", "openid": "python_openid", "opensearchsdk": "ali_opensearch", "oslo_i18n": "oslo.i18n", "oslo_serialization": "oslo.serialization", "oslo_utils": "oslo.utils", "oss": "aliyunoss", "output": "cashew", "owslib": "OWSLib", "packetdiag": "nwdiag", "paho": "paho_mqtt", "paintstore": "django_paintstore", "parler": "django_parler", "paste": "PasteScript", "path": "path.py", "patricia": "patricia-trie", "paver": "Paver", "pdfminer": "pdfminer.six", "peak": "ProxyTypes", "picasso": "anderson.picasso", "picklefield": "django-picklefield", "pivotal": "pivotal_py", "playhouse": "peewee", "plivoxml": "plivo", "plone": "plone.z3cform", "plonetheme": "plonetheme.barceloneta", "png": "pypng", "polymorphic": "django_polymorphic", "postmark": "python_postmark", "powerprompt": "bash_powerprompt", "prefetch": "django-prefetch", "printList": "AndrewList", "progressbar": "progressbar33", "provider": "django_oauth2_provider", "puresasl": "pure_sasl", "py7zlib": "pylzma", "pyAMI": "pyAMI_core", "pyarsespyder": "arsespyder", "pyasdf": "asdf", "pyaspell": "aspell_python_ctypes", "pybb": "pybbm", "pybloomfilter": "pybloomfiltermmap", "pyccuracy": "Pyccuracy", "pyck": "PyCK", "pycrfsuite": "python_crfsuite", "pydispatch": "PyDispatcher", "pygeolib": "pygeocoder", "pygments": "Pygments", "pygraph": "python_graph_core", "pyjon": "pyjon.utils", "pyjsonrpc": "python_jsonrpc", "pykka": "Pykka", "pylogo": "PyLogo", "pylons": "adh-slimocracy_Pylons", "pymagic": "libmagic", "pymycraawler": "Amalwebcrawler", "pynma": "AbakaffeNotifier", "pyphen": "Pyphen", "pyrimaa": "AEI", "pysqlite2": "pysqlite", "pythongettext": "python_gettext", "pythonjsonlogger": "python_json_logger", "pyutilib": "PyUtilib", "pyximport": "Cython", "qs": "qserve", "quickapi": "django_quickapi", "quickunit": "nose_quickunit", "radical": "radical.utils", "readability": "readability_lxml", "readline": "gnureadline", "recaptcha_works": "django_recaptcha_works", "relstorage": "RelStorage", "reportapi": "django_reportapi", "requests": "Requests", "requirements": "requirements_parser", "rest_framework": "djangorestframework", "restclient": "py_restclient", "retrial": "async_retrial", "reversion": "django_reversion", "rhaptos2": "rhaptos2.common", "robot": "robotframework", "robots": "django_robots", "rosdep2": "rosdep", "rsbackends": "RSFile", "ruamel": "ruamel.base", "s2repoze": "pysaml2", "saga": "saga_python", "samtranslator": "aws-sam-translator", "sass": "libsass", "sayhi": "alex_sayhi", "scalrtools": "scalr", "scikits": "scikits.talkbox", "scratch": "scratchpy", "scss": "pyScss", "sdict": "dict.sorted", "sdk_updater": "android_sdk_updater", "sekizai": "django_sekizai", "sendfile": "pysendfile", "serial": "pyserial", "setuputils": "astor", "shapefile": "pyshp", "shapely": "Shapely", "sika": "ahonya_sika", "singleton": "pysingleton", "skbio": "scikit_bio", "skimage": "scikit_image", "sklearn": "scikit_learn", "slack": "slackclient", "slugify": "unicode_slugify", "smarkets": "smk_python_sdk", "snappy": "ctypes_snappy", "socketio": "python-socketio", "sockjs": "sockjs_tornado", "socks": "SocksiPy_branch", "solr": "solrpy", "solution": "Solution", "sorl": "sorl_thumbnail", "south": "South", "spellchecker": "pyspellchecker", "sphinx": "Sphinx", "sphinx_pypi_upload": "ATD_document", "sphinxcontrib": "sphinxcontrib_programoutput", "sqlalchemy": "SQLAlchemy", "src": "auto_mix_prep", "stats_toolkit": "bw_stats_toolkit", "statsd": "dogstatsd_python", "stdnum": "python_stdnum", "stoneagehtml": "StoneageHTML", "storages": "django_storages", "stubout": "mox", "suds": "suds_jurko", "swiftclient": "python_swiftclient", "tabix": "pytabix", "taggit": "django_taggit", "tastypie": "django_tastypie", "teamcity": "teamcity_messages", "telebot": "pyTelegramBotAPI", "telegram": "python-telegram-bot", "tempita": "Tempita", "tenjin": "Tenjin", "termstyle": "python_termstyle", "thclient": "treeherder_client", "threaded_multihost": "django_threaded_multihost", "threecolor": "3color_Press", "tidylib": "pytidylib", "tlw": "3lwg", "toredis": "toredis_fork", "tornadoredis": "tornado_redis", "tower_cli": "ansible_tower_cli", "trac": "Trac", "translation_helper": "android_localization_helper", "treebeard": "django_treebeard", "trytond": "trytond_stock", "tsuru": "tsuru_circus", "tvrage": "python_tvrage", "tw2": "tw2.sqla", "twisted": "Twisted", "twitter": "python_twitter", "txclib": "transifex_client", "u115": "115wangpan", "unidecode": "Unidecode", "universe": "ansible_universe", "usb": "pyusb", "useless": "useless.pipes", "userpass": "auth_userpass", "utilities": "automakesetup.py", "utkik": "aino_utkik", "uwsgidecorators": "uWSGI", "valentine": "ab", "validate": "configobj", "version": "chartio", "virtualenvapi": "ar_virtualenv_api", "vyatta": "brocade_plugins", "webob": "WebOb", "websocket": "websocket_client", "webtest": "WebTest", "werkzeug": "Werkzeug", "wheezy": "wheezy.http", "wikklytext": "tiddlywebwiki", "winrm": "pywinrm", "workflow": "Alfred_Workflow", "wsmeext": "WSME", "wtforms": "WTForms", "wtfpeewee": "wtf_peewee", "xdg": "pyxdg", "xdist": "pytest_xdist", "xmpp": "xmpppy", "xstatic": "XStatic_jquery_ui", "yaml": "PyYAML", "z3c": "z3c.zcmlhook", "zmq": "pyzmq", "zopyx": "zopyx.textindexng3"}
MIME2EXT: dict[str, list[str]] = {"application/x-tar": [".tar"], "application/gzip": [".gz"], "audio/x-mpeg": [".mp3"], "video/x-m4v": [".m4v"], "text/x-shellscript": [".sh"], "application/x-elf": [".elf"], "application/x-executable": [".elf"], "application/x-pe-executable": [".exe"], "image/x-tiff": [".tif"], "image/x-ms-bmp": [".bmp"], "application/andrew-inset": [".ez"], "application/annodex": [".anx"], "application/appinstaller": [".appinstaller"], "application/applixware": [".aw"], "application/appx": [".appx"], "application/appxbundle": [".appxbundle"], "application/atom+xml": [".atom"], "application/atomcat+xml": [".atomcat"], "application/atomsvc+xml": [".atomsvc"], "application/cbor": [".cbor"], "application/ccxml+xml": [".ccxml"], "application/cdmi-capability": [".cdmia"], "application/cdmi-container": [".cdmic"], "application/cdmi-domain": [".cdmid"], "application/cdmi-object": [".cdmio"], "application/cdmi-queue": [".cdmiq"], "application/collada": [".dae"], "application/cu-seeme": [".cu"], "application/davmount+xml": [".davmount"], "application/dicom": [".dcm", ".dicomdir"], "application/docbook+xml": [".dbk"], "application/dssc+der": [".dssc"], "application/dssc+xml": [".xdssc"], "application/ecmascript": [".ecma", ".es"], "application/emma+xml": [".emma"], "application/epub+zip": [".epub"], "application/exi": [".exi"], "application/fits": [".fit", ".fits", ".fts"], "application/font-eot": [".eot"], "application/font-otf": [".otf"], "application/font-tdpfr": [".pfr"], "application/font-ttf": [".ttf"], "application/font-woff": [".woff"], "application/font-woff2": [".woff2"], "application/geo+json": [".geo.json", ".geojson"], "application/gml+xml": [".gml"], "application/gnunet-directory": [".gnd"], "application/gpx+xml": [".gpx"], "application/gxf": [".gxf"], "application/gzip": [".gz", ".tar.gz"], "application/hyperstudio": [".stk"], "application/illustrator": [".ai"], "application/inkml+xml": [".ink", ".inkml"], "application/ipfix": [".ipfix"], "application/its+xml": [".its"], "application/java-archive": [".jar"], "application/java-serialized-object": [".ser"], "application/java-vm": [".class"], "application/javascript": [".js"], "application/jrd+json": [".jrd"], "application/json": [".json"], "application/json-patch+json": [".json-patch"], "application/json5": [".json5"], "application/jsonml+json": [".jsonml"], "application/ld+json": [".jsonld"], "application/lost+xml": [".lostxml"], "application/mac-binhex40": [".hqx"], "application/mac-compactpro": [".cpt"], "application/mads+xml": [".mads"], "application/manifest+json": [".webmanifest"], "application/marc": [".mrc"], "application/marcxml+xml": [".mrcx"], "application/mathematica": [".ma", ".mb", ".nb"], "application/mathml+xml": [".mathml", ".mml"], "application/mbox": [".mbox"], "application/mediaservercontrol+xml": [".mscml"], "application/metalink+xml": [".metalink"], "application/metalink4+xml": [".meta4"], "application/mets+xml": [".mets"], "application/mods+xml": [".mods"], "application/mp21": [".m21", ".mp21"], "application/mp4": [".mp4s"], "application/msix": [".msix"], "application/msixbundle": [".msixbundle"], "application/msword": [".doc", ".dot"], "application/mxf": [".mxf"], "application/n-quads": [".nq"], "application/n-triples": [".nt"], "application/octet-stream": [".bin", ".bpk", ".deploy", ".dist", ".distz", ".dms", ".dump", ".elc", ".lrf", ".mar", ".pkg", ".so"], "application/oda": [".oda"], "application/odp": [".odp"], "application/ods": [".ods"], "application/odtext": [".odt"], "application/oebps-package+xml": [".opf"], "application/ogg": [".ogx"], "application/omdoc+xml": [".omdoc"], "application/onenote": [".onepkg", ".onetmp", ".onetoc", ".onetoc2"], "application/ovf": [".ova"], "application/owl+xml": [".owx"], "application/oxps": [".oxps"], "application/patch-ops-error+xml": [".xer"], "application/pdf": [".pdf"], "application/pgp-encrypted": [".pgp"], "application/pgp-keys": [".asc", ".gpg", ".key", ".pkr", ".skr"], "application/pgp-signature": [".sig"], "application/pics-rules": [".prf"], "application/pkcs10": [".p10"], "application/pkcs12": [".p12", ".pfx"], "application/pkcs7-mime": [".p7c", ".p7m"], "application/pkcs7-signature": [".p7s"], "application/pkcs8": [".p8"], "application/pkcs8-encrypted": [".p8e"], "application/pkix-attr-cert": [".ac"], "application/pkix-cert": [".cer"], "application/pkix-crl": [".crl"], "application/pkix-pkipath": [".pkipath"], "application/pkixcmp": [".pki"], "application/pls+xml": [".pls"], "application/postscript": [".eps", ".ps"], "application/prs.cww": [".cww"], "application/pskc+xml": [".pskcxml"], "application/ram": [".ram"], "application/raml+yaml": [".raml"], "application/rdf+xml": [".owl", ".rdf", ".rdfs"], "application/reginfo+xml": [".rif"], "application/relax-ng-compact-syntax": [".rnc"], "application/resource-lists+xml": [".rl"], "application/resource-lists-diff+xml": [".rld"], "application/rls-services+xml": [".rs"], "application/rpki-ghostbusters": [".gbr"], "application/rpki-manifest": [".mft"], "application/rpki-roa": [".roa"], "application/rsd+xml": [".rsd"], "application/rss+xml": [".rss"], "application/rtf": [".rtf"], "application/sbml+xml": [".sbml"], "application/scvp-cv-request": [".scq"], "application/scvp-cv-response": [".scs"], "application/scvp-vp-request": [".spq"], "application/scvp-vp-response": [".spp"], "application/sdp": [".sdp"], "application/set-payment-initiation": [".setpay"], "application/set-registration-initiation": [".setreg"], "application/shf+xml": [".shf"], "application/sieve": [".sieve", ".siv"], "application/sla": [".stl"], "application/smil+xml": [".kino", ".smi", ".smil", ".sml"], "application/sparql-query": [".qs", ".rq"], "application/sparql-results+xml": [".srx"], "application/sql": [".sql"], "application/srgs": [".gram"], "application/srgs+xml": [".grxml"], "application/sru+xml": [".sru"], "application/ssdl+xml": [".ssdl"], "application/ssml+xml": [".ssml"], "application/tei+xml": [".tei", ".teicorpus"], "application/thraud+xml": [".tfi"], "application/timestamped-data": [".tsd"], "application/toml": [".toml"], "application/trig": [".trig"], "application/vnd.3gpp.pic-bw-large": [".plb"], "application/vnd.3gpp.pic-bw-small": [".psb"], "application/vnd.3gpp.pic-bw-var": [".pvb"], "application/vnd.3gpp2.tcap": [".tcap"], "application/vnd.3m.post-it-notes": [".pwn"], "application/vnd.accpac.simply.aso": [".aso"], "application/vnd.accpac.simply.imp": [".imp"], "application/vnd.acucobol": [".acu"], "application/vnd.acucorp": [".acutc", ".atc"], "application/vnd.adobe.air-application-installer-package+zip": [".air"], "application/vnd.adobe.flash.movie": [".spl", ".swf"], "application/vnd.adobe.formscentral.fcdt": [".fcdt"], "application/vnd.adobe.fxp": [".fxp", ".fxpl"], "application/vnd.adobe.xdp+xml": [".xdp"], "application/vnd.adobe.xfdf": [".xfdf"], "application/vnd.ahead.space": [".ahead"], "application/vnd.airzip.filesecure.azf": [".azf"], "application/vnd.airzip.filesecure.azs": [".azs"], "application/vnd.amazon.ebook": [".azw"], "application/vnd.amazon.mobi8-ebook": [".azw3", ".kfx"], "application/vnd.americandynamics.acc": [".acc"], "application/vnd.amiga.ami": [".ami"], "application/vnd.android.package-archive": [".apk"], "application/vnd.anser-web-certificate-issue-initiation": [".cii"], "application/vnd.anser-web-funds-transfer-initiation": [".fti"], "application/vnd.antix.game-component": [".atx"], "application/vnd.appimage": [".appimage"], "application/vnd.apple.installer+xml": [".mpkg"], "application/vnd.apple.mpegurl": [".m3u8"], "application/vnd.apple.numbers": [".numbers"], "application/vnd.apple.pages": [".pages"], "application/vnd.apple.pkpass": [".pkpass"], "application/vnd.aristanetworks.swi": [".swi"], "application/vnd.astraea-software.iota": [".iota"], "application/vnd.audiograph": [".aep"], "application/vnd.blueice.multipass": [".mpm"], "application/vnd.bmi": [".bmi"], "application/vnd.businessobjects": [".rep"], "application/vnd.chemdraw+xml": [".cdxml"], "application/vnd.chess-pgn": [".pgn"], "application/vnd.chipnuts.karaoke-mmd": [".mmd"], "application/vnd.cinderella": [".cdy"], "application/vnd.claymore": [".cla"], "application/vnd.cloanto.rp9": [".rp9"], "application/vnd.clonk.c4group": [".c4d", ".c4f", ".c4g", ".c4p", ".c4u"], "application/vnd.cluetrust.cartomobile-config": [".c11amc"], "application/vnd.cluetrust.cartomobile-config-pkg": [".c11amz"], "application/vnd.coffeescript": [".coffee"], "application/vnd.comicbook+zip": [".cbz"], "application/vnd.comicbook-rar": [".cbr"], "application/vnd.commonspace": [".csp"], "application/vnd.contact.cmsg": [".cdbcmsg"], "application/vnd.corel-draw": [".cdr"], "application/vnd.cosmocaller": [".cmc"], "application/vnd.crick.clicker": [".clkx"], "application/vnd.crick.clicker.keyboard": [".clkk"], "application/vnd.crick.clicker.palette": [".clkp"], "application/vnd.crick.clicker.template": [".clkt"], "application/vnd.crick.clicker.wordbank": [".clkw"], "application/vnd.criticaltools.wbs+xml": [".wbs"], "application/vnd.ctc-posml": [".pml"], "application/vnd.cups-ppd": [".ppd"], "application/vnd.curl.car": [".car"], "application/vnd.curl.pcurl": [".pcurl"], "application/vnd.dart": [".dart"], "application/vnd.data-vision.rdz": [".rdz"], "application/vnd.dbf": [".dbf"], "application/vnd.debian.binary-package": [".deb", ".udeb"], "application/vnd.dece.data": [".uvd", ".uvf", ".uvvd", ".uvvf"], "application/vnd.dece.ttml+xml": [".uvt", ".uvvt"], "application/vnd.dece.unspecified": [".uvvx", ".uvx"], "application/vnd.dece.zip": [".uvvz", ".uvz"], "application/vnd.denovo.fcselayout-link": [".fe_launch"], "application/vnd.dna": [".dna"], "application/vnd.dolby.mlp": [".mlp"], "application/vnd.dpgraph": [".dpg"], "application/vnd.dreamfactory": [".dfac"], "application/vnd.ds-keypoint": [".kpxx"], "application/vnd.dvb.ait": [".ait"], "application/vnd.dvb.service": [".svc"], "application/vnd.dynageo": [".geo"], "application/vnd.ecowin.chart": [".mag"], "application/vnd.efi.img": [".img", ".raw-disk-image"], "application/vnd.efi.iso": [".iso", ".iso9660"], "application/vnd.emusic-emusic_package": [".emp"], "application/vnd.enliven": [".nml"], "application/vnd.epson.esf": [".esf"], "application/vnd.epson.msf": [".msf"], "application/vnd.epson.quickanime": [".qam"], "application/vnd.epson.salt": [".slt"], "application/vnd.epson.ssf": [".ssf"], "application/vnd.eszigno3+xml": [".es3", ".et3"], "application/vnd.ezpix-album": [".ez2"], "application/vnd.ezpix-package": [".ez3"], "application/vnd.fdf": [".fdf"], "application/vnd.fdsn.mseed": [".mseed"], "application/vnd.fdsn.seed": [".dataless", ".seed"], "application/vnd.flatpak": [".flatpak", ".xdgapp"], "application/vnd.flatpak.ref": [".flatpakref"], "application/vnd.flatpak.repo": [".flatpakrepo"], "application/vnd.flographit": [".gph"], "application/vnd.fluxtime.clip": [".ftc"], "application/vnd.framemaker": [".book", ".fm", ".frame", ".maker"], "application/vnd.frogans.fnc": [".fnc"], "application/vnd.frogans.ltf": [".ltf"], "application/vnd.fsc.weblaunch": [".fsc"], "application/vnd.fujitsu.oasys": [".oas"], "application/vnd.fujitsu.oasys2": [".oa2"], "application/vnd.fujitsu.oasys3": [".oa3"], "application/vnd.fujitsu.oasysgp": [".fg5"], "application/vnd.fujitsu.oasysprs": [".bh2"], "application/vnd.fujixerox.ddd": [".ddd"], "application/vnd.fujixerox.docuworks": [".xdw"], "application/vnd.fujixerox.docuworks.binder": [".xbd"], "application/vnd.fuzzysheet": [".fzs"], "application/vnd.genomatix.tuxedo": [".txd"], "application/vnd.geogebra.file": [".ggb"], "application/vnd.geogebra.tool": [".ggt"], "application/vnd.geometry-explorer": [".gex", ".gre"], "application/vnd.geonext": [".gxt"], "application/vnd.geoplan": [".g2w"], "application/vnd.geospace": [".g3w"], "application/vnd.gmx": [".gmx"], "application/vnd.google-earth.kml+xml": [".kml"], "application/vnd.google-earth.kmz": [".kmz"], "application/vnd.grafeq": [".gqf", ".gqs"], "application/vnd.groove-account": [".gac"], "application/vnd.groove-help": [".ghf"], "application/vnd.groove-identity-message": [".gim"], "application/vnd.groove-injector": [".grv"], "application/vnd.groove-tool-message": [".gtm"], "application/vnd.groove-tool-template": [".tpl"], "application/vnd.groove-vcard": [".vcg"], "application/vnd.hal+xml": [".hal"], "application/vnd.handh-slimeld-entertainment+xml": [".zmm"], "application/vnd.hbci": [".hbci"], "application/vnd.hhe.lesson-player": [".les"], "application/vnd.hp-hpgl": [".hpgl"], "application/vnd.hp-hpid": [".hpid"], "application/vnd.hp-hps": [".hps"], "application/vnd.hp-jlyt": [".jlt"], "application/vnd.hp-pcl": [".pcl"], "application/vnd.hp-pclxl": [".pclxl"], "application/vnd.hydrostatix.sof-data": [".sfd-hdstx"], "application/vnd.ibm.minipay": [".mpy"], "application/vnd.ibm.modcap": [".afp", ".list3820", ".listafp"], "application/vnd.ibm.rights-management": [".irm"], "application/vnd.ibm.secure-container": [".sc"], "application/vnd.iccprofile": [".icc", ".icm"], "application/vnd.igloader": [".igl"], "application/vnd.immervision-ivp": [".ivp"], "application/vnd.immervision-ivu": [".ivu"], "application/vnd.insors.igm": [".igm"], "application/vnd.intercon.formnet": [".xpw", ".xpx"], "application/vnd.intergeo": [".i2g"], "application/vnd.intu.qbo": [".qbo"], "application/vnd.intu.qfx": [".qfx"], "application/vnd.ipunplugged.rcprofile": [".rcprofile"], "application/vnd.irepository.package+xml": [".irp"], "application/vnd.is-xpr": [".xpr"], "application/vnd.isac.fcs": [".fcs"], "application/vnd.jam": [".jam"], "application/vnd.jcp.javame.midlet-rms": [".rms"], "application/vnd.jisp": [".jisp"], "application/vnd.joost.joda-archive": [".joda"], "application/vnd.kahootz": [".ktr", ".ktz"], "application/vnd.kde.karbon": [".karbon"], "application/vnd.kde.kchart": [".chrt"], "application/vnd.kde.kformula": [".kfo"], "application/vnd.kde.kivio": [".flw"], "application/vnd.kde.kontour": [".kon"], "application/vnd.kde.kpresenter": [".kpr", ".kpt"], "application/vnd.kde.kspread": [".ksp"], "application/vnd.kde.kword": [".kwd", ".kwt"], "application/vnd.kenameaapp": [".htke"], "application/vnd.kidspiration": [".kia"], "application/vnd.kinar": [".kne", ".knp"], "application/vnd.koan": [".skd", ".skm", ".skp", ".skt"], "application/vnd.kodak-descriptor": [".sse"], "application/vnd.las.las+xml": [".lasxml"], "application/vnd.llamagraphics.life-balance.desktop": [".lbd"], "application/vnd.llamagraphics.life-balance.exchange+xml": [".lbe"], "application/vnd.lotus-1-2-3": [".123", ".wk1", ".wk3", ".wk4"], "application/vnd.lotus-approach": [".apr"], "application/vnd.lotus-freelance": [".pre"], "application/vnd.lotus-notes": [".nsf"], "application/vnd.lotus-organizer": [".org"], "application/vnd.lotus-screencam": [".scm"], "application/vnd.lotus-wordpro": [".lwp"], "application/vnd.macports.portpkg": [".portpkg"], "application/vnd.mcd": [".mcd"], "application/vnd.medcalcdata": [".mc1"], "application/vnd.mediastation.cdkey": [".cdkey"], "application/vnd.mfer": [".mwf"], "application/vnd.mfmp": [".mfm"], "application/vnd.micrografx.flo": [".flo"], "application/vnd.micrografx.igx": [".igx"], "application/vnd.microsoft.portable-executable": [".cpl", ".dll", ".drv", ".efi", ".exe", ".lib", ".ocx", ".scr", ".sys"], "application/vnd.microsoft.windows.thumbnail-cache": [".ehthumbs.db", ".ehthumbs_vista.db", ".image.db", ".musicthumbs.db", ".thumbs.db", ".tvthumb.db", ".video.db"], "application/vnd.mif": [".mif"], "application/vnd.mobius.daf": [".daf"], "application/vnd.mobius.dis": [".dis"], "application/vnd.mobius.mbk": [".mbk"], "application/vnd.mobius.mqy": [".mqy"], "application/vnd.mobius.msl": [".msl"], "application/vnd.mobius.plc": [".plc"], "application/vnd.mobius.txf": [".txf"], "application/vnd.mophun.application": [".mpn"], "application/vnd.mophun.certificate": [".mpc"], "application/vnd.mozilla.xul+xml": [".xul"], "application/vnd.ms-access": [".mdb"], "application/vnd.ms-artgalry": [".cil"], "application/vnd.ms-asf": [".asf"], "application/vnd.ms-cab-compressed": [".cab"], "application/vnd.ms-excel": [".xla", ".xlc", ".xld", ".xll", ".xlm", ".xls", ".xlt", ".xlw"], "application/vnd.ms-excel.addin.macroEnabled.12": [".xlam"], "application/vnd.ms-excel.sheet.binary.macroEnabled.12": [".xlsb"], "application/vnd.ms-excel.sheet.macroEnabled.12": [".xlsm"], "application/vnd.ms-excel.template.macroEnabled.12": [".xltm"], "application/vnd.ms-htmlhelp": [".chm"], "application/vnd.ms-ims": [".ims"], "application/vnd.ms-lrm": [".lrm"], "application/vnd.ms-officetheme": [".thmx"], "application/vnd.ms-pki.seccat": [".cat"], "application/vnd.ms-pki.stl": [".stl"], "application/vnd.ms-powerpoint": [".pot", ".pps", ".ppt", ".ppz"], "application/vnd.ms-powerpoint.addin.macroEnabled.12": [".ppam"], "application/vnd.ms-powerpoint.presentation.macroEnabled.12": [".pptm"], "application/vnd.ms-powerpoint.slide.macroEnabled.12": [".sldm"], "application/vnd.ms-powerpoint.slideshow.macroEnabled.12": [".ppsm"], "application/vnd.ms-powerpoint.template.macroEnabled.12": [".potm"], "application/vnd.ms-project": [".mpp", ".mpt"], "application/vnd.ms-publisher": [".pub"], "application/vnd.ms-tnef": [".tnef", ".tnf"], "application/vnd.ms-visio.drawing.macroEnabled.main+xml": [".vsdm"], "application/vnd.ms-visio.drawing.main+xml": [".vsdx"], "application/vnd.ms-visio.stencil.macroEnabled.main+xml": [".vssm"], "application/vnd.ms-visio.stencil.main+xml": [".vssx"], "application/vnd.ms-visio.template.macroEnabled.main+xml": [".vstm"], "application/vnd.ms-visio.template.main+xml": [".vstx"], "application/vnd.ms-word.document.macroEnabled.12": [".docm"], "application/vnd.ms-word.template.macroEnabled.12": [".dotm"], "application/vnd.ms-works": [".wcm", ".wdb", ".wks", ".wps", ".xlr"], "application/vnd.ms-wpl": [".wpl"], "application/vnd.ms-xpsdocument": [".xps"], "application/vnd.mseq": [".mseq"], "application/vnd.musician": [".mus"], "application/vnd.muvee.style": [".msty"], "application/vnd.mynfc": [".taglet"], "application/vnd.neurolanguage.nlu": [".nlu"], "application/vnd.nintendo.snes.rom": [".sfc", ".smc"], "application/vnd.nitf": [".nitf", ".ntf"], "application/vnd.noblenet-directory": [".nnd"], "application/vnd.noblenet-sealer": [".nns"], "application/vnd.noblenet-web": [".nnw"], "application/vnd.nokia.n-gage.data": [".ngdat"], "application/vnd.nokia.n-gage.symbian.install": [".n-gage"], "application/vnd.nokia.radio-preset": [".rpst"], "application/vnd.nokia.radio-presets": [".rpss"], "application/vnd.novadigm.edm": [".edm"], "application/vnd.novadigm.edx": [".edx"], "application/vnd.novadigm.ext": [".ext"], "application/vnd.oasis.opendocument.chart": [".odc"], "application/vnd.oasis.opendocument.chart-template": [".otc"], "application/vnd.oasis.opendocument.database": [".odb"], "application/vnd.oasis.opendocument.formula": [".odf"], "application/vnd.oasis.opendocument.formula-template": [".odft"], "application/vnd.oasis.opendocument.graphics": [".odg"], "application/vnd.oasis.opendocument.graphics-flat-xml": [".fodg"], "application/vnd.oasis.opendocument.graphics-template": [".otg"], "application/vnd.oasis.opendocument.image": [".odi"], "application/vnd.oasis.opendocument.image-template": [".oti"], "application/vnd.oasis.opendocument.presentation": [".odp"], "application/vnd.oasis.opendocument.presentation-flat-xml": [".fodp"], "application/vnd.oasis.opendocument.presentation-template": [".otp"], "application/vnd.oasis.opendocument.spreadsheet": [".ods"], "application/vnd.oasis.opendocument.spreadsheet-flat-xml": [".fods"], "application/vnd.oasis.opendocument.spreadsheet-template": [".ots"], "application/vnd.oasis.opendocument.text": [".odt"], "application/vnd.oasis.opendocument.text-flat-xml": [".fodt"], "application/vnd.oasis.opendocument.text-master": [".odm"], "application/vnd.oasis.opendocument.text-template": [".ott"], "application/vnd.oasis.opendocument.text-web": [".oth"], "application/vnd.olpc-sugar": [".xo"], "application/vnd.oma.dd2+xml": [".dd2"], "application/vnd.oma.drm.content": [".dcf", ".dm"], "application/vnd.openofficeorg.extension": [".oxt"], "application/vnd.openxmlformats-officedocument.presentationml.presentation": [".pptx"], "application/vnd.openxmlformats-officedocument.presentationml.slide": [".sldx"], "application/vnd.openxmlformats-officedocument.presentationml.slideshow": [".ppsx"], "application/vnd.openxmlformats-officedocument.presentationml.template": [".potx"], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": [".xlsx"], "application/vnd.openxmlformats-officedocument.spreadsheetml.template": [".xltx"], "application/vnd.openxmlformats-officedocument.wordprocessingml.document": [".docx"], "application/vnd.openxmlformats-officedocument.wordprocessingml.template": [".dotx"], "application/vnd.osgeo.mapguide.package": [".mgp"], "application/vnd.osgi.dp": [".dp"], "application/vnd.osgi.subsystem": [".esa"], "application/vnd.palm": [".oprc", ".pdb", ".pqa"], "application/vnd.pawaafile": [".paw"], "application/vnd.pg.format": [".str"], "application/vnd.pg.osasli": [".ei6"], "application/vnd.picsel": [".efif"], "application/vnd.pmi.widget": [".wg"], "application/vnd.pocketlearn": [".plf"], "application/vnd.powerbuilder6": [".pbd"], "application/vnd.previewsystems.box": [".box"], "application/vnd.proteus.magazine": [".mgz"], "application/vnd.publishare-delta-tree": [".qps"], "application/vnd.pvi.ptid1": [".ptid"], "application/vnd.quark.quarkxpress": [".qwd", ".qwt", ".qxb", ".qxd", ".qxl", ".qxt"], "application/vnd.rar": [".rar"], "application/vnd.realvnc.bed": [".bed"], "application/vnd.recordare.musicxml": [".mxl"], "application/vnd.recordare.musicxml+xml": [".musicxml"], "application/vnd.rig.cryptonote": [".cryptonote"], "application/vnd.rim.cod": [".cod"], "application/vnd.rn-realmedia": [".rm", ".rmj", ".rmm", ".rmx"], "application/vnd.rn-realmedia-vbr": [".rmvb"], "application/vnd.route66.link66+xml": [".link66"], "application/vnd.sailingtracker.track": [".st"], "application/vnd.seemail": [".see"], "application/vnd.sema": [".sema"], "application/vnd.semd": [".semd"], "application/vnd.semf": [".semf"], "application/vnd.shana.informed.formdata": [".ifm"], "application/vnd.shana.informed.formtemplate": [".itp"], "application/vnd.shana.informed.interchange": [".iif"], "application/vnd.shana.informed.package": [".ipk"], "application/vnd.simtech-mindmapper": [".twd", ".twds"], "application/vnd.smaf": [".mmf", ".smaf"], "application/vnd.smart.teacher": [".teacher"], "application/vnd.snap": [".snap"], "application/vnd.solent.sdkm+xml": [".sdkd", ".sdkm"], "application/vnd.spotfire.dxp": [".dxp"], "application/vnd.spotfire.sfs": [".sfs"], "application/vnd.sqlite3": [".sqlite3"], "application/vnd.squashfs": [".sqsh"], "application/vnd.stardivision.calc": [".sdc"], "application/vnd.stardivision.chart": [".sds"], "application/vnd.stardivision.draw": [".sda"], "application/vnd.stardivision.impress": [".sdd"], "application/vnd.stardivision.mail": [".smd"], "application/vnd.stardivision.math": [".smf"], "application/vnd.stardivision.writer": [".sdw", ".vor"], "application/vnd.stardivision.writer-global": [".sgl"], "application/vnd.stepmania.package": [".smzip"], "application/vnd.stepmania.stepchart": [".sm"], "application/vnd.sun.xml.calc": [".sxc"], "application/vnd.sun.xml.calc.template": [".stc"], "application/vnd.sun.xml.draw": [".sxd"], "application/vnd.sun.xml.draw.template": [".std"], "application/vnd.sun.xml.impress": [".sxi"], "application/vnd.sun.xml.impress.template": [".sti"], "application/vnd.sun.xml.math": [".sxm"], "application/vnd.sun.xml.writer": [".sxw"], "application/vnd.sun.xml.writer.global": [".sxg"], "application/vnd.sun.xml.writer.template": [".stw"], "application/vnd.sus-calendar": [".sus", ".susp"], "application/vnd.svd": [".svd"], "application/vnd.symbian.install": [".sis", ".sisx"], "application/vnd.syncml+xml": [".xsm"], "application/vnd.syncml.dm+wbxml": [".bdm"], "application/vnd.syncml.dm+xml": [".xdm"], "application/vnd.tao.intent-module-archive": [".tao"], "application/vnd.tcpdump.pcap": [".cap", ".dmp", ".pcap"], "application/vnd.tmobile-livetv": [".tmo"], "application/vnd.trid.tpt": [".tpt"], "application/vnd.triscape.mxs": [".mxs"], "application/vnd.trueapp": [".tra"], "application/vnd.ufdl": [".ufd", ".ufdl"], "application/vnd.uiq.theme": [".utz"], "application/vnd.umajin": [".umj"], "application/vnd.unity": [".unityweb"], "application/vnd.uoml+xml": [".uoml"], "application/vnd.vcx": [".vcx"], "application/vnd.visio": [".vsd", ".vss", ".vst", ".vsw"], "application/vnd.visionary": [".vis"], "application/vnd.vmware.vmdk": [".vmdk"], "application/vnd.vsf": [".vsf"], "application/vnd.wap.wbxml": [".wbxml"], "application/vnd.wap.wmlc": [".wmlc"], "application/vnd.wap.wmlscriptc": [".wmlsc"], "application/vnd.webturbo": [".wtb"], "application/vnd.wolfram.player": [".nbp"], "application/vnd.wordperfect": [".wp", ".wp4", ".wp5", ".wp6", ".wpd", ".wpp"], "application/vnd.wqd": [".wqd"], "application/vnd.wt.stf": [".stf"], "application/vnd.xara": [".xar"], "application/vnd.xfdl": [".xfdl"], "application/vnd.yamaha.hv-dic": [".hvd"], "application/vnd.yamaha.hv-script": [".hvs"], "application/vnd.yamaha.hv-voice": [".hvp"], "application/vnd.yamaha.openscoreformat": [".osf"], "application/vnd.yamaha.openscoreformat.osfpvg+xml": [".osfpvg"], "application/vnd.yamaha.smaf-audio": [".saf"], "application/vnd.yamaha.smaf-phrase": [".spf"], "application/vnd.yellowriver-custom-menu": [".cmp"], "application/vnd.zul": [".zir", ".zirz"], "application/vnd.zzazz.deck+xml": [".zaz"], "application/voicexml+xml": [".vxml"], "application/wasm": [".wasm"], "application/widget": [".wgt"], "application/winhlp": [".hlp"], "application/wsdl+xml": [".wsdl"], "application/wspolicy+xml": [".wspolicy"], "application/x-7z-compressed": [".7z", ".7z.001"], "application/x-abiword": [".abw", ".abw.crashed", ".abw.gz", ".zabw"], "application/x-ace": [".ace"], "application/x-alz": [".alz"], "application/x-amiga-disk-format": [".adf"], "application/x-amipro": [".sam"], "application/x-aportisdoc": [".pdc"], "application/x-appimage": [".AppImage"], "application/x-apple-diskimage": [".dmg"], "application/x-apple-systemprofiler+xml": [".spx"], "application/x-appleworks-document": [".cwk"], "application/x-applix-spreadsheet": [".as"], "application/x-archive": [".a", ".ar"], "application/x-arj": [".arj"], "application/x-asar": [".asar"], "application/x-asp": [".asp"], "application/x-atari-2600-rom": [".a26"], "application/x-atari-7800-rom": [".a78"], "application/x-atari-lynx-rom": [".lnx"], "application/x-authorware-bin": [".aab", ".u32", ".vox", ".x32"], "application/x-authorware-map": [".aam"], "application/x-authorware-seg": [".aas"], "application/x-awk": [".awk"], "application/x-bat": [".bat"], "application/x-bcpio": [".bcpio"], "application/x-bittorrent": [".torrent"], "application/x-blender": [".BLEND", ".blend", ".blender"], "application/x-blorb": [".blb", ".blorb"], "application/x-bps-patch": [".bps"], "application/x-bsdiff": [".bsdiff"], "application/x-bzdvi": [".dvi.bz2"], "application/x-bzip": [".bz"], "application/x-bzip1-compressed-tar": [".tar.bz", ".tbz"], "application/x-bzip2": [".boz", ".bz2", ".tar.bz2"], "application/x-bzip2-compressed-tar": [".tar.bz2", ".tb2", ".tbz2"], "application/x-bzip3": [".bz3"], "application/x-bzip3-compressed-tar": [".tar.bz3", ".tbz3"], "application/x-bzpdf": [".pdf.bz2"], "application/x-bzpostscript": [".ps.bz2"], "application/x-cb7": [".cb7"], "application/x-cbr": [".cba", ".cbt"], "application/x-ccmx": [".ccmx"], "application/x-cdlink": [".vcd"], "application/x-cdrdao-toc": [".toc"], "application/x-cfs-compressed": [".cfs"], "application/x-chat": [".chat"], "application/x-cisco-vpn-settings": [".pcf"], "application/x-compress": [".Z", ".z"], "application/x-compressed-iso": [".cso"], "application/x-compressed-tar": [".tar.gz", ".tgz"], "application/x-conference": [".nsc"], "application/x-core": [".core", ".core:cs"], "application/x-cpio": [".cpio"], "application/x-cpio-compressed": [".cpio.gz"], "application/x-csh": [".csh"], "application/x-cue": [".cue"], "application/x-dar": [".dar"], "application/x-designer": [".ui"], "application/x-desktop": [".desktop", ".kdelnk"], "application/x-dgc-compressed": [".dgc"], "application/x-dia-diagram": [".dia"], "application/x-dia-shape": [".shape"], "application/x-director": [".cct", ".cst", ".cxt", ".dcr", ".dir", ".dxr", ".fgd", ".swa", ".w3d"], "application/x-discjuggler-cd-image": [".cdi"], "application/x-dmg": [".dmg"], "application/x-docbook+xml": [".docbook"], "application/x-doom": [".wad"], "application/x-dtbncx+xml": [".ncx"], "application/x-dtbook+xml": [".dtb"], "application/x-dtbresource+xml": [".res"], "application/x-dvi": [".dvi"], "application/x-e-theme": [".etheme"], "application/x-egon": [".egon"], "application/x-envoy": [".evy"], "application/x-eris-link+cbor": [".eris"], "application/x-eva": [".eva"], "application/x-excellon": [".drl"], "application/x-fds-disk": [".fds"], "application/x-fictionbook+xml": [".fb2"], "application/x-fishscript": [".fish"], "application/x-flatpak": [".flatpak"], "application/x-fluid": [".fl"], "application/x-font-afm": [".afm"], "application/x-font-bdf": [".bdf"], "application/x-font-ghostscript": [".gsf"], "application/x-font-linux-psf": [".psf"], "application/x-font-pcf": [".pcf.gz", ".pcf.z"], "application/x-font-snf": [".snf"], "application/x-font-speedo": [".spd"], "application/x-font-ttf": [".ttc"], "application/x-font-ttx": [".ttx"], "application/x-font-type1": [".pfa", ".pfb", ".pfm"], "application/x-freearc": [".arc"], "application/x-gameboy-color-rom": [".cgb", ".gbc"], "application/x-gameboy-rom": [".gb", ".sgb"], "application/x-gamegear-rom": [".gg"], "application/x-gba-rom": [".agb", ".gba"], "application/x-gca-compressed": [".gca"], "application/x-gd-rom-cue": [".gdi"], "application/x-gdscript": [".gd"], "application/x-genesis-32x-rom": [".32x", ".mdx"], "application/x-genesis-rom": [".gen", ".sgd"], "application/x-gerber-job": [".gbrjob"], "application/x-gettext-translation": [".gmo", ".mo"], "application/x-glade": [".glade"], "application/x-glulx": [".ulx"], "application/x-gnucash": [".gnc", ".gnucash", ".xac"], "application/x-gnumeric": [".gnumeric"], "application/x-gnuplot": [".gnuplot", ".gp", ".gplt"], "application/x-go-sgf": [".sgf"], "application/x-godot-project": [".project.godot"], "application/x-godot-resource": [".tres"], "application/x-godot-scene": [".escn", ".scn", ".tscn"], "application/x-godot-shader": [".gdshader"], "application/x-gramps-xml": [".gramps"], "application/x-graphite": [".gra"], "application/x-gtar": [".gtar"], "application/x-gz-font-linux-psf": [".psf.gz"], "application/x-gzdvi": [".dvi.gz"], "application/x-gzpdf": [".pdf.gz"], "application/x-gzpostscript": [".ps.gz"], "application/x-hdf": [".h4", ".hdf", ".hdf4", ".hdf5"], "application/x-hdf5": [".h5"], "application/x-hfe-floppy-image": [".hfe"], "application/x-hwp": [".hwp"], "application/x-hwt": [".hwt"], "application/x-ica": [".ica"], "application/x-ini": [".ini"], "application/x-install-instructions": [".install"], "application/x-ips-patch": [".ips"], "application/x-ipynb+json": [".ipynb"], "application/x-iso9660-image": [".iso"], "application/x-it87": [".it87"], "application/x-java": [".java"], "application/x-java-jce-keystore": [".jceks"], "application/x-java-jnlp-file": [".jnlp"], "application/x-java-keystore": [".jks", ".ks"], "application/x-java-pack200": [".pack"], "application/x-jbuilder-project": [".jpr", ".jpx"], "application/x-kexi-connectiondata": [".kexic"], "application/x-kexiproject-shortcut": [".kexis"], "application/x-kexiproject-sqlite2": [".kexi"], "application/x-killustrator": [".kil"], "application/x-kpovmodeler": [".kpm"], "application/x-krita": [".kra", ".krz"], "application/x-kugar": [".kud"], "application/x-latex": [".latex"], "application/x-lha": [".lha", ".lzh"], "application/x-lhz": [".lhz"], "application/x-lmdb": [".lmdb"], "application/x-lrzip": [".lrz"], "application/x-lrzip-compressed-tar": [".tar.lrz", ".tlrz"], "application/x-lyx": [".lyx"], "application/x-lz4": [".lz4"], "application/x-lz4-compressed-tar": [".tar.lz4"], "application/x-lzip": [".lz"], "application/x-lzip-compressed-tar": [".tar.lz"], "application/x-lzma": [".lzma"], "application/x-lzma-compressed-tar": [".tar.lzma", ".tlz"], "application/x-lzop": [".lzo"], "application/x-lzpdf": [".pdf.lz"], "application/x-m4": [".m4"], "application/x-mame-chd": [".chd"], "application/x-markaby": [".mab"], "application/x-mie": [".mie"], "application/x-mimearchive": [".mht", ".mhtml"], "application/x-mobipocket-ebook": [".mobi", ".prc"], "application/x-modrinth-modpack+zip": [".mrpack"], "application/x-mpegurl": [".m3u"], "application/x-ms-application": [".application"], "application/x-ms-shortcut": [".lnk"], "application/x-ms-wim": [".swm", ".wim"], "application/x-ms-wmd": [".wmd"], "application/x-ms-wmz": [".wmz"], "application/x-ms-xbap": [".xbap"], "application/x-msbinder": [".obd"], "application/x-mscardfile": [".crd"], "application/x-msclip": [".clp"], "application/x-msdownload": [".com", ".dll", ".exe", ".msi"], "application/x-msmediaview": [".m13", ".m14", ".mvb"], "application/x-msmetafile": [".emf", ".emz", ".wmf"], "application/x-msmoney": [".mny"], "application/x-msschedule": [".scd"], "application/x-msterminal": [".trm"], "application/x-mswinurl": [".url"], "application/x-mswrite": [".wri"], "application/x-msx-rom": [".msx"], "application/x-n64-rom": [".n64", ".v64", ".z64"], "application/x-navi-animation": [".ani"], "application/x-neo-geo-pocket-color-rom": [".ngc"], "application/x-neo-geo-pocket-rom": [".ngp"], "application/x-nes-rom": [".nes", ".nez", ".unf", ".unif"], "application/x-netcdf": [".cdf", ".nc"], "application/x-nintendo-3ds-executable": [".3dsx"], "application/x-nintendo-3ds-rom": [".3ds", ".cci"], "application/x-nintendo-ds-rom": [".nds"], "application/x-nintendo-nes-rom": [".nes"], "application/x-nintendo-snes-rom": [".snes"], "application/x-nintendo64-rom": [".n64"], "application/x-nuscript": [".nu"], "application/x-nzb": [".nzb"], "application/x-object": [".mod", ".o"], "application/x-oleo": [".oleo"], "application/x-openvpn-profile": [".openvpn", ".ovpn"], "application/x-openzim": [".zim"], "application/x-pagemaker": [".p65", ".pm", ".pm6", ".pmd"], "application/x-pak": [".pak"], "application/x-par2": [".PAR2", ".par2"], "application/x-partial-download": [".crdownload", ".part", ".wkdownload"], "application/x-pc-engine-rom": [".pce"], "application/x-perf-data": [".perf.data", ".perf.data:cs"], "application/x-perl": [".PL", ".al", ".perl", ".pl", ".pod", ".t"], "application/x-php": [".php", ".php3", ".php4", ".php5", ".phps"], "application/x-pkcs7-certificates": [".p7b", ".spc"], "application/x-pkcs7-certreqresp": [".p7r"], "application/x-planperfect": [".pln"], "application/x-pocket-word": [".psw"], "application/x-powershell": [".ps1"], "application/x-profile": [".gmon.out"], "application/x-pw": [".pw"], "application/x-pyspread-bz-spreadsheet": [".pys"], "application/x-pyspread-spreadsheet": [".pysu"], "application/x-python-bytecode": [".pyc", ".pyo"], "application/x-python-code": [".py"], "application/x-qed-disk": [".qed"], "application/x-qemu-disk": [".qcow", ".qcow2"], "application/x-qpress": [".qp"], "application/x-qtiplot": [".qti", ".qti.gz"], "application/x-quattropro": [".wb1", ".wb2", ".wb3"], "application/x-quicktime-media-link": [".qtl"], "application/x-qw": [".qif"], "application/x-rar-compressed": [".rar"], "application/x-raw-disk-image-xz-compressed": [".img.xz", ".raw-disk-image.xz"], "application/x-raw-floppy-disk-image": [".fd", ".qd"], "application/x-research-info-systems": [".ris"], "application/x-rpm": [".rpm"], "application/x-rpm-package": [".rpm"], "application/x-ruby": [".rb"], "application/x-sami": [".sami"], "application/x-sg1000-rom": [".sg"], "application/x-sh": [".sh"], "application/x-shar": [".shar"], "application/x-shared-library-la": [".la"], "application/x-sharedlib": [".so"], "application/x-shellscript": [".sh"], "application/x-shorten": [".shn"], "application/x-siag": [".siag"], "application/x-silverlight-app": [".xap"], "application/x-sms-rom": [".sms"], "application/x-source-rpm": [".spm", ".src.rpm"], "application/x-spss-por": [".por"], "application/x-spss-sav": [".sav", ".zsav"], "application/x-sql": [".sql"], "application/x-sqlite2": [".sqlite2"], "application/x-stuffit": [".sit"], "application/x-stuffitx": [".sitx"], "application/x-subrip": [".srt"], "application/x-sv4cpio": [".sv4cpio"], "application/x-sv4crc": [".sv4crc"], "application/x-t3vm-image": [".t3"], "application/x-t602": [".602"], "application/x-tads": [".gam"], "application/x-tar": [".tar"], "application/x-tarz": [".tar.Z", ".tar.z", ".taz"], "application/x-tcl": [".tcl"], "application/x-tex": [".tex"], "application/x-tex-gf": [".gf"], "application/x-tex-pk": [".pk"], "application/x-tex-tfm": [".tfm"], "application/x-texinfo": [".texi", ".texinfo"], "application/x-tgif": [".obj"], "application/x-theme": [".theme"], "application/x-thomson-cartridge-memo7": [".m7"], "application/x-thomson-cassette": [".k7"], "application/x-thomson-sap-image": [".sap"], "application/x-tiled-tmx": [".tmx"], "application/x-tiled-tsx": [".tsx"], "application/x-trash": [".bak", ".old", ".sik"], "application/x-troff": [".roff", ".tr"], "application/x-troff-man": [".[1-9]", ".man"], "application/x-troff-me": [".me"], "application/x-troff-ms": [".ms"], "application/x-tzo": [".tar.lzo", ".tzo"], "application/x-ufraw": [".ufraw"], "application/x-ustar": [".ustar"], "application/x-vdi-disk": [".vdi"], "application/x-vhd-disk": [".vhd", ".vpc"], "application/x-vhdx-disk": [".vhdx"], "application/x-virtual-boy-rom": [".vb"], "application/x-virtualbox-disk": [".vdi"], "application/x-vmdk-disk": [".vmdk"], "application/x-wais-source": [".src"], "application/x-windows-themepack": [".themepack"], "application/x-wonderswan-color-rom": [".wsc"], "application/x-wonderswan-rom": [".ws"], "application/x-wpg": [".wpg"], "application/x-wwf": [".wwf"], "application/x-x509-ca-cert": [".cert", ".crt", ".der", ".pem"], "application/x-xar": [".xar"], "application/x-xbel": [".xbel"], "application/x-xfig": [".fig"], "application/x-xliff+xml": [".xlf"], "application/x-xpinstall": [".xpi"], "application/x-xz": [".tar.xz", ".xz"], "application/x-xz-compressed-tar": [".tar.xz", ".txz"], "application/x-xzpdf": [".pdf.xz"], "application/x-yaml": [".yaml", ".yml"], "application/x-zip-compressed-fb2": [".fb2.zip"], "application/x-zmachine": [".z1", ".z2", ".z3", ".z4", ".z5", ".z6", ".z7", ".z8"], "application/x-zoo": [".zoo"], "application/x-zpaq": [".zpaq"], "application/x-zstd": [".tar.zst", ".zst"], "application/x-zstd-compressed-tar": [".tar.zst", ".tzst"], "application/x.systemd-confext": [".confext.raw"], "application/x.systemd-sysext": [".sysext.raw"], "application/xaml+xml": [".xaml"], "application/xcap-diff+xml": [".xdf"], "application/xenc+xml": [".xenc"], "application/xhtml+xml": [".xht", ".xhtml"], "application/xliff+xml": [".xliff"], "application/xml": [".rng", ".xbl", ".xml", ".xpdl", ".xsd", ".xsl"], "application/xml-dtd": [".dtd"], "application/xml-external-parsed-entity": [".ent"], "application/xop+xml": [".xop"], "application/xproc+xml": [".xpl"], "application/xslt+xml": [".xslt"], "application/xspf+xml": [".xspf"], "application/xv+xml": [".mxml", ".xhvml", ".xvm", ".xvml"], "application/yaml": [".yaml", ".yml"], "application/yang": [".yang"], "application/yin+xml": [".yin"], "application/zip": [".zip", ".zipx"], "application/zlib": [".zz"], "application/zstd": [".zst"], "audio/3gpp": [".3ga", ".3gp", ".3gpp"], "audio/3gpp2": [".3g2", ".3gpp2"], "audio/AMR": [".amr"], "audio/AMR-WB": [".awb"], "audio/aac": [".aac", ".adts", ".ass"], "audio/ac3": [".ac3"], "audio/adpcm": [".adp"], "audio/ak3g": [".ak3g"], "audio/amr": [".wav"], "audio/amr-wb": [".amw"], "audio/annodex": [".axa"], "audio/basic": [".au", ".snd"], "audio/evrc": [".evc"], "audio/flac": [".flac"], "audio/imelody": [".imy"], "audio/isma": [".isma"], "audio/kr3g": [".k3g"], "audio/m4a": [".m4a"], "audio/mid": [".mid", ".midi"], "audio/midi": [".kar", ".mid", ".midi", ".rmi"], "audio/mobile-xmf": [".mxmf"], "audio/mp2": [".mp2"], "audio/mp4": [".f4a", ".m4a", ".mp4a"], "audio/mpeg": [".m2a", ".m3a", ".mp2a", ".mp3", ".mpga"], "audio/ogg": [".oga", ".ogg"], "audio/opus": [".opus"], "audio/prs.sid": [".psid", ".sid"], "audio/qcelp": [".qcp"], "audio/s3m": [".s3m"], "audio/silk": [".sil"], "audio/usac": [".loas", ".xhe"], "audio/vnd.audible.aax": [".aax"], "audio/vnd.audible.aaxc": [".aaxc"], "audio/vnd.dece.audio": [".uva", ".uvva"], "audio/vnd.digital-winds": [".eol"], "audio/vnd.dra": [".dra"], "audio/vnd.dts": [".dts"], "audio/vnd.dts.hd": [".dtshd"], "audio/vnd.lucent.voice": [".lvp"], "audio/vnd.ms-playready.media.pya": [".pya"], "audio/vnd.nuera.ecelp4800": [".ecelp4800"], "audio/vnd.nuera.ecelp7470": [".ecelp7470"], "audio/vnd.nuera.ecelp9600": [".ecelp9600"], "audio/vnd.rip": [".rip"], "audio/vnd.rn-realaudio": [".ra", ".rax"], "audio/vnd.wave": [".wav"], "audio/wav": [".wav"], "audio/webm": [".weba"], "audio/x- dff": [".dff"], "audio/x-aac": [".aac"], "audio/x-aifc": [".aifc", ".aiffc"], "audio/x-aiff": [".aif", ".aiff"], "audio/x-amzxml": [".amz"], "audio/x-ape": [".ape"], "audio/x-caf": [".caf"], "audio/x-dff": [".dff"], "audio/x-dsf": [".dsf"], "audio/x-flac": [".flac"], "audio/x-gsm": [".gsm"], "audio/x-iriver-pla": [".pla"], "audio/x-it": [".it"], "audio/x-m4b": [".f4b", ".m4b"], "audio/x-m4r": [".m4r"], "audio/x-matroska": [".mka"], "audio/x-minipsf": [".minipsf"], "audio/x-mo3": [".mo3"], "audio/x-mod": [".669", ".m15", ".med", ".mod", ".mtm", ".ult", ".uni"], "audio/x-mpegurl": [".vlc"], "audio/x-ms-asx": [".asx", ".wax", ".wmx", ".wvx"], "audio/x-ms-wax": [".wax"], "audio/x-ms-wma": [".wma"], "audio/x-musepack": [".mp+"], "audio/x-pn-audibleaudio": [".aa"], "audio/x-pn-realaudio-plugin": [".rmp"], "audio/x-psf": [".psf"], "audio/x-psflib": [".psflib"], "audio/x-s3m": [".s3m"], "audio/x-scpls": [".scpls"], "audio/x-speex": [".speex"], "audio/x-stm": [".stm"], "audio/x-tak": [".tak"], "audio/x-tta": [".tta"], "audio/x-voc": [".voc"], "audio/x-wav": [".wav"], "audio/x-wavpack": [".wv", ".wvp"], "audio/x-wavpack-correction": [".wvc"], "audio/x-xi": [".xi"], "audio/x-xm": [".xm"], "audio/x-xmf": [".xmf"], "audio/xm": [".xm"], "chemical/x-cdx": [".cdx"], "chemical/x-cif": [".cif"], "chemical/x-cmdf": [".cmdf"], "chemical/x-cml": [".cml"], "chemical/x-csml": [".csml"], "chemical/x-pdb": [".brk"], "chemical/x-xyz": [".xyz"], "font/eot": [".eot"], "font/font-woff": [".woff"], "font/font-woff2": [".woff2"], "font/open-type": [".otf"], "font/otf": [".otf"], "font/sfnt": [".ttf"], "font/true-type": [".ttf"], "font/ttf": [".ttf"], "font/woff": [".woff"], "font/woff2": [".woff2"], "font/x-font-ttf": [".ttf"], "font/x-font-woff": [".woff"], "font/x-font-woff2": [".woff2"], "image/apng": [".apng", ".png"], "image/astc": [".astc"], "image/avif": [".avif", ".avifs"], "image/bmp": [".bmp", ".dib"], "image/cgm": [".cgm"], "image/emf": [".emf"], "image/g3fax": [".g3"], "image/gif": [".gif"], "image/heic": [".heic"], "image/heif": [".heif", ".hif"], "image/ief": [".ief"], "image/jp2": [".jp2", ".jpg2"], "image/jpeg": [".jfif", ".jpe", ".jpeg", ".jpg"], "image/jpg": [".jpg"], "image/jpm": [".jpgm", ".jpm"], "image/jpx": [".jpf"], "image/jxl": [".jxl"], "image/jxr": [".hdp", ".jxr", ".wdp"], "image/ktx": [".ktx"], "image/ktx2": [".ktx2"], "image/openraster": [".ora"], "image/png": [".png"], "image/prs.btif": [".btif"], "image/qoi": [".qoi"], "image/rle": [".rle"], "image/sgi": [".sgi"], "image/svg+xml": [".svg", ".svgz"], "image/svg+xml-compressed": [".svg.gz"], "image/tiff": [".tif", ".tiff"], "image/x-tiff": [".tif", ".tiff"], "image/vnd.adobe.photoshop": [".psd"], "image/vnd.dece.graphic": [".uvg", ".uvi", ".uvvg", ".uvvi"], "image/vnd.djvu": [".djv", ".djvu"], "image/vnd.dvb.subtitle": [".sub"], "image/vnd.dwg": [".dwg"], "image/vnd.dxf": [".dxf"], "image/vnd.fastbidsheet": [".fbs"], "image/vnd.fpx": [".fpx"], "image/vnd.fst": [".fst"], "image/vnd.fujixerox.edmics-mmr": [".mmr"], "image/vnd.fujixerox.edmics-rlc": [".rlc"], "image/vnd.microsoft.icon": [".ico"], "image/vnd.ms-modi": [".mdi"], "image/vnd.net-fpx": [".npx"], "image/vnd.rn-realpix": [".rp"], "image/vnd.wap.wbmp": [".wbmp"], "image/vnd.xiff": [".xif"], "image/vnd.zbrush.pcx": [".pcx"], "image/webp": [".webp"], "image/wmf": [".wmf"], "image/x-3ds": [".3ds"], "image/x-adobe-dng": [".dng"], "image/x-applix-graphics": [".ag"], "image/x-bzeps": [".eps.bz2", ".epsf.bz2", ".epsi.bz2"], "image/x-canon-cr2": [".cr2"], "image/x-canon-cr3": [".cr3"], "image/x-canon-crw": [".crw"], "image/x-cmu-raster": [".ras"], "image/x-cmx": [".cmx"], "image/x-compressed-xcf": [".xcf.bz2", ".xcf.gz"], "image/x-dds": [".dds"], "image/x-eps": [".epsf", ".epsi"], "image/x-exr": [".exr"], "image/x-freehand": [".fh", ".fh4", ".fh5", ".fh7", ".fhc"], "image/x-fuji-raf": [".raf"], "image/x-gimp-gbr": [".gbr"], "image/x-gimp-gih": [".gih"], "image/x-gimp-pat": [".pat"], "image/x-gnome-xcf": [".xcf"], "image/x-gzeps": [".eps.gz", ".epsf.gz", ".epsi.gz"], "image/x-icns": [".icns"], "image/x-icon": [".ico"], "image/x-ilbm": [".iff", ".ilbm", ".lbm"], "image/x-jng": [".jng"], "image/x-jp2-codestream": [".j2c", ".j2k", ".jpc"], "image/x-kodak-dcr": [".dcr"], "image/x-kodak-k25": [".k25"], "image/x-kodak-kdc": [".kdc"], "image/x-lwo": [".lwo", ".lwob"], "image/x-lws": [".lws"], "image/x-macpaint": [".pntg"], "image/x-minolta-mrw": [".mrw"], "image/x-msod": [".msod"], "image/x-nikon-nef": [".nef"], "image/x-nikon-nrw": [".nrw"], "image/x-olympus-orf": [".orf"], "image/x-panasonic-rw": [".raw"], "image/x-panasonic-rw2": [".rw2"], "image/x-pcx": [".pcx"], "image/x-pentax-pef": [".pef"], "image/x-photo-cd": [".pcd"], "image/x-pict": [".pct", ".pic", ".pict", ".pict1", ".pict2"], "image/x-portable-anymap": [".pnm"], "image/x-portable-bitmap": [".pbm"], "image/x-portable-graymap": [".pgm"], "image/x-portable-pixmap": [".ppm"], "image/x-quicktime": [".qtif"], "image/x-rgb": [".rgb"], "image/x-sgi": [".sgi"], "image/x-sigma-x3f": [".x3f"], "image/x-skencil": [".sk", ".sk1"], "image/x-sony-arw": [".arw"], "image/x-sony-sr2": [".sr2"], "image/x-sony-srf": [".srf"], "image/x-sun-raster": [".sun"], "image/x-tga": [".icb", ".tga", ".tpic", ".vda"], "image/x-win-bitmap": [".cur"], "image/x-xbitmap": [".xbm"], "image/x-xcf": [".xcf"], "image/x-xpixmap": [".xpm"], "image/x-xwindowdump": [".xwd"], "message/rfc822": [".eml", ".mime"], "message/x-gnu-rmail": [".rmail"], "model/3mf": [".3mf"], "model/gltf+json": [".gltf"], "model/gltf-binary": [".glb"], "model/iges": [".iges", ".igs"], "model/mesh": [".mesh", ".msh", ".silo"], "model/mtl": [".mtl"], "model/obj": [".obj"], "model/stl": [".stl"], "model/vnd.collada+xml": [".dae"], "model/vnd.dwf": [".dwf"], "model/vnd.gdl": [".gdl"], "model/vnd.gtw": [".gtw"], "model/vnd.mts": [".mts"], "model/vnd.vtu": [".vtu"], "model/vrml": [".vrm", ".vrml", ".wrl"], "model/x3d+binary": [".x3db", ".x3dbz"], "model/x3d+vrml": [".x3dv", ".x3dvz"], "model/x3d+xml": [".x3d", ".x3dz"], "text/cache-manifest": [".appcache", ".manifest"], "text/calendar": [".ics", ".ifb"], "text/css": [".css"], "text/csv": [".csv"], "text/csv-schema": [".csvs"], "text/html": [".html", ".htm"], "text/javascript": [".jsm", ".mjs"], "text/jscript.encode": [".jse"], "text/julia": [".jl"], "text/markdown": [".markdown", ".md", ".mkd"], "text/n3": [".n3"], "text/org": [".org"], "text/plain": [".conf", ".def", ".in", ".list", ".log", ".text", ".txt"], "text/prs.lines.tag": [".dsc"], "text/richtext": [".rtx"], "text/rust": [".rs"], "text/sgml": [".sgm", ".sgml"], "text/spreadsheet": [".slk", ".sylk"], "text/tab-separated-values": [".tsv"], "text/tcl": [".tk"], "text/troff": [".troff"], "text/turtle": [".ttl"], "text/uri-list": [".uri", ".uris", ".urls"], "text/vbscript": [".vbs"], "text/vbscript.encode": [".vbe"], "text/vcard": [".gcrd", ".vcard", ".vct"], "text/vnd.curl": [".curl"], "text/vnd.curl.dcurl": [".dcurl"], "text/vnd.curl.mcurl": [".mcurl"], "text/vnd.curl.scurl": [".scurl"], "text/vnd.familysearch.gedcom": [".ged", ".gedcom"], "text/vnd.fly": [".fly"], "text/vnd.fmi.flexstor": [".flx"], "text/vnd.graphviz": [".gv"], "text/vnd.in3d.3dml": [".3dml"], "text/vnd.in3d.spot": [".spot"], "text/vnd.rn-realtext": [".rt"], "text/vnd.senx.warpscript": [".mc2"], "text/vnd.sun.j2me.app-descriptor": [".jad"], "text/vnd.trolltech.linguist": [".ts"], "text/vnd.wap.wml": [".wml"], "text/vnd.wap.wmlscript": [".wmls"], "text/vtt": [".vtt"], "text/x-adasrc": [".adb", ".ads"], "text/x-asm": [".asm", ".s"], "text/x-authors": [".authors"], "text/x-basic": [".bas"], "text/x-bibtex": [".bib"], "text/x-blueprint": [".blp"], "text/x-c": [".c", ".cc", ".cpp", ".cxx", ".dic", ".h", ".hh"], "text/x-c++": [".cc", ".cpp", ".hpp"], "text/x-c++hdr": [".h++", ".hp", ".hpp", ".hxx"], "text/x-c++src": [".C", ".c++"], "text/x-changelog": [".changelog"], "text/x-cmake": [".cmake"], "text/x-cobol": [".cbl", ".cob"], "text/x-common-lisp": [".asd", ".fasl", ".lisp", ".ros"], "text/x-component": [".htc"], "text/x-copying": [".copying"], "text/x-credits": [".credits"], "text/x-crystal": [".cr"], "text/x-csharp": [".cs"], "text/x-csrc": [".c"], "text/x-dbus-service": [".service"], "text/x-dcl": [".dcl"], "text/x-devicetree-source": [".dtsi"], "text/x-dsl": [".dsl"], "text/x-dsrc": [".d", ".di"], "text/x-eiffel": [".e", ".eif"], "text/x-elixir": [".ex", ".exs"], "text/x-emacs-lisp": [".el"], "text/x-erlang": [".erl"], "text/x-fortran": [".f", ".f77", ".f90", ".f95", ".for"], "text/x-gcode-gx": [".gx"], "text/x-genie": [".gs"], "text/x-gettext-translation": [".po"], "text/x-gherkin": [".feature"], "text/x-go": [".go"], "text/x-google-video-pointer": [".gvp"], "text/x-gradle": [".gradle"], "text/x-groovy": [".groovy", ".gsh", ".gvy", ".gy"], "text/x-haskell": [".hs"], "text/x-iMelody": [".ime"], "text/x-idl": [".idl"], "text/x-iptables": [".iptables"], "text/x-java": [".java"], "text/x-java-source": [".java"], "text/x-kaitai-struct": [".ksy"], "text/x-kotlin": [".kt"], "text/x-ldif": [".ldif"], "text/x-lilypond": [".ly"], "text/x-literate-haskell": [".lhs"], "text/x-log": [".log"], "text/x-lua": [".lua"], "text/x-makefile": [".mak", ".mk"], "text/x-matlab": [".m"], "text/x-moc": [".moc"], "text/x-mof": [".mof"], "text/x-mpl2": [".mpl"], "text/x-mrml": [".mrl", ".mrml"], "text/x-ms-regedit": [".reg"], "text/x-mup": [".mup", ".not"], "text/x-nfo": [".nfo"], "text/x-nim": [".nim"], "text/x-nimscript": [".nimble", ".nims"], "text/x-objc++src": [".mm"], "text/x-ocaml": [".ml", ".mli"], "text/x-ocl": [".ocl"], "text/x-ooc": [".ooc"], "text/x-opencl-src": [".cl"], "text/x-opml": [".opml"], "text/x-pascal": [".p", ".pas"], "text/x-patch": [".diff", ".patch"], "text/x-python": [".py", ".pyx", ".wsgi"], "text/x-python3": [".py3", ".py3x", ".pyi"], "text/x-qml": [".qml", ".qmlproject", ".qmltypes"], "text/x-reject": [".rej"], "text/x-rpm-spec": [".spec"], "text/x-rst": [".rst"], "text/x-rust": [".rs"], "text/x-sagemath": [".sage"], "text/x-sass": [".sass"], "text/x-scala": [".scala"], "text/x-scheme": [".ss"], "text/x-scons": [".sconscript", ".sconstruct"], "text/x-script.python": [".py"], "text/x-scss": [".scss"], "text/x-setext": [".etx"], "text/x-sfv": [".sfv"], "text/x-sgml": [".sgml"], "text/x-ssa": [".ssa"], "text/x-svhdr": [".svh"], "text/x-svsrc": [".sv"], "text/x-systemd-unit": [".automount", ".device", ".mount", ".path", ".scope", ".slice", ".socket", ".swap", ".target", ".timer"], "text/x-tex": [".cls", ".dtx", ".ins", ".ltx", ".sty"], "text/x-texinfo": [".tex"], "text/x-todo-txt": [".todo.txt"], "text/x-twig": [".twig"], "text/x-txt2tags": [".t2t"], "text/x-typst": [".typ"], "text/x-uil": [".uil"], "text/x-uuencode": [".uu", ".uue"], "text/x-vala": [".vala", ".vapi"], "text/x-vcalendar": [".vcs"], "text/x-vcard": [".vcf"], "text/x-verilog": [".v"], "text/x-vhdl": [".vhdl"], "text/x-xmi": [".xmi"], "text/x-xslfo": [".fo", ".xslfo"], "text/x.gcode": [".gcode"], "text/xml": [".xml"], "video/3gpp": [".3gp"], "video/3gpp2": [".3gp2"], "video/annodex": [".axv"], "video/dv": [".dv"], "video/h261": [".h261"], "video/h263": [".h263"], "video/h264": [".h264"], "video/jpeg": [".jpgv"], "video/jpm": [".jpm"], "video/mj2": [".mj2", ".mjp2"], "video/mp2t": [".bdmv", ".clpi", ".cpi", ".m2t", ".m2ts", ".mpls"], "video/mp4": [".lrv", ".mp4", ".mp4v", ".mpg4"], "video/mpeg": [".m1v", ".m2v", ".mpe", ".mpeg", ".mpg"], "video/ogg": [".ogv"], "video/quicktime": [".moov", ".mov", ".qt", ".qtvr"], "video/vnd.avi": [".avf", ".avi", ".divx"], "video/vnd.dece.hd": [".uvh", ".uvvh"], "video/vnd.dece.mobile": [".uvm", ".uvvm"], "video/vnd.dece.pd": [".uvp", ".uvvp"], "video/vnd.dece.sd": [".uvs", ".uvvs"], "video/vnd.dece.video": [".uvv", ".uvvv"], "video/vnd.dvb.file": [".dvb"], "video/vnd.fvt": [".fvt"], "video/vnd.mpegurl": [".m1u", ".m4u", ".mxu"], "video/vnd.ms-playready.media.pyv": [".pyv"], "video/vnd.radgamettools.bink": [".bik", ".bk2"], "video/vnd.radgamettools.smacker": [".smk"], "video/vnd.rn-realvideo": [".rv", ".rvx"], "video/vnd.uvvu.mp4": [".uvu", ".uvvu"], "video/vnd.vivo": [".viv", ".vivo"], "video/vnd.youtube.yt": [".yt"], "video/webm": [".webm"], "video/x-anim": [".anim[1-9j]"], "video/x-f4v": [".f4v"], "video/x-fli": [".fli"], "video/x-flic": [".flc"], "video/x-flv": [".flv"], "video/x-javafx": [".fxm"], "video/x-m4v": [".m4v"], "video/x-matroska": [".mk3d", ".mks", ".mkv"], "video/x-mjpeg": [".mjpeg", ".mjpg"], "video/x-mng": [".mng"], "video/x-ms-asf": [".asf"], "video/x-ms-vob": [".vob"], "video/x-ms-wm": [".wm"], "video/x-ms-wmv": [".wmv"], "video/x-ms-wmx": [".wmx"], "video/x-ms-wvx": [".wvx"], "video/x-msvideo": [".avi"], "video/x-nsv": [".nsv"], "video/x-ogm+ogg": [".ogm"], "video/x-sgi-movie": [".movie"], "video/x-smv": [".smv"], "x-conference/x-cooltalk": [".ice"], "x-epoc/x-sisx-app": [".sisx"]}
PY_KEYWORDS: Final[frozenset[str]] = frozenset([*keyword.kwlist, *keyword.softkwlist, *dir(builtins), "self", "cls"])
FONTEXT: Final[frozenset[str]] = frozenset({".bdf", ".cid", ".dfont", ".eot", ".fon", ".otc", ".otf", ".pcf", ".pfa", ".pfb", ".pk", ".sfd", ".svg", ".ttc", ".ttf", ".woff", ".woff2"})
STDLIB: Final[frozenset[str]] = frozenset({"abc", "argparse", "array", "ast", "asyncio", "base64", "bisect", "builtins", "bz2", "calendar", "cmath", "cmd", "code", "codecs", "codeop", "collections", "colorsys", "compileall", "concurrent", "configparser", "contextlib", "contextvars", "copy", "copyreg", "cProfile", "crypt", "csv", "ctypes", "curses", "dataclasses", "datetime", "dbm", "decimal", "difflib", "dis", "distutils", "doctest", "email", "encodings", "ensurepip", "enum", "errno", "faulthandler", "fcntl", "filecmp", "fileinput", "fnmatch", "fractions", "ftplib", "functools", "gc", "getopt", "getpass", "gettext", "glob", "graphlib", "grp", "gzip", "hashlib", "heapq", "hmac", "html", "http", "idlelib", "imaplib", "imghdr", "imp", "importlib", "inspect", "io", "ipaddress", "itertools", "json", "keyword", "lib2to3", "linecache", "locale", "logging", "lzma", "mailbox", "mailcap", "marshal", "math", "mimetypes", "mmap", "modulefinder", "multiprocessing", "netrc", "nis", "nntplib", "numbers", "operator", "optparse", "os", "ossaudiodev", "parser", "pathlib", "pdb", "pickle", "pickletools", "pipes", "pkgutil", "platform", "plistlib", "poplib", "posix", "posixpath", "pprint", "profile", "pstats", "pty", "pwd", "py_compile", "pyclbr", "pydoc", "queue", "quopri", "random", "re", "readline", "reprlib", "resource", "rlcompleter", "runpy", "sched", "secrets", "select", "selectors", "shelve", "shlex", "shutil", "signal", "site", "smtpd", "smtplib", "sndh-slimdr", "socket", "socketserver", "spwd", "sqlite3", "ssl", "stat", "statistics", "string", "stringprep", "struct", "subprocess", "sunau", "symtable", "sys", "sysconfig", "syslog", "tabnanny", "tarfile", "telnetlib", "tempfile", "termios", "test", "textwrap", "threading", "time", "timeit", "tkinter", "token", "tokenize", "trace", "traceback", "tracemalloc", "tty", "turtle", "turtledemo", "types", "typing", "typing_extensions", "unicodedata", "unittest", "urllib", "uu", "uuid", "venv", "warnings", "wave", "weakref", "webbrowser", "winreg", "winsound", "wsgiref", "xdrlib", "xml", "xmlrpc", "zipapp", "zipfile", "zipimport", "zlib", "zoneinfo"})
SKIP_DIRS: Final[frozenset[str]] = frozenset({".cache", ".git", ".hg", ".idea", ".mypy_cache", ".nox", ".pytest_cache", ".ropeproject", ".ruff_cache", ".svn", ".tox", ".vscode", "__pycache__"})
THRESHOLD: int = 2_097_152
SDCARD: str = "/sdcard"
EMULATED: str = "/storage/emulated/0"
MAX_WORKERS: int = 4
CHUNK_SIZE: int = 32768
BUILTIN_NAMES: frozenset[str] = frozenset({"print", "len", "range", "str", "int", "float", "list", "dict", "set", "tuple", "bool", "bytes", "bytearray", "object", "type", "super", "property", "classmethod", "staticmethod", "open", "input", "enumerate", "zip", "map", "filter", "sorted", "reversed", "sum", "min", "max", "all", "any", "abs", "round", "pow", "divmod", "hex", "oct", "bin", "ord", "chr", "ascii", "repr", "format", "hash", "id", "isinstance", "issubclass", "callable", "iter", "next", "compile", "eval", "exec", "globals", "locals", "vars", "dir", "help", "getattr", "setattr", "delattr", "hasattr", "Exception", "BaseException", "ValueError", "TypeError", "RuntimeError", "KeyError", "IndexError", "AttributeError", "NameError", "IOError", "OSError", "ImportError", "ModuleNotFoundError", "StopIteration", "GeneratorExit", "KeyboardInterrupt", "SystemExit", "NotImplemented", "Ellipsis", "None", "True", "False", "__name__", "__doc__", "__package__", "__file__", "__cached__", "__loader__", "__spec__", "self", "cls"})
PROTOCOLS: set[str] = {"http", "https"}
BOLD: str = "\x1b[1m"
GREEN: str = "\x1b[32m"
YELLOW: str = "\x1b[33m"
CYAN: str = "\x1b[36m"
RED: str = "\x1b[31m"
RESET: str = "\x1b[0m"
DIM: str = "\x1b[2m"
BLUE: str = "\x1b[34m"
_NORMALIZE_RE: re.Pattern[str] = re.compile(r"[-_.]+")
_COUNTER_RE: re.Pattern[str] = re.compile(r"(?:_\d+)+$")
_FILENAME_TABLE: dict[int, str] = dict.fromkeys(range(32), "_") | {ord(c): "_" for c in '<>:"/\\|?*'}
_NON_PRINTABLE: bytes = bytes(range(32)) + bytes(range(127, 256))
_MULTIPART_PREFIXES: frozenset[str] = frozenset({".tar", ".min", ".bundle", ".log", ".spec", ".test", ".d", ".module"})
_ARCHIVE_COMPRESSION: frozenset[str] = frozenset({".gz", ".xz", ".bz2", ".zst", ".lz"})
_AGE_UNITS: tuple[tuple[str, int], ...] = (("y", 31536000), ("m", 2592000), ("d", 86400), ("h", 3600), ("min", 60), ("sec", 1))
_GLOB_CHARS: frozenset[str] = frozenset("*?[")
_UTF8_BOM: bytes = b"\xef\xbb\xbf"
DEFAULT_ALPHABET = ascii_letters + digits
TARGET_SCRIPTS = re.compile(
    r"[\u0400-\u052F\u2DE0-\u2DFF\uA640-\uA69F\u1C80-\u1C8F"
    r"\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF"
    r"\u3040-\u30FF\u31F0-\u31FF"
    r"\uAC00-\uD7AF\u1100-\u11FF\u3130-\u318F"
    r"\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]"
)
_ANSI_RE = re.compile(
    r"\x1B"
    r"(?:"
    r"\[[0-?]*[ -/]*[@-~]"
    r"|\][^\x07\x1B]*(?:\x07|\x1B\\)"
    r"|[PX^_][^\x1B]*\x1B\\"
    r"|[@-Z\\-_]"
    r")"
)
_BACKSPACE_RE = re.compile(r"[^\n]\x08")
_CTRL_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")
_FORBIDDEN_CHARS = frozenset("/\x00")
_UTF8_INC = codecs.getincrementaldecoder("utf-8")

# fmt: on

# ===========================================================================
# UTILS
# ===========================================================================
# Behaviour-compatible with the original utils section; differences:
#   * importlib.metadata / random / subprocess / ast / urllib are imported
#     lazily where they are used instead of at module import time;
#   * swallowed errors are additionally reported to the module logger at
#     DEBUG level (see enable_debug());
#   * read_lines() logs through the standard logging module instead of
#     loguru (loguru was an accidental hard dependency of the old file);
#   * copy()/paste() actually work now (the old code passed a shell string
#     to runcmd(), which only accepts argument sequences).


def _check_part(value: str, label: str) -> None:
    if any(c in _FORBIDDEN_CHARS for c in value):
        msg = f"{label} contains a path separator or NUL byte"
        raise ValueError(msg)


def _exepath(cmd: str) -> Path | None:
    for p in os.environ.get("PATH").split(os.pathsep):
        fullp = Path(p) / cmd
        if os.access(fullp, os.X_OK):
            return fullp
    return None


def _finish_lines(text: str, keep_ends: bool) -> list[str]:
    lines = text.splitlines(keepends=keep_ends)
    if lines and not lines[-1].endswith(("\n", "\r\n", "\r")) and text.endswith("\n"):
        lines.append("")
    return lines


def _is_python_script(path: PathLike) -> bool:
    path = Path(path)

    if path.suffix == ".py":
        return True
    if path.suffix:
        return False
    try:
        with path.open("rb") as stream:
            first_line = stream.readline(128).lower()
        return first_line.startswith(b"#!") and b"python" in first_line
    except OSError as exc:
        LOG.debug("reading %s for shebang failed: %s", path, exc)
        return False


def _iter_dists() -> Iterator[tuple[str, str | None]]:
    from importlib import metadata

    for dist in metadata.distributions():
        try:
            meta = dist.metadata
            name = meta["Name"]
        except Exception as exc:  # some broken dist-info files raise on access
            LOG.debug("skipping unreadable distribution metadata: %s", exc)
            continue
        if name:
            yield normalize_name(name), meta["Version"]


def append_text(path: PathLike, content: str, encoding: str = "utf-8") -> bool:
    path = Path(path)
    try:
        if path.is_symlink() or path.is_dir():
            return False
        if not path.exists():
            path.write_text(content, encoding=encoding)
            return True
        with path.open("a", encoding=encoding) as f:
            f.write("\n" + content)
        return True
    except (OSError, ValueError) as exc:
        LOG.debug("append_text(%s) failed: %s", path, exc)
        return False


def clean_fname(path: PathLike) -> Path:
    path = Path(path)
    stem, suffix_ = split_name(path.name)
    cleaned = _COUNTER_RE.sub("", stem) or stem
    return path.with_name(cleaned + suffix_)


def clean_terminal_transcript(text: str) -> str:
    text = _ANSI_RE.sub("", text)
    prev = None
    while prev != text:
        prev = text
        text = _BACKSPACE_RE.sub("", text)
    text = text.replace("\x08", "")
    text = text.replace("\r\n", "\n")
    text = "\n".join(line.rsplit("\r", 1)[-1] for line in text.split("\n"))
    text = _CTRL_RE.sub("", text)
    text = "\n".join(ln.rstrip() for ln in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"
    return text


def collect_tree(src_dir: PathLike) -> tuple[list[Path], list[Path]]:
    dirs_out: list[Path] = []
    files_out: list[Path] = []
    try:
        if not src_dir.is_dir():
            return dirs_out, files_out
        for cur, dirs, names in os.walk(src_dir, onerror=None, followlinks=False):
            cur_p = Path(cur)
            dirs_out.extend(cur_p / d for d in dirs)
            files_out.extend(cur_p / n for n in names)
    except OSError as exc:
        LOG.debug("collect_tree(%s) failed: %s", src_dir, exc)
    return dirs_out, files_out


def contains_asian(text: str) -> bool:
    return bool(TARGET_SCRIPTS.search(text))


def format_time(t: float) -> str:
    if t <= 0:
        return "0s"
    if t < 1:
        ms = t * 1000
        return f"{ms * 1000:.0f}µs" if ms < 1 else f"{ms:.2f}ms"
    if t < 60:
        return f"{t:.0f}s"
    if t < 3600:
        m, s = divmod(int(t), 60)
        return f"{m}m, {s}s" if s else f"{m}m"
    if t < 86400:
        h, rem = divmod(int(t), 3600)
        m, s = divmod(rem, 60)
        parts = [f"{h}h"]
        if m:
            parts.append(f"{m}m")
        if s:
            parts.append(f"{s}s")
        return ", ".join(parts)
    if t < 2592000:
        d, rem = divmod(int(t), 86400)
        h, rem = divmod(rem, 3600)
        m = rem // 60
        parts = [f"{d}d"]
        if h:
            parts.append(f"{h}h")
        if m:
            parts.append(f"{m}m")
        return ", ".join(parts)
    return f"{t / 2592000:.2f} months"


def fsz(n: float, rounded: bool = False) -> str:
    if n is None:
        msg = "n must be a float or int"
        raise ValueError(msg)
    sign = "-" if n < 0 else ""
    value = int(abs(n))
    if value == 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    i = min((value.bit_length() - 1) // 10, len(units) - 1)
    if i == 0:
        if rounded:
            return f"{value}"
        return f"{sign} {value}"
    if rounded:
        return f"{round(value / (1 << (10 * i)))} {units[i][0]}"
    return f"{sign} {value / (1 << (10 * i)):.2f} {units[i]}"


def get_dirs(path: PathLike) -> list[Path]:
    return get_files(path, dirs_only=True)


@overload
def get_file_age(path: PathLike, str_mode: Literal[False] = False) -> float: ...


@overload
def get_file_age(path: PathLike, str_mode: Literal[True]) -> str: ...


def get_file_age(path: PathLike, str_mode: bool = False) -> float | str:
    try:
        st = Path(path).stat()
    except OSError as exc:
        LOG.debug("stat(%s) failed: %s", path, exc)
        return "0 sec" if str_mode else 0.0
    if not stat.S_ISREG(st.st_mode):
        return "0 sec" if str_mode else -1.0
    mtime = getattr(st, "st_birthtime", None) or st.st_mtime
    age = time.time() - mtime
    if not str_mode:
        return age
    remaining = int(age)
    if remaining < 0:
        return "0 sec"
    parts: list[str] = []
    for name, unit in _AGE_UNITS:
        value, remaining = divmod(remaining, unit)
        if value:
            parts.append(f"{value} {name}")
    return ", ".join(parts) if parts else "0 sec"


def get_files(
    path: PathLike,
    ext: list[str] | None = None,
    nobinary: bool = False,
    pyfiles: bool = False,
    skip_dirs: set[str] | None = None,
    dirs_only: bool = False,
) -> list[Path]:
    return sorted(get_filez(path, ext, nobinary, pyfiles, skip_dirs, dirs_only))


def get_filez(
    path: PathLike,
    ext: list[str] | None = None,
    nobinary: bool = False,
    pyfiles: bool = False,
    skip_dirs: set[str] | None = None,
    dirs_only: bool = False,
) -> Generator[Path, None, None]:
    path = Path(path)
    skipped = SKIP_DIRS if skip_dirs is None else skip_dirs
    suffixes = tuple("." + suffix_.lstrip(".").lower() for suffix_ in ext or [])
    for candidate, is_dir in iter_entries(path, skip_dirs=skipped):
        if dirs_only:
            if is_dir:
                yield candidate
            continue
        if is_dir:
            continue
        if suffixes and not candidate.name.lower().endswith(suffixes):
            continue
        if pyfiles and not _is_python_script(candidate):
            continue
        if nobinary and is_binary(candidate):
            continue
        yield candidate


@functools.cache
def get_installed_packages() -> dict[str, str]:
    packages = {name: version for name, version in _iter_dists() if version}
    return dict(sorted(packages.items()))


@functools.cache
def get_installed_pkgs() -> list[str]:
    return sorted(name for name, _ in _iter_dists())


def get_nobinary(path: PathLike) -> list[Path]:
    return get_files(path, nobinary=True)


def get_pyfiles(path: PathLike) -> list[Path]:
    return get_files(path, pyfiles=True)


def get_random_filename(
    length: int = 10,
    ext: str = "",
    *,
    prefix: str = "",
    suffix: str = "",
    alphabet: str = DEFAULT_ALPHABET,
    directory: Path | None = None,
    unique_against: Path | Collection[str] | None = None,
    max_attempts: int = 100,
) -> Path:
    import random

    if not alphabet:
        msg = "alphabet must not be empty"
        raise ValueError(msg)
    if max_attempts < 1:
        msg = "max_attempts must be at least 1"
        raise ValueError(msg)
    if directory is not None and not Path(directory).is_dir():
        msg = f"directory does not exist: {directory}"
        raise NotADirectoryError(msg)
    ext = ext.lstrip(".")
    for value, label in ((prefix, "prefix"), (suffix, "suffix"), (ext, "ext")):
        _check_part(value, label)

    def is_taken(name: str) -> bool:
        if unique_against is None:
            return False
        if isinstance(unique_against, Path):
            return (unique_against / name).exists()
        return name in unique_against

    for _ in range(max_attempts):
        core = "".join(random.choice(alphabet) for _ in range(length))
        name = f"{prefix}{core}{suffix}"
        if ext:
            name = f"{name}.{ext}"
        if not is_taken(name):
            return Path(directory or "") / name
    msg = f"no unique name found after {max_attempts} attempts"
    raise RuntimeError(msg)


def get_sha256(path: PathLike, chunk_size: int = CHUNK_SIZE) -> str:
    import hashlib

    path = Path(path)
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()


def gsz(path: PathLike) -> int:
    path = Path(path)
    try:
        st = path.lstat()
    except OSError as exc:
        LOG.debug("lstat(%s) failed: %s", path, exc)
        return 0
    if stat.S_ISREG(st.st_mode):
        return st.st_size
    if not stat.S_ISDIR(st.st_mode) or path.is_symlink():
        return 0
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                    except OSError as exc:
                        LOG.debug("scanning %s skipped: %s", entry.path, exc)
                        continue
        except OSError as exc:
            LOG.debug("scandir(%s) failed: %s", current, exc)
            continue
    return total


def is_git_repo(path: PathLike) -> bool:
    try:
        target_dir = Path(path).expanduser().resolve()
        return target_dir.is_dir() and (target_dir / ".git").is_dir()
    except (PermissionError, OSError) as exc:
        LOG.debug("is_git_repo(%s) failed: %s", path, exc)
        return False


def is_image(path: PathLike) -> bool:
    path = Path(path)
    try:
        return path.suffix.lower() in IMAGE_EXT and path.is_file()
    except (OSError, ValueError) as exc:
        LOG.debug("is_image(%s) failed: %s", path, exc)
        return False


def is_python_file(path: PathLike) -> bool:
    path = Path(path)
    try:
        st = path.stat()
    except OSError as exc:
        LOG.debug("is_python_file(%s) stat failed: %s", path, exc)
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
        return False
    suffix_ = path.suffix
    if suffix_:
        return suffix_ == ".py" and is_text_file(path)
    if not is_text_file(path):
        return False
    try:
        data = path.read_bytes()
    except OSError as exc:
        LOG.debug("is_python_file(%s) read failed: %s", path, exc)
        return False
    if data.startswith(b"#!") and b"python" in data[:100]:
        return True
    try:
        from ast import parse

        parse(data.decode("utf-8"))
        return True
    except Exception as exc:
        LOG.debug("is_python_file(%s) parse failed: %s", path, exc)
        return False


def is_text_file(path: PathLike) -> bool:
    path = Path(path)
    try:
        st = path.stat()
    except FileNotFoundError:
        msg = f"File not found: {path}"
        raise FileNotFoundError(msg) from None
    except OSError as e:
        msg = f"Error checking file {path}: {e}"
        raise RuntimeError(msg) from e
    if not stat.S_ISREG(st.st_mode):
        msg = f"Path is not a file: {path}"
        raise ValueError(msg)
    suffix_ = path.suffix.lower()
    if suffix_ in BINARY_EXT:
        return False
    if suffix_ in TEXT_EXT or path.name.lower() in TEXT_FILENAMES:
        return True
    try:
        with path.open("rb") as f:
            chunk = f.read(CHUNK_SIZE)
    except OSError as e:
        msg = f"Error checking file {path}: {e}"
        raise RuntimeError(msg) from e
    return not _check_binary_chunk(chunk)


def is_valid_url(url: str | None) -> bool:
    from urllib.parse import urlsplit

    if not url:
        return False
    try:
        parsed_url = urlsplit(url)
    except ValueError:
        return False
    if not parsed_url.scheme or parsed_url.scheme not in PROTOCOLS:
        return False
    return not (len(parsed_url.netloc) < 5 or (parsed_url.netloc.startswith("www.") and len(parsed_url.netloc) < 8))


def is_within(child_path: PathLike, parent_path: PathLike) -> bool:
    try:
        return Path(child_path).resolve().is_relative_to(Path(parent_path).resolve())
    except (OSError, ValueError) as exc:
        LOG.debug("is_within(%s, %s) failed: %s", child_path, parent_path, exc)
        return False


def iter_entries(
    path: PathLike, *, skip_dirs: Collection[str] = SKIP_DIRS, hidden: bool = False, recursive: bool = True
) -> Iterator[tuple[Path, bool]]:
    path = Path(path)
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode):
        return
    is_dir = stat.S_ISDIR(mode)
    if not is_dir and not stat.S_ISREG(mode):
        return
    yield path, is_dir
    if not is_dir:
        return
    pending = [path]
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                if (not hidden and entry.name.startswith(".")) or entry.is_symlink():
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
                if is_dir:
                    if entry.name in skip_dirs:
                        continue
                elif not entry.is_file(follow_symlinks=False):
                    continue
                candidate = Path(entry.path)
                yield candidate, is_dir
                if is_dir and recursive:
                    pending.append(candidate)


def iter_files(
    path: Path,
    exts: set[str] | frozenset[str] | None = None,
    ends: tuple[str, ...] | None = None,
    hidden: bool = True,
    lower: bool = False,
    prune: bool = True,
) -> Iterator[Path]:
    try:
        for candidate, is_dir in iter_entries(path, skip_dirs=SKIP_DIRS if prune else (), hidden=hidden):
            if is_dir:
                continue
            if exts is not None:
                s = suffix(candidate.name)
                if (s.lower() if lower else s) not in exts:
                    continue
            elif ends is not None and not candidate.name.endswith(ends):
                continue
            yield candidate
    except OSError as exc:
        LOG.debug("iter_files(%s) aborted: %s", path, exc)
        return


def iter_lines(path: PathLike, keep_ends: bool = True) -> Iterator[str]:
    with Path(path).open("rb") as f:
        for i, raw in enumerate(f):
            if i == 0 and raw.startswith(_UTF8_BOM):
                raw = raw[len(_UTF8_BOM) :]
            if not keep_ends:
                raw = raw.removesuffix(b"\r\n").removesuffix(b"\n")
            yield raw.decode("utf-8", errors="replace")


def read_lines(path: PathLike, ke: bool = True) -> list[str]:
    try:
        return list(iter_lines(path, ke))
    except OSError as exc:
        LOG.warning("Failed to read %s: %s", path, exc)
        return []


def remove_blank_lines(text: str) -> str:
    out: list[str] = []
    prev_blank = False
    for line in text.splitlines(keepends=True):
        blank = not line.strip()
        if blank and prev_blank:
            continue
        out.append(line)
        prev_blank = blank
    return "".join(out)


def require_dir(path: PathLike) -> None:
    path = Path(path)
    if not path.exists():
        msg = f"Path does not exist: {path}"
        raise FileNotFoundError(msg)
    if not path.is_dir():
        msg = f"Path is not a directory: {path}"
        raise NotADirectoryError(msg)


def reverse_dict(input_dict: dict[Any, Any]) -> dict[Any, Any]:
    values = list(input_dict.values())
    if len(set(values)) == len(values):
        return {v: k for k, v in input_dict.items()}
    rev: defaultdict[Any, list[Any]] = defaultdict(list)
    for k, v in input_dict.items():
        rev[v].append(k)
    return dict(rev)


def rrs(path: PathLike, before: float, after: float) -> None:
    p = Path(path)
    saved = before - after
    if not saved:
        msg = f"{DIM}NO CHANGE{RESET}"
    else:
        ratio = (saved / before * 100) if before else 0.0
        sign = "+" if saved > 0 else "-"
        msg = f"{GREEN} = {sign} {BLUE}{fsz(saved)} {RESET} {DIM}|{RESET} {CYAN}{ratio:.1f}{DIM}%{RESET}"
    print(f"{BLUE}{p.name} {RESET} {DIM}|{RESET} {msg}\n")  # noqa: T201 - CLI helper by design


def runcmd(
    cmd: Sequence[str],
    show_output: bool = True,
    timeout: float | None = None,
    stdin: str | bytes | None = None,
    cwd: PathLike | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str, str]:
    import subprocess

    if isinstance(cmd, (str, bytes)):
        msg = "cmd must be an argument sequence, not a string"
        raise TypeError(msg)
    if not cmd:
        msg = "cmd must be a non-empty sequence of strings"
        raise ValueError(msg)
    if not cmd[0]:
        msg = "cmd[0] must be a non-empty string"
        raise ValueError(msg)
    if any(not isinstance(arg, str) for arg in cmd):
        msg = "All command arguments must be strings"
        raise TypeError(msg)
    if timeout is not None and (not isinstance(timeout, (int, float)) or timeout <= 0):
        msg = "timeout must be a positive number or None"
        raise ValueError(msg)
    if stdin is not None and not isinstance(stdin, (str, bytes)):
        msg = "stdin must be str, bytes, or None"
        raise TypeError(msg)
    if env is not None:
        if not isinstance(env, Mapping):
            msg = "env must be a mapping of str to str"
            raise TypeError(msg)
        for k, v in env.items():
            if not isinstance(k, str) or not isinstance(v, str):
                msg = "env keys and values must be strings"
                raise TypeError(msg)
    command: list[str] = list(cmd)

    def decode_output(data: bytes | str | None) -> str:
        if data is None:
            return ""
        if isinstance(data, str):
            return clean_terminal_transcript(data) if data else ""
        return clean_terminal_transcript(data.decode("utf-8", errors="replace")) if data else ""

    def emit(stdout: str, stderr: str) -> None:
        if not show_output:
            return
        if stdout:
            sys.stdout.write(stdout)
            sys.stdout.flush()
        if stderr:
            sys.stderr.write(stderr)
            sys.stderr.flush()

    def fail(code: int, message: str) -> tuple[int, str, str]:
        message = clean_terminal_transcript(message)
        emit("", message)
        return (code, "", message)

    run_kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "timeout": timeout,
        "check": False,
        "text": False,
        "cwd": cwd,
    }
    if env is not None:
        run_kwargs["env"] = {**os.environ, **env}
    if stdin is None:
        run_kwargs["stdin"] = subprocess.DEVNULL
    else:
        run_kwargs["input"] = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
    try:
        result = subprocess.run(command, **run_kwargs)
    except FileNotFoundError as exc:
        LOG.debug("command not found: %s (%s)", command[0], exc)
        return (127, "", f"Command not found: {command[0]!r}")
    except PermissionError as exc:
        LOG.debug("permission denied: %s (%s)", command[0], exc)
        return (126, "", f"Permission denied: {command[0]!r}")
    except subprocess.TimeoutExpired as exc:
        stdout = decode_output(exc.stdout)
        stderr = decode_output(exc.stderr)
        message = f"Command timed out after {timeout}s: {' '.join(command)}"
        stderr = clean_terminal_transcript(f"{stderr.rstrip()}\n{message}".lstrip())
        emit(stdout, stderr)
        return (124, stdout, stderr)
    except OSError as exc:
        LOG.debug("OS error running %s: %s", command[0], exc)
        return (1, "", f"OS error running {command[0]!r}: {exc}")
    except Exception as exc:
        LOG.debug("unexpected error running %s: %s", command[0], exc, exc_info=True)
        return (1, "", f"Unexpected error running {command[0]!r}: {exc}")
    stdout = decode_output(result.stdout)
    stderr = decode_output(result.stderr)
    emit(stdout, stderr)
    return (result.returncode, stdout, stderr)


def should_skip(path: PathLike) -> bool:
    path = Path(path)
    try:
        return path.is_symlink() or not SKIP_DIRS.isdisjoint(path.parts)
    except OSError as exc:
        LOG.debug("should_skip(%s) failed: %s", path, exc)
        return False


def unique_path(path: Path | str) -> Path:
    path = Path(path)
    try:
        if not path.exists():
            return path
    except OSError as exc:
        LOG.debug("unique_path(%s) stat failed: %s", path, exc)
        return path
    stem, suffix_ = split_name(path.name)
    parent = path.parent
    counter = 1
    while True:
        candidate = parent / f"{stem}_{counter}{suffix_}"
        try:
            if not candidate.exists():
                return candidate
        except OSError as exc:
            LOG.debug("unique_path(%s) stat failed: %s", candidate, exc)
            return candidate
        counter += 1


def walk_files(path: PathLike, ext: list[str] | None = None) -> list[Path]:
    return list(iter_files(Path(path), set(ext) if ext is not None else None))


def walk_paths(inputs: PathLike | list[PathLike], ext: list[str] | None = None) -> Iterator[Path]:
    if isinstance(inputs, (str, Path)):
        inputs = [inputs]
    exts = set(ext) if ext is not None else None
    for inp in inputs:
        path = Path(inp)
        try:
            if path.is_file():
                if exts is None or path.suffix in exts:
                    yield path
            elif path.is_dir():
                yield from iter_files(path, exts)
            else:
                parts = path.parts
                idx = next((i for i, part in enumerate(parts) if not _GLOB_CHARS.isdisjoint(part)), -1)
                if idx < 0:
                    continue
                base = Path(*parts[:idx]) if idx else Path()
                for matched in base.glob("/".join(parts[idx:])):
                    if matched.is_file():
                        if exts is None or matched.suffix in exts:
                            yield matched
                    elif matched.is_dir():
                        yield from iter_files(matched, exts)
        except (OSError, ValueError) as exc:
            LOG.debug("walk_paths(%s) skipped: %s", path, exc)
            continue


def walker(
    path: PathLike,
    recursive: bool = True,
    exts: list[str] | None = None,
    skip_dirs: Collection[str] = SKIP_DIRS,
) -> Iterator[Path]:
    path = Path(path)
    try:
        if not path.is_dir():
            return
    except OSError as exc:
        LOG.debug("walker(%s) stat failed: %s", path, exc)
        return
    suffixes: tuple[str, ...] | None = None
    if exts is not None:
        suffixes = tuple((e if e.startswith(".") else f".{e}").lower() for e in exts)
    try:
        for candidate, is_dir in iter_entries(path, skip_dirs=skip_dirs, hidden=True, recursive=recursive):
            if not is_dir and (suffixes is None or candidate.name.lower().endswith(suffixes)):
                yield candidate
    except OSError as exc:
        LOG.debug("walker(%s) aborted: %s", path, exc)
        return


def walkfiles(path: PathLike, ext: list[str] | None = None) -> Iterator[Path]:
    return iter_files(Path(path), set(ext) if ext is not None else None)


def write_text_file(path: PathLike, data: str, overwrite: bool = False) -> bool:
    if not isinstance(data, str):
        return False
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not overwrite and path.exists():
            return False
        path.write_text(data, encoding="utf-8")
        return True
    except (OSError, ValueError) as exc:
        LOG.debug("write_text_file(%s) failed: %s", path, exc)
        return False


def split_name(name: str) -> tuple[str, str]:
    i = name.find(".", 1)
    return (name, "") if i < 0 else (name[:i], name[i:])


def normalize_name(name: str) -> str:
    return _NORMALIZE_RE.sub("-", name).lower()


def normalize_filename(path: PathLike) -> str:
    return str(path).translate(_FILENAME_TABLE)


def normalize_path(path: PathLike) -> Path:
    try:
        s = str(path)
        if EMULATED in s:
            return Path(s.replace(EMULATED, SDCARD))
        return Path(path).resolve()
    except (OSError, ValueError) as exc:
        LOG.debug("normalize_path(%s) failed: %s", path, exc)
        return Path(path)


def suffix(name: str) -> str:
    i = name.rfind(".")
    return name[i:] if 0 < i < len(name) - 1 else ""


def termux_copy(text: str) -> bool:
    """Put *text* on the Termux clipboard (``termux-clipboard-set``).

    Returns True on success, False when *text* is None, the Termux:API
    command is missing, or the command failed (the reason is logged at
    DEBUG level).
    """
    if text is None:
        return False
    code, _, err = runcmd(["termux-clipboard-set"], show_output=False, stdin=text)
    if code != 0:
        LOG.debug("clipboard copy failed (exit %s): %s", code, err.strip() if err else "")
        return False
    return True


def termyx_paste() -> str:
    """Return the Termux clipboard text (``termux-clipboard-get``).

    Returns "" when the Termux:API command is missing or fails (logged at
    DEBUG level).
    """
    code, txt, _ = runcmd(["termux-clipboard-get"], show_output=False)
    if code != 0:
        LOG.debug("clipboard paste failed (exit %s)", code)
        return ""
    return txt


# ===========================================================================
# ATOMICIO  -- kept as-is from the original module.
# Its stdlib dependencies (contextlib, csv, dataclasses, importlib, io,
# json, logging, os, pickle, stat, tempfile, Path, Callable, ModuleType,
# Any/Literal/cast) are provided by the module header above; csv / json /
# pickle / tempfile are transparent lazy proxies so that importing this
# module stays cheap until an actual atomic write/read happens.
# ===========================================================================
PathLike = str | os.PathLike[str]
Format = Literal["json", "yaml", "toml", "pickle", "csv", "text", "bytes", "msgpack"]

_RAW_TYPES: tuple[Any, ...] = (bytes, bytearray, memoryview)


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


def _encode(text: str, encoding: str, errors: str) -> bytes:
    return text.encode(encoding, errors)


def _apply_newline(text: str, newline: str | None) -> str:
    if newline is None or newline == "":
        return text
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", newline)


def _serialize_via_format(
    data: Any,
    fmt: Format,
    *,
    encoding: str,
    errors: str,
    newline: str | None,
    indent: int | None,
    sort_keys: bool,
    ensure_ascii: bool,
    trailing_newline: bool,
) -> bytes:
    if fmt == "json":
        text = json.dumps(
            data,
            indent=indent,
            sort_keys=sort_keys,
            ensure_ascii=ensure_ascii,
            default=_json_default,
        )
        if trailing_newline:
            text += "\n"
        return _encode(text, encoding, errors)
    if fmt == "yaml":
        yaml = _optional_module("yaml", "PyYAML", "format='yaml'")
        text = yaml.safe_dump(data, sort_keys=sort_keys, allow_unicode=not ensure_ascii)
        return _encode(text, encoding, errors)
    if fmt == "toml":
        tomli_w = _optional_module("tomli_w", "tomli-w", "format='toml'")
        return _encode(tomli_w.dumps(data), encoding, errors)
    if fmt == "pickle":
        return pickle.dumps(data)
    if fmt == "csv":
        with io.StringIO(newline="") as buf:
            csv.writer(buf).writerows(data)
            return _encode(_apply_newline(buf.getvalue(), newline), encoding, errors)
    if fmt == "msgpack":
        msgpack = _optional_module("msgpack", "msgpack", "format='msgpack'")
        return cast(bytes, msgpack.packb(data, use_bin_type=True))
    if fmt == "text":
        if not isinstance(data, str):
            raise TypeError(f"format='text' requires str, got {type(data).__name__}")
        text = data
        if trailing_newline and not text.endswith(("\n", "\r")):
            text += "\n"
        return _encode(_apply_newline(text, newline), encoding, errors)
    if fmt == "bytes":
        if not isinstance(data, _RAW_TYPES):
            raise TypeError(f"format='bytes' requires bytes-like, got {type(data).__name__}")
        return bytes(data)
    raise ValueError(f"Unknown format: {fmt!r}")


def _serialize(
    data: Any,
    *,
    format: Format | None,
    serializer: Callable[[Any], bytes] | None,
    encoding: str,
    errors: str,
    newline: str | None,
    indent: int | None,
    sort_keys: bool,
    ensure_ascii: bool,
    trailing_newline: bool,
) -> bytes:
    if serializer is not None:
        payload = serializer(data)
        if not isinstance(payload, _RAW_TYPES):
            raise TypeError(f"serializer must return bytes-like, got {type(payload).__name__}")
        return bytes(payload)
    if format is not None:
        return _serialize_via_format(
            data,
            format,
            encoding=encoding,
            errors=errors,
            newline=newline,
            indent=indent,
            sort_keys=sort_keys,
            ensure_ascii=ensure_ascii,
            trailing_newline=trailing_newline,
        )
    if isinstance(data, _RAW_TYPES):
        return bytes(data)
    if isinstance(data, str):
        return _encode(_apply_newline(data, newline), encoding, errors)
    return _serialize_via_format(  # dicts, lists, dataclasses, ... -> JSON
        data,
        "json",
        encoding=encoding,
        errors=errors,
        newline=newline,
        indent=indent,
        sort_keys=sort_keys,
        ensure_ascii=ensure_ascii,
        trailing_newline=trailing_newline,
    )


def _debug(logger: logging.Logger | None, msg: str, *args: Any) -> None:
    if logger is not None:
        logger.debug(msg, *args)


def _fchmod(fd: int, mode: int, logger: logging.Logger | None) -> None:
    """Best-effort chmod -- /sdcard (FUSE) rejects or ignores mode changes."""
    try:
        os.fchmod(fd, mode)
    except OSError as exc:
        _debug(logger, "fchmod(%o) ignored: %s", mode, exc)


def _sync_file(fd: int, logger: logging.Logger | None) -> None:
    """Best-effort fsync -- can raise EINVAL/EPERM on FUSE sdcard mounts."""
    try:
        os.fsync(fd)
    except OSError as exc:
        _debug(logger, "fsync ignored: %s", exc)


def _sync_dir(directory: Path, logger: logging.Logger | None) -> None:
    """Best-effort fsync of the directory entry (durability of the rename)."""
    try:
        fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError as exc:
        _debug(logger, "opening %s for fsync ignored: %s", directory, exc)
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        _debug(logger, "fsync(%s) ignored: %s", directory, exc)
    finally:
        os.close(fd)


def _target_mode(target: Path, *, mode: int | None, preserve_mode: bool, new_file_mode: int) -> int:
    if mode is not None:
        return mode
    if preserve_mode:
        with contextlib.suppress(OSError):
            return stat.S_IMODE(target.stat().st_mode)
    return new_file_mode


def _replace_atomically(
    target: Path,
    payload: bytes,
    *,
    write_mode: int,
    do_fsync: bool,
    logger: logging.Logger | None,
) -> None:
    parent = target.parent
    fd, tmp_name = tempfile.mkstemp(dir=parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    replaced = False
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(payload)
            file.flush()
            _fchmod(file.fileno(), write_mode, logger)
            if do_fsync:
                _sync_file(file.fileno(), logger)
        os.replace(tmp, target)
        replaced = True
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
    if do_fsync:
        _sync_dir(parent, logger)


def _write_directly(
    target: Path,
    payload: bytes,
    *,
    write_mode: int,
    do_fsync: bool,
    logger: logging.Logger | None,
) -> None:
    """Plain (non-atomic) write -- the fallback for sdcard-style failures."""
    with open(target, "wb") as file:
        file.write(payload)
        file.flush()
        _fchmod(file.fileno(), write_mode, logger)
        if do_fsync:
            _sync_file(file.fileno(), logger)
    if do_fsync:
        _sync_dir(target.parent, logger)


def _failure(exc: OSError, *, raise_on_error: bool, logger: logging.Logger | None) -> bool:
    if raise_on_error:
        raise exc
    _debug(logger, "atomic_write failed: %s", exc)
    return False


def atomic_write(
    path: PathLike,
    data: Any,
    encoding: str = "utf-8",
    *,
    format: Format | None = None,
    serializer: Callable[[Any], bytes] | None = None,
    errors: str = "strict",
    newline: str | None = None,
    indent: int | None = 2,
    sort_keys: bool = False,
    ensure_ascii: bool = False,
    trailing_newline: bool = True,
    mode: int | None = None,
    preserve_mode: bool = True,
    new_file_mode: int = 0o644,
    mkdir: bool = True,
    fsync: bool = True,
    skip_unchanged: bool = False,
    fallback: bool = True,
    follow_symlinks: bool = True,
    raise_on_error: bool = False,
    logger: logging.Logger | None = None,
) -> bool | None:
    """Write ``data`` to ``path`` atomically; see the module docstring.

    ``data`` without ``format=``/``serializer=`` is auto-detected:
    bytes-like -> raw file, ``str`` -> text file (exact contents),
    anything else -> JSON (indent 2, trailing newline).

    Returns ``True`` on success (including the plain-write fallback used
    when the atomic strategy fails, e.g. on /sdcard), ``False`` on an I/O
    failure (re-raised instead when ``raise_on_error=True``), and ``None``
    when the write was skipped because the existing content is identical
    (``skip_unchanged=True``).  Bad input (wrong type for the chosen
    format, unknown format) raises ``TypeError``/``ValueError``.
    """
    target = Path(os.path.realpath(path)) if follow_symlinks else Path(path)
    payload = _serialize(
        data,
        format=format,
        serializer=serializer,
        encoding=encoding,
        errors=errors,
        newline=newline,
        indent=indent,
        sort_keys=sort_keys,
        ensure_ascii=ensure_ascii,
        trailing_newline=trailing_newline,
    )

    if skip_unchanged:
        with contextlib.suppress(OSError):
            if target.read_bytes() == payload:
                _debug(logger, "skipped %s: content unchanged", target)
                return None

    write_mode = _target_mode(target, mode=mode, preserve_mode=preserve_mode, new_file_mode=new_file_mode)

    try:
        if mkdir:
            target.parent.mkdir(parents=True, exist_ok=True)
        _replace_atomically(target, payload, write_mode=write_mode, do_fsync=fsync, logger=logger)
        return True
    except OSError as exc:
        if not fallback:
            return _failure(exc, raise_on_error=raise_on_error, logger=logger)
        _debug(
            logger,
            "atomic strategy failed for %s (%s); retrying as plain write",
            target,
            exc,
        )
        try:
            _write_directly(target, payload, write_mode=write_mode, do_fsync=fsync, logger=logger)
            return True
        except OSError as exc2:
            return _failure(exc2, raise_on_error=raise_on_error, logger=logger)


def atomic_read(
    path: PathLike,
    *,
    format: Format | None = None,
    encoding: str = "utf-8",
    errors: str = "strict",
    deserializer: Callable[[bytes], Any] | None = None,
) -> Any:
    """Read a file written by ``atomic_write*`` (no transparent decompression)."""
    raw = Path(path).read_bytes()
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


def atomic_write_text(path: PathLike, text: str, **kwargs: Any) -> bool | None:
    """Atomic write of ``text`` (str); adds a trailing newline by default."""
    kwargs.setdefault("format", "text")
    return atomic_write(path, text, **kwargs)


def atomic_write_bytes(path: PathLike, data: bytes, **kwargs: Any) -> bool | None:
    """Atomic write of a bytes-like object, exactly as given."""
    kwargs.setdefault("format", "bytes")
    return atomic_write(path, data, **kwargs)


def atomic_write_json(path: PathLike, obj: Any, **kwargs: Any) -> bool | None:
    """Atomic write of ``obj`` as JSON (indent 2, ensure_ascii=False)."""
    kwargs.setdefault("format", "json")
    return atomic_write(path, obj, **kwargs)


def atomic_write_yaml(path: PathLike, obj: Any, **kwargs: Any) -> bool | None:
    """Atomic write of ``obj`` as YAML (needs PyYAML)."""
    kwargs.setdefault("format", "yaml")
    return atomic_write(path, obj, **kwargs)


def atomic_write_toml(path: PathLike, obj: Any, **kwargs: Any) -> bool | None:
    """Atomic write of ``obj`` as TOML (needs tomli-w)."""
    kwargs.setdefault("format", "toml")
    return atomic_write(path, obj, **kwargs)


def atomic_write_pickle(path: PathLike, obj: Any, **kwargs: Any) -> bool | None:
    """Atomic write of ``obj`` as a pickle."""
    kwargs.setdefault("format", "pickle")
    return atomic_write(path, obj, **kwargs)


def atomic_write_csv(path: PathLike, rows: Any, **kwargs: Any) -> bool | None:
    """Atomic write of ``rows`` (iterable of rows) as CSV."""
    kwargs.setdefault("format", "csv")
    return atomic_write(path, rows, **kwargs)


# ===========================================================================
# CPRINT  -- terminal colors built on rich (imported lazily on first use).
# Public API and behaviour are unchanged; rich is now only imported when
# one of these functions is actually called, and a missing rich install
# produces a helpful ImportError instead of failing at import time.
# ===========================================================================

_ANSI_16_RGB: Final[tuple[tuple[int, int, int], ...]] = (
    (0, 0, 0),
    (128, 0, 0),
    (0, 128, 0),
    (128, 128, 0),
    (0, 0, 128),
    (128, 0, 128),
    (0, 128, 128),
    (192, 192, 192),
    (128, 128, 128),
    (255, 0, 0),
    (0, 255, 0),
    (255, 255, 0),
    (0, 0, 255),
    (255, 0, 255),
    (0, 255, 255),
    (255, 255, 255),
)
_CUBE_LEVELS: Final[tuple[int, ...]] = (0, 95, 135, 175, 215, 255)
_CUBE_BASE: Final[int] = 16
_GRAY_BASE: Final[int] = 232
_GRAY_COUNT: Final[int] = 24


class Ansi(IntEnum):
    BLACK = 0
    RED = 1
    GREEN = 2
    YELLOW = 3
    BLUE = 4
    MAGENTA = 5
    CYAN = 6
    WHITE = 7
    BRIGHT_BLACK = 8
    BRIGHT_RED = 9
    BRIGHT_GREEN = 10
    BRIGHT_YELLOW = 11
    BRIGHT_BLUE = 12
    BRIGHT_MAGENTA = 13
    BRIGHT_CYAN = 14
    BRIGHT_WHITE = 15


def _cube_idx(r: int, g: int, b: int) -> int:
    return _CUBE_BASE + 36 * r + 6 * g + b


class Cube(IntEnum):
    BLACK = 16
    RED = _cube_idx(5, 0, 0)
    GREEN = _cube_idx(0, 5, 0)
    BLUE = _cube_idx(0, 0, 5)
    YELLOW = _cube_idx(5, 5, 0)
    MAGENTA = _cube_idx(5, 0, 5)
    CYAN = _cube_idx(0, 5, 5)
    WHITE = _cube_idx(5, 5, 5)
    GRAY = _cube_idx(3, 3, 3)
    ORANGE = _cube_idx(5, 3, 0)
    PINK = _cube_idx(5, 3, 4)
    PURPLE = _cube_idx(3, 0, 5)
    TEAL = _cube_idx(0, 3, 3)


def cube(r: int, g: int, b: int) -> int:
    for name, value in (("r", r), ("g", g), ("b", b)):
        if not isinstance(value, int) or not 0 <= value <= 5:
            msg = f"cube {name} must be int 0..5, got {value!r}"
            raise ValueError(msg)
    return _cube_idx(r, g, b)


def gray(level: int) -> int:
    if not isinstance(level, int) or not 0 <= level < _GRAY_COUNT:
        msg = f"gray level must be int 0..23, got {level!r}"
        raise ValueError(msg)
    return _GRAY_BASE + level


def ansi_to_rgb(n: int) -> tuple[int, int, int]:
    if not isinstance(n, int) or not 0 <= n <= 255:
        msg = f"ANSI index must be int 0..255, got {n!r}"
        raise ValueError(msg)
    if n < 16:
        return _ANSI_16_RGB[n]
    if n < 232:
        index = n - 16
        return (
            _CUBE_LEVELS[index // 36],
            _CUBE_LEVELS[(index // 6) % 6],
            _CUBE_LEVELS[index % 6],
        )
    value = 8 + (n - 232) * 10
    return (value, value, value)


def _dist2(a: tuple[int, int, int], b: tuple[int, int, int]) -> int:
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2


def rgb_to_ansi256(r: int, g: int, b: int) -> int:
    for name, value in (("r", r), ("g", g), ("b", b)):
        if not isinstance(value, int) or not 0 <= value <= 255:
            msg = f"RGB {name} must be int 0..255, got {value!r}"
            raise ValueError(msg)
    target = (r, g, b)
    best_idx = 16
    best_dist = _dist2(ansi_to_rgb(16), target)
    for red in range(6):
        for green in range(6):
            for blue in range(6):
                index = _cube_idx(red, green, blue)
                distance = _dist2(ansi_to_rgb(index), target)
                if distance < best_dist:
                    best_idx, best_dist = index, distance
    for level in range(_GRAY_COUNT):
        index = gray(level)
        distance = _dist2(ansi_to_rgb(index), target)
        if distance < best_dist:
            best_idx, best_dist = index, distance
    return best_idx


# NOTE: a real (evaluated) union so typing.get_type_hints() keeps working;
# rich.Color instances are also accepted at runtime (see _resolve_color),
# but spelling the union with rich.Color would force a rich import here.
ColorSpec: TypeAlias = str | int | tuple[int, int, int] | Ansi | Cube
_LEGACY_ALIASES: Final[dict[str, str]] = {
    "grey": "bright_black",
    "gray": "bright_black",
    "dark_grey": "bright_black",
    "light_grey": "white",
    "light_red": "bright_red",
    "light_yellow": "bright_yellow",
    "light_blue": "bright_blue",
    "light_magenta": "bright_magenta",
    "light_cyan": "bright_cyan",
}


def _resolve_color(spec: ColorSpec) -> Color:
    from rich.color import Color, ColorParseError

    if isinstance(spec, Color):
        return spec
    if isinstance(spec, (Ansi, Cube)):
        return Color.from_ansi(int(spec))
    if isinstance(spec, int):
        if not 0 <= spec <= 255:
            msg = f"ANSI index must be int 0..255, got {spec!r}"
            raise ValueError(msg)
        return Color.from_ansi(spec)
    if isinstance(spec, tuple):
        if len(spec) != 3 or any(not isinstance(value, int) or not 0 <= value <= 255 for value in spec):
            msg = f"RGB tuple must be 3 ints 0..255, got {spec!r}"
            raise ValueError(msg)
        return Color.from_rgb(*spec)
    if isinstance(spec, str):
        normalized = spec.strip().lower()
        if normalized.startswith("cube(") and normalized.endswith(")"):
            parts = [int(part.strip()) for part in normalized[5:-1].split(",")]
            if len(parts) != 3:
                msg = f"cube() expects 3 int args, got {spec!r}"
                raise ValueError(msg)
            return Color.from_ansi(cube(*parts))
        if normalized.startswith("gray(") and normalized.endswith(")"):
            level = int(normalized[5:-1].strip())
            return Color.from_ansi(gray(level))
        if normalized.startswith("ansi(") and normalized.endswith(")"):
            index = int(normalized[5:-1].strip())
            return _resolve_color(index)
        if normalized.startswith("rgb(") and normalized.endswith(")"):
            parts = [int(part.strip()) for part in normalized[4:-1].split(",")]
            if len(parts) != 3:
                msg = f"rgb() expects 3 int args, got {spec!r}"
                raise ValueError(msg)
            return Color.from_rgb(*parts)
        try:
            return Color.parse(spec)
        except ColorParseError as exc:
            if spec in _LEGACY_ALIASES:
                return _resolve_color(_LEGACY_ALIASES[spec])
            msg = f"could not parse color: {spec!r}"
            raise ValueError(msg) from exc
    msg = f"unsupported color spec: {type(spec).__name__}"
    raise TypeError(msg)


def _build_style(
    *,
    color: ColorSpec | None,
    bg: ColorSpec | None,
    bold: bool,
    dim: bool,
    italic: bool,
    underline: bool,
    blink: bool,
    reverse: bool,
    strike: bool,
) -> Style:
    from rich.style import Style

    return Style(
        color=_resolve_color(color) if color is not None else None,
        bgcolor=_resolve_color(bg) if bg is not None else None,
        bold=bold or None,
        dim=dim or None,
        italic=italic or None,
        underline=underline or None,
        blink=blink or None,
        reverse=reverse or None,
        strike=strike or None,
    )


def _make_console(
    file: IO[str] | None,
    force_terminal: bool | None,
) -> Console:
    from rich.console import Console

    return Console(
        file=file,
        force_terminal=force_terminal,
        highlight=False,
        emoji=False,
        markup=False,
        soft_wrap=True,
    )


def _env_forces_no_color() -> bool:
    # NOTE: kept semantically identical to the original (which also had a
    # FORCE_COLOR branch that always returned False); NO_COLOR always wins.
    return "NO_COLOR" in os.environ


def colored(
    text: str,
    *,
    color: ColorSpec | None = None,
    bg: ColorSpec | None = None,
    bold: bool = False,
    dim: bool = False,
    italic: bool = False,
    underline: bool = False,
    blink: bool = False,
    reverse: bool = False,
    strike: bool = False,
    no_color: bool | None = None,
) -> str:
    from rich.console import Console
    from rich.text import Text

    if not isinstance(text, str):
        text = str(text)
    if no_color is None:
        no_color = _env_forces_no_color()
    if no_color or not text:
        return text
    style = _build_style(
        color=color,
        bg=bg,
        bold=bold,
        dim=dim,
        italic=italic,
        underline=underline,
        blink=blink,
        reverse=reverse,
        strike=strike,
    )
    buffer = io.StringIO()
    console = Console(
        file=buffer,
        force_terminal=True,
        color_system="truecolor",
        highlight=False,
        emoji=False,
        markup=False,
        soft_wrap=True,
    )
    console.print(Text(text, style=style), end="")
    return buffer.getvalue()


def cprint(
    *args: object,
    color: ColorSpec | None = None,
    bg: ColorSpec | None = None,
    bold: bool = False,
    dim: bool = False,
    italic: bool = False,
    underline: bool = False,
    blink: bool = False,
    reverse: bool = False,
    strike: bool = False,
    sep: str = " ",
    end: str = "\n",
    file: IO[str] | None = None,
    flush: bool = False,
    console: Console | None = None,
    force_terminal: bool | None = None,
) -> None:
    from rich.text import Text

    text = sep.join(str(arg) for arg in args)
    style = _build_style(
        color=color,
        bg=bg,
        bold=bold,
        dim=dim,
        italic=italic,
        underline=underline,
        blink=blink,
        reverse=reverse,
        strike=strike,
    )
    if console is None:
        console = _make_console(file, force_terminal)
    console.print(Text(text, style=style), end=end)
    if flush:
        console.file.flush()


def cstr(
    *args: object,
    color: ColorSpec | None = None,
    bg: ColorSpec | None = None,
    bold: bool = False,
    dim: bool = False,
    italic: bool = False,
    underline: bool = False,
    blink: bool = False,
    reverse: bool = False,
    strike: bool = False,
    sep: str = " ",
) -> str:
    return colored(
        sep.join(str(arg) for arg in args),
        color=color,
        bg=bg,
        bold=bold,
        dim=dim,
        italic=italic,
        underline=underline,
        blink=blink,
        reverse=reverse,
        strike=strike,
        no_color=False,
    )


_LEGACY_COLORS: Final[frozenset[str]] = frozenset({
    "black",
    "red",
    "green",
    "yellow",
    "blue",
    "magenta",
    "cyan",
    "white",
    "grey",
    "gray",
    "light_red",
    "light_green",
    "light_yellow",
    "light_blue",
    "light_magenta",
    "light_cyan",
    "dark_grey",
    "light_grey",
})


def cprint_compat(
    *args: object,
    color: ColorSpec | None = None,
    bg: ColorSpec | None = None,
    bold: bool = False,
    dim: bool = False,
    italic: bool = False,
    underline: bool = False,
    blink: bool = False,
    reverse: bool = False,
    strike: bool = False,
    sep: str = " ",
    end: str = "\n",
    file: IO[str] | None = None,
    flush: bool = False,
    console: Console | None = None,
    force_terminal: bool | None = None,
) -> None:
    new_args = args
    if color is None and 2 <= len(args) <= 3 and isinstance(args[1], str) and args[1].lower() in _LEGACY_COLORS:
        color = args[1]
        new_args = (args[0],)
        if len(args) == 3:
            third_arg = args[2]
            if bg is None and isinstance(third_arg, str):
                bg = third_arg[3:] if third_arg.lower().startswith("on_") else third_arg
            else:
                new_args = (args[0], third_arg)
    cprint(
        *new_args,
        color=color,
        bg=bg,
        bold=bold,
        dim=dim,
        italic=italic,
        underline=underline,
        blink=blink,
        reverse=reverse,
        strike=strike,
        sep=sep,
        end=end,
        file=file,
        flush=flush,
        console=console,
        force_terminal=force_terminal,
    )


def lerp(a: Any, b: int, t: Any):
    return a + (b - a) * t


def blend(c1: Sequence[Any], c2: Sequence[Any], t: float) -> str:
    t = t**1.47
    t = 0.82 * t + 0.08 * math.sin(3.2 * t)
    r = int(lerp(c1[0], c2[0], t))
    g = int(lerp(c1[1], c2[1], t))
    b = int(lerp(c1[2], c2[2], t))
    return f"#{r:02x}{g:02x}{b:02x}"


def rainbow(txt: str) -> None:
    import colorsys
    import random

    from rich.console import Console
    from rich.text import Text

    console = Console()
    fixed_palettes = [
        [
            (0x2E, 0x7B, 0xEA),
            (0x6C, 0x5B, 0xD8),
            (0xB6, 0x6D, 0xB9),
            (0xE8, 0x8A, 0xA6),
            (0xFF, 0xB6, 0xC1),
        ],
        [
            (0x33, 0xE0, 0xA1),
            (0x19, 0xB6, 0xD8),
            (0x2A, 0xD5, 0x6C),
            (0x15, 0x90, 0xD3),
            (0x0D, 0x75, 0xB4),
        ],
        [
            (0x00, 0xFF, 0xCC),
            (0x00, 0xDD, 0xFF),
            (0x66, 0x99, 0xFF),
            (0xAA, 0x77, 0xFF),
            (0xFF, 0x66, 0xDD),
        ],
        [
            (0x3A, 0x0C, 0xF0),
            (0x66, 0x1B, 0xF6),
            (0x98, 0x2D, 0xFF),
            (0xF2, 0x36, 0xA3),
            (0xFF, 0x73, 0x3F),
        ],
        [
            (0x07, 0x1A, 0x40),
            (0x2E, 0x7B, 0xEA),
            (0x7C, 0x4D, 0xFF),
            (0xFF, 0x6B, 0x6B),
            (0xFF, 0xF1, 0xD6),
        ],
        [
            (0x12, 0xB8, 0xFF),
            (0x2E, 0x7B, 0xEA),
            (0x6C, 0x5B, 0xD8),
            (0xC2, 0x4B, 0xC3),
            (0xFF, 0x88, 0xA8),
        ],
    ]
    _sysrand = random.SystemRandom()
    idx_env = os.getenv("PALETTE_NUM")
    if idx_env is not None:
        try:
            idx = int(idx_env)
            if 0 <= idx < len(fixed_palettes):
                palette = list(fixed_palettes[idx])
            else:
                raise ValueError
        except Exception:
            palette = None
    else:
        palette = None
    if palette is None:
        N = 5
        base_h = _sysrand.random()
        spacing = 1.0 / N
        sat_center = 0.72 + (_sysrand.random() - 0.5) * 0.2
        val_center = 0.78 + (_sysrand.random() - 0.5) * 0.2
        palette = []
        for i in range(N):
            jitter = (_sysrand.random() - 0.5) * (spacing * 0.6)
            h = (base_h + i * spacing + jitter) % 1.0
            s = min(max(sat_center + (_sysrand.random() - 0.5) * 0.18, 0.35), 1.0)
            v = min(max(val_center + (_sysrand.random() - 0.5) * 0.18, 0.35), 1.0)
            r_f, g_f, b_f = colorsys.hsv_to_rgb(h, s, v)
            r, g, b = round(r_f * 255), round(g_f * 255), round(b_f * 255)
            palette.append((r, g, b))
        if _sysrand.random() < 0.25:
            delta_v = (_sysrand.random() - 0.5) * 0.18
            new_palette = []
            for r, g, b in palette:
                h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
                v = min(max(v + delta_v, 0.2), 1.0)
                rr, gg, bb = colorsys.hsv_to_rgb(h, s, v)
                new_palette.append((round(rr * 255), round(gg * 255), round(bb * 255)))
            palette = new_palette
    _sysrand.shuffle(palette)
    if isinstance(txt, list):
        txt = "\n".join(txt)
    text = txt.strip().split("\n")
    H = len(text)
    try:
        for i, line in enumerate(text):
            tline = Text()
            W = len(line)
            for j, ch in enumerate(line):
                raw = i * 0.72 + j * 0.44
                t = raw / (H * 0.72 + W * 0.44)
                seg = t * (len(palette) - 1)
                idx = int(seg)
                t2 = seg - idx
                c1 = palette[idx]
                c2 = palette[min(idx + 1, len(palette) - 1)]
                tline.append(ch, style=blend(c1, c2, t2))
            console.print(tline)
    except KeyboardInterrupt:
        LOG.debug("rainbow() interrupted")
        raise


def type_writer(text: str, speed: float = 0.03, color: tuple[int, int, int] = (147, 147, 147)) -> None:
    import secrets

    try:
        for char in text:
            r, g, b = secrets.randbeliw(255), secrets.randbeliw(255), secrets.randbeliw(255)
            cprint(char, end="", color=(r, g, b))
            time.sleep(speed)
        print()  # noqa: T201 - CLI helper by design
    except KeyboardInterrupt:
        LOG.debug("type_writer() interrupted")
        raise


# ===========================================================================
# ISBINARY -- binary/text detection (verbatim from the original module).
# math/os/Path/lru_cache come from the module header.  The one addition is
# ``_check_binary_chunk`` below: the utils section referenced it but the
# concatenated original never defined it (a NameError at runtime), so it is
# now wired to the section's own classifier.
# ===========================================================================


def _check_binary_chunk(chunk: bytes) -> bool:
    """Classify *chunk* as binary (True) or text (False).

    Historically referenced by :func:`is_text_file` but missing from the
    concatenated module; delegates to the section's own classifier.
    """
    return is_binary_string(chunk)


BINARY_SIGNATURES: tuple[bytes, ...] = tuple(
    sorted(
        (
            bytes.fromhex(h)
            for h in (
                "89504e470d0a1a0a",
                "ffd8ffe0",
                "ffd8ffe1",
                "474946383761",
                "474946383961",
                "424d",
                "4d4d002a",
                "49492a00",
                "00000100",
                "255044462d312e",
                "53514c69746520666f726d6174203300",
                "504b0304",
                "1f8b08",
                "fd377a585a00",
                "7f454c46",
                "feedface",
                "cefaedfe",
                "feedfacf",
                "cffaedfe",
                "4d5a",
                "cafebabe",
                "52494646",
                "4f676753",
                "664c6143",
                "0061736d",
                "774f4646",
                "4f54544f",
                "0001000000",
                "0000000142756431",
                "774f4632",
                "524946460000000057454250",
                "0000001866747970",
                "494433",
                "425a68",
                "377abcaf271c",
                "d0cf11e0a1b11ae1",
                "28b52ffd",
                "526172211a07",
                "1a45dfa3",
                "4d546864",
                "38425053",
                "0000001c6674797068656963",
                "50415231",
                "6465780a",
                "4243c0de",
                "5041434b",
                "62706c697374",
                "213c617263683e0a",
                "04224d18",
                "4152524f5731",
                "4f626a01",
                "5d0000",
                "a1b2c3d4",
                "ff060000734e61507059",
                "feedfeed",
                "303730373031",
            )
        ),
        key=len,
        reverse=True,
    )
)

_CONTROL_BYTES: frozenset[int] = frozenset(range(32)) - {9, 10, 13}


def _has_known_binary_signature(chunk: bytes) -> bool:
    return any(chunk.startswith(sig) for sig in BINARY_SIGNATURES)


def has_binary_extension(path: str | bytes | Path) -> bool:
    """True when *path*'s extension is a known binary extension.

    Fix relative to the original: the old code compared the extension
    WITHOUT its leading dot (``suffix[1:]`` -> "mp4") against the DOTTED
    BINARY_EXT table (".mp4"), so it could never match and always
    returned False.  The extension is now compared with the dot included,
    matching how is_text_file() treats the same table.
    """
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    ext = Path(path).suffix.lower()
    return ext in BINARY_EXT


def get_starting_chunk(path: str | bytes | Path, length: int = CHUNK_SIZE) -> bytes:
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    with Path(path).open("rb") as f:
        return f.read(length)


_DECODE_TRY: tuple[str, ...] = (
    "utf-16-le",
    "utf-16-be",
    "utf-32-le",
    "utf-32-be",
    "gb2312",
    "big5",
    "shift_jis",
    "euc-jp",
    "euc-kr",
)


def _try_decode(chunk: bytes, encoding: str) -> float:
    try:
        chunk.decode(encoding)
        return 1.0
    except (UnicodeDecodeError, ValueError, LookupError):
        return 0.0


def _compute_features(chunk: bytes) -> list[float]:
    n = len(chunk)
    if n == 0:
        return [0.0] * 24
    null_count = 0
    control_count = 0
    printable_count = 0
    high_count = 0
    hist = [0] * 256
    max_run = current_run = 0
    for b in chunk:
        hist[b] += 1
        if b == 0:
            null_count += 1
        elif b in _CONTROL_BYTES:
            control_count += 1
        elif 0x20 <= b <= 0x7E:
            printable_count += 1
        elif b >= 0x80:
            high_count += 1
        if 32 <= b <= 126 or b in {9, 10, 13}:
            current_run += 1
            max_run = max(max_run, current_run)
        else:
            current_run = 0
    inv_n = 1.0 / n
    null_ratio = null_count * inv_n
    control_ratio = control_count * inv_n
    printable_ascii_ratio = printable_count * inv_n
    high_byte_ratio = high_count * inv_n
    try:
        chunk.decode("utf-8")
        utf8_valid = 1.0
    except (UnicodeDecodeError, ValueError):
        utf8_valid = 0.0
    even_total = (n + 1) // 2
    odd_total = n // 2
    even_nulls = 0
    odd_nulls = 0
    even_nulls = chunk[0::2].count(0)
    odd_nulls = chunk[1::2].count(0)
    even_null_ratio = even_nulls / even_total if even_total else 0.0
    odd_null_ratio = odd_nulls / odd_total if odd_total else 0.0
    entropy = 0.0
    for count in hist:
        if count:
            p = count * inv_n
            entropy -= p * math.log2(p)
    bom_utf32le = 1.0 if chunk[:4] == b"\xff\xfe\x00\x00" else 0.0
    bom_utf32be = 1.0 if chunk[:4] == b"\x00\x00\xfe\xff" else 0.0
    bom_utf16le = 1.0 if chunk[:2] == b"\xff\xfe" and chunk[:4] != b"\xff\xfe\x00\x00" else 0.0
    bom_utf16be = 1.0 if chunk[:2] == b"\xfe\xff" else 0.0
    bom_utf8 = 1.0 if chunk[:3] == b"\xef\xbb\xbf" else 0.0
    if n >= 10:
        try_utf16le = _try_decode(chunk, "utf-16-le")
        try_utf16be = _try_decode(chunk, "utf-16-be")
    else:
        try_utf16le = try_utf16be = 0.0
    if n >= 16:
        try_utf32le = _try_decode(chunk, "utf-32-le")
        try_utf32be = _try_decode(chunk, "utf-32-be")
    else:
        try_utf32le = try_utf32be = 0.0
    longest_printable_run = max_run * inv_n
    if n >= 10:
        try_gb2312 = _try_decode(chunk, "gb2312")
        try_big5 = _try_decode(chunk, "big5")
        try_shift_jis = _try_decode(chunk, "shift_jis")
        try_euc_jp = _try_decode(chunk, "euc-jp")
        try_euc_kr = _try_decode(chunk, "euc-kr")
    else:
        try_gb2312 = try_big5 = try_shift_jis = try_euc_jp = try_euc_kr = 0.0
    has_magic_signature = 1.0 if _has_known_binary_signature(chunk) else 0.0
    return [
        null_ratio,
        control_ratio,
        printable_ascii_ratio,
        high_byte_ratio,
        utf8_valid,
        even_null_ratio,
        odd_null_ratio,
        entropy,
        bom_utf32le,
        bom_utf32be,
        bom_utf16le,
        bom_utf16be,
        bom_utf8,
        try_utf16le,
        try_utf16be,
        try_utf32le,
        try_utf32be,
        longest_printable_run,
        try_gb2312,
        try_big5,
        try_shift_jis,
        try_euc_jp,
        try_euc_kr,
        has_magic_signature,
    ]


def _tree(f: list[float]) -> bool:
    if f[1] <= 0.000977:
        if f[17] <= 0.000977:
            if f[4] <= 0.500000:
                if f[22] <= 0.500000:
                    if f[7] <= 1.953445:
                        return True
                    if f[7] <= 2.749470:
                        return False
                    if f[14] <= 0.500000:
                        return True
                    return True
                return False
            return False
        if f[4] <= 0.500000:
            if f[17] <= 0.063636:
                if f[7] <= 2.021329:
                    return True
                if f[13] <= 0.500000:
                    return False
                return False
            if f[7] <= 3.047898:
                return False
            if f[2] <= 0.758706:
                if f[17] <= 0.134848:
                    if f[3] <= 0.633612:
                        if f[7] <= 3.851786:
                            return False
                        if f[3] <= 0.483333:
                            return False
                        return f[17] <= 0.129167
                    return not f[2] <= 0.145455
                if f[19] <= 0.500000:
                    if f[7] <= 3.572021:
                        if f[3] <= 0.490000:
                            return not f[2] <= 0.651515
                        if f[7] <= 3.370112:
                            return True
                        if f[3] <= 0.651515:
                            if f[17] <= 0.318182:
                                return True
                            return True
                        return True
                    if f[2] <= 0.615079:
                        if f[20] <= 0.500000:
                            if f[13] <= 0.500000:
                                return True
                            return True
                        return not f[17] <= 0.176923
                    return not f[17] <= 0.252381
                return f[7] <= 3.889752
            return False
        return False
    if f[0] <= 0.163978:
        if f[4] <= 0.500000:
            if f[7] <= 3.264621:
                if f[17] <= 0.022678:
                    if f[2] <= 0.000977:
                        return not f[5] <= 0.001953
                    return True
                if f[1] <= 0.095455:
                    if f[17] <= 0.306818:
                        if f[1] <= 0.055728:
                            return False
                        return False
                    return True
                return False
            if f[10] <= 0.500000:
                if f[2] <= 0.455534:
                    if f[3] <= 0.790570:
                        if f[1] <= 0.485714:
                            if f[7] <= 3.540884:
                                if f[7] <= 3.528408:
                                    if f[2] <= 0.316667:
                                        if f[2] <= 0.286364:
                                            if f[17] <= 0.095455:
                                                return True
                                            return True
                                        return not f[13] <= 0.5
                                    return True
                                return False
                            if f[2] <= 0.446657:
                                return True
                            if f[17] <= 0.066638:
                                return not f[2] <= 0.450099
                            return True
                        return False
                    return False
                if f[3] <= 0.425959:
                    if f[3] <= 0.394552:
                        if f[7] <= 4.209417:
                            if f[7] <= 4.175213:
                                if f[3] <= 0.100962:
                                    return False
                                if f[3] <= 0.248047:
                                    return True
                                return not f[17] <= 0.106443
                            return False
                        if f[23] <= 0.500000:
                            return True
                        return True
                    if f[17] <= 0.082906:
                        return False
                    if f[1] <= 0.025000:
                        return False
                    if f[7] <= 3.520764:
                        return False
                    if f[1] <= 0.122500:
                        return True
                    return not f[0] <= 0.033333
                if f[17] <= 0.098599:
                    if f[1] <= 0.012902:
                        return True
                    if f[23] <= 0.500000:
                        return False
                    if f[3] <= 0.458087:
                        return True
                    return True
                if f[7] <= 4.453697:
                    if f[3] <= 0.472136:
                        if f[17] <= 0.121324:
                            return False
                        if f[17] <= 0.302885:
                            return not f[7] <= 3.539612
                        return False
                    return True
                return True
            return False
        if f[1] <= 0.450000:
            return f[1] <= 0.006212
        return True
    if f[23] <= 0.500000:
        if f[3] <= 0.082843:
            if f[6] <= 0.282534:
                return False
            if f[7] <= 3.088801:
                if f[0] <= 0.822852:
                    if f[2] <= 0.291667:
                        return False
                    return not f[1] <= 0.521739
                if f[16] <= 0.500000:
                    return True
                return True
            return not f[5] <= 0.140625
        if f[17] <= 0.291667:
            if f[7] <= 0.698576:
                return True
            if f[7] <= 5.613847:
                if f[2] <= 0.361264:
                    if f[20] <= 0.500000:
                        return False
                    if f[14] <= 0.500000:
                        return not f[0] <= 0.379808
                    return False
                if f[2] <= 0.408333:
                    return not f[1] <= 0.26
                return False
            return not f[17] <= 0.012485
        return True
    if f[20] <= 0.500000:
        return True
    return True


def is_binary_string(bytes_to_check: bytes) -> bool:
    if not bytes_to_check:
        return False
    if _has_known_binary_signature(bytes_to_check):
        return True
    return _tree(_compute_features(bytes_to_check))


def _file_cache_key(path: str | bytes | Path) -> tuple:
    try:
        st = os.stat(path)
        return (os.fspath(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return (os.fspath(path), None, None)


@lru_cache(maxsize=1024)
def _is_binary_cached(key: tuple, check_extensions: bool) -> bool:
    path = key[0]
    if check_extensions and has_binary_extension(path):
        return True
    try:
        chunk = get_starting_chunk(path)
    except OSError:
        return False
    return is_binary_string(chunk)


def is_binary(path: str | bytes | Path, *, check_extensions: bool = True) -> bool:
    key = _file_cache_key(path)
    return _is_binary_cached(key, check_extensions)


def _clear_cache() -> None:
    _is_binary_cached.cache_clear()


# ===========================================================================
# JOB HELPER -- mpf() parallel runner + the mpf_task decorator.
# Behaviour-compatible with the original job helper; differences:
#   * no loguru dependency: logging goes through the stdlib module logger
#     (LOG), and ``mpf(..., logging=True)`` works again (it used to call
#     logger.enable(), which the simple stderr logger does not implement);
#   * multiprocessing / concurrent.futures / queue / signal / reprlib /
#     importlib.util are imported lazily where they are used, so
#     ``import mymodule`` stays cheap and a decorated function only pays
#     for multiprocessing when it actually spawns workers;
#   * _TaskRunner resolves the multiprocessing context on first use
#     instead of at decoration time;
#   * mpf_task-decorated runners expose .fn / .submit() helpers next to
#     the existing background-call ``__call__`` and parallel ``.map()``.
# ===========================================================================

from threading import Event, Semaphore, Thread

if TYPE_CHECKING:  # pragma: no cover - type checking only
    import concurrent.futures as cf
    import queue as queue_module
    from multiprocessing.pool import Pool as MpPool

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
        import reprlib

        super().__init__(f"{reprlib.repr(outcome.item)}: {outcome.error}")
        self.outcome = outcome


class Method(StrEnum):
    JOBLIB = "joblib"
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
EXECUTOR_METHODS: frozenset[Method] = frozenset({Method.PROCESS, Method.THREAD})
UNPICKLED_METHODS: frozenset[Method] = frozenset({Method.THREAD, Method.JOBLIB})


def values(outcomes: Iterable[Outcome[T, R]]) -> list[R]:
    return [cast("R", outcome.value) for outcome in outcomes if outcome.ok]


def failures(outcomes: Iterable[Outcome[T, R]]) -> list[Outcome[T, R]]:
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
    import signal

    with contextlib.suppress(ValueError):
        signal.signal(signal.SIGINT, signal.SIG_IGN)


@lru_cache(maxsize=1)
def _is_termux() -> bool:
    prefix = os.environ.get("PREFIX", "")
    return (
        "TERMUX_VERSION" in os.environ
        or "com.termux" in prefix
        or sys.platform == "android"
        or os.path.isdir("/data/data/com.termux/files/usr")
    )


def _cpu_count() -> int:
    counter = getattr(os, "process_cpu_count", os.cpu_count)
    return max(1, counter() or 1)


def _resolve_mp_context(mp_context: StartMethod | None) -> Any:
    import multiprocessing as mp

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


def _resolve_max_in_flight(requested: int | None, workers: int, chunksize: int, total: int) -> int:
    if requested is not None:
        if requested < 1:
            msg = "max_in_flight must be >= 1"
            raise ValueError(msg)
        return min(requested, total)
    return min(total, workers * chunksize * 2)


def _iter_chunks(packed: Iterable[Packed], chunksize: int) -> Iterator[Chunk]:
    chunk: Chunk = []
    for entry in packed:
        chunk.append(entry)
        if len(chunk) >= chunksize:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def _check_available(method: Method) -> None:
    import importlib.util

    if method is Method.JOBLIB and importlib.util.find_spec("joblib") is None:
        msg = "joblib is not installed (pip install 'joblib>=1.4')"
        raise MethodUnavailableError(msg)


def _check_picklable(task: _Task, method: Method) -> None:
    try:
        pickle.dumps(task)  # `pickle` is a lazy proxy; this imports it
    except Exception as exc:
        msg = (
            f"{method.value}: {task.func!r} cannot be pickled ({exc}); "
            "use a module-level function, or the 'thread' / 'joblib' method"
        )
        raise TypeError(msg) from exc


def _check_star_items(items: Sequence[Any]) -> None:
    for position, item in enumerate(items):
        if not isinstance(item, tuple | list):
            msg = f"starmap methods need tuple/list items, got {type(item).__name__} at position {position}"
            raise TypeError(msg)


def _run_joblib(
    task: _Task,
    packed: Iterable[Packed],
    workers: int,
    backend: str | None,
) -> Iterator[AnyOutcome]:
    from joblib import Parallel, delayed

    effective_backend = backend or ("threading" if _is_termux() else None)
    with Parallel(n_jobs=workers, backend=effective_backend, return_as="generator_unordered") as parallel:
        yield from parallel(delayed(task)(entry) for entry in packed)


def _make_executor(method: Method, workers: int, mp_ctx: Any, maxtasksperchild: int | None) -> cf.Executor:
    import concurrent.futures as cf
    import multiprocessing as mp

    match method:
        case Method.PROCESS:
            kwargs: dict[str, Any] = {
                "max_workers": workers,
                "mp_context": mp_ctx,
                "initializer": _ignore_sigint,
            }
            if maxtasksperchild is not None:
                kwargs["max_tasks_per_child"] = maxtasksperchild
                if mp_ctx.get_start_method() == "fork":
                    alt = "forkserver" if "forkserver" in mp.get_all_start_methods() else "spawn"
                    LOG.debug("max_tasks_per_child is incompatible with fork; using %s", alt)
                    kwargs["mp_context"] = mp.get_context(alt)
            return cf.ProcessPoolExecutor(**kwargs)
        case Method.THREAD:
            return cf.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mpf")
    msg = f"not an executor method: {method}"
    raise AssertionError(msg)


def _abort_executor(executor: cf.Executor) -> None:
    procs = list((getattr(executor, "_processes", None) or {}).values())
    executor.shutdown(wait=False, cancel_futures=True)
    terminate = getattr(executor, "terminate_workers", None)
    if callable(terminate):
        with contextlib.suppress(Exception):
            terminate()
        return
    for proc in procs:
        with contextlib.suppress(Exception):
            proc.terminate()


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
    import concurrent.futures as cf

    executor = _make_executor(method, workers, mp_ctx, maxtasksperchild)
    max_chunks = max(1, math.ceil(max_in_flight / max(1, chunksize)))
    pending: dict[cf.Future[list[AnyOutcome]], Chunk] = {}
    chunks = _iter_chunks(packed, chunksize)
    try:
        while True:
            while len(pending) < max_chunks:
                chunk = next(chunks, None)
                if chunk is None:
                    break
                try:
                    pending[executor.submit(_run_chunk, task, chunk)] = chunk
                except Exception as exc:
                    yield from _failed(chunk, exc)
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


def _on_apply_error(results: queue_module.SimpleQueue[AnyOutcome], index: int, item: Any, exc: BaseException) -> None:
    results.put(Outcome(index, item, error=f"{type(exc).__name__}: {exc}"))


def _apply_async(
    pool: MpPool,
    task: _Task,
    packed: Iterable[Packed],
    max_in_flight: int,
) -> Iterator[AnyOutcome]:
    import queue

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
            yield from pool.imap(task, packed, chunksize)
        case Method.IMAP_UNORDERED:
            yield from pool.imap_unordered(task, packed, chunksize)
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
        yield from _run_joblib(task, packed, workers, backend)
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
    except ImportError as exc:
        LOG.warning("progress backend %r is not installed; continuing without progress", kind)
        LOG.debug("progress import failure: %s", exc)
        return _NullProgress()


def _log_failure(outcome: AnyOutcome) -> None:
    import reprlib

    LOG.error("%s: %s", reprlib.repr(outcome.item), outcome.error)
    if outcome.traceback:
        LOG.debug("traceback for %s:\n%s", reprlib.repr(outcome.item), outcome.traceback)


@contextlib.contextmanager
def _managed_logging(enabled: bool) -> Generator[None, None, None]:
    """Temporarily surface this module's logs (mirrors the old loguru enable/disable)."""
    if not enabled:
        yield
        return
    gate_was = _DebugGate.enabled
    level_was = LOG.level
    handler: logging.Handler | None = None
    _DebugGate.enabled = True
    LOG.setLevel(logging.DEBUG)
    if not logging.root.handlers and not any(
        isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stderr for h in LOG.handlers
    ):
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(name)s %(levelname)s: %(message)s"))
        LOG.addHandler(handler)
    try:
        yield
    finally:
        _DebugGate.enabled = gate_was
        LOG.setLevel(level_was)
        if handler is not None:
            LOG.removeHandler(handler)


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
    logging: bool = False,
) -> list[Outcome[T, R]]:
    """Run *func* over *items* in parallel and return a list of :class:`Outcome`.

    ``method`` selects the execution backend (mp.Pool methods, the
    ``process``/``thread`` executor methods, or ``joblib``; see
    :class:`Method`).  With ``ordered=True`` (default) the returned list is
    in input order regardless of completion order; ``on_error='raise'``
    re-raises the first failure as :class:`TaskError` instead of collecting
    it.  Set ``logging=True`` (or :func:`enable_debug`) to see per-item
    failures and tracebacks on stderr.
    """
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
    seq: Sequence[T] = items if isinstance(items, Sequence) else list(items)
    total = len(seq)
    if total == 0:
        return []
    if chosen in STAR_METHODS:
        _check_star_items(seq)
    task = _Task(func, chosen in STAR_METHODS)
    if chosen not in UNPICKLED_METHODS:
        _check_picklable(task, chosen)
    with _managed_logging(logging):
        mp_ctx = _resolve_mp_context(mp_context)
        count = _resolve_workers(chosen, workers, total)
        size = _resolve_chunksize(chosen, chunksize, total, count)
        inflight_limit = _resolve_max_in_flight(max_in_flight, count, size, total)
        LOG.debug(
            "mpf start: method=%s workers=%s chunksize=%s max_in_flight=%s items=%s ctx=%s",
            chosen.value,
            count,
            size,
            inflight_limit,
            total,
            getattr(mp_ctx, "get_start_method", lambda: "default")(),
        )
        seen: dict[int, AnyOutcome] = {}
        reason: str | None = None
        bar = _make_progress(progress, total, description)
        runner = _select_runner(
            chosen,
            task,
            enumerate(seq),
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
            LOG.warning("interrupted; workers were shut down")
            raise
        except Exception as exc:
            LOG.error("%s aborted: %s: %s", chosen.value, type(exc).__name__, exc, exc_info=True)
            if on_error == "raise":
                msg = f"{chosen.value} aborted: {exc}"
                raise MpfError(msg) from exc
            reason = f"not completed: {type(exc).__name__}: {exc}"
        finally:
            bar.close()
        if len(seen) < total:
            reason = reason or "not completed: backend returned no result"
            for idx in range(total):
                if idx not in seen:
                    seen[idx] = Outcome(idx, seq[idx], error=reason)
        if ordered:
            return [seen[i] for i in range(total)]
        return list(seen.values())


_TRACKED_WORKERS: list[Thread] = []
_TRACKED_LOCK = threading.Lock()
_LAUNCH_LOCK = threading.Lock()
_Payload: TypeAlias = tuple[bool, Any, str | None, str | None]


def _track(worker: Thread) -> None:
    with _TRACKED_LOCK:
        _TRACKED_WORKERS.append(worker)


def active_tasks() -> list[Thread]:
    with _TRACKED_LOCK:
        _TRACKED_WORKERS[:] = [w for w in _TRACKED_WORKERS if w.is_alive()]
        return list(_TRACKED_WORKERS)


def join_tasks(timeout: float | None = None) -> None:
    for worker in active_tasks():
        worker.join(timeout=timeout)


def _child_entry(func: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any], conn: Any) -> None:
    try:
        try:
            payload: _Payload = (True, func(*args, **kwargs), None, None)
        except Exception as exc:
            payload = (False, None, f"{type(exc).__name__}: {exc}", traceback.format_exc())
        try:
            conn.send(payload)
        except Exception as exc:
            conn.send((False, None, f"{type(exc).__name__}: {exc}", None))
    finally:
        conn.close()


def _run_in_child(
    ctx: Any,
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    daemon: bool,
) -> _Payload:
    with _LAUNCH_LOCK:
        parent_conn, child_conn = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=_child_entry, args=(func, args, kwargs, child_conn), daemon=daemon)
        try:
            proc.start()
        except BaseException:
            parent_conn.close()
            raise
        finally:
            child_conn.close()
    try:
        try:
            payload: _Payload | None = parent_conn.recv()
        except EOFError:
            payload = None
        except Exception as exc:
            payload = (False, None, f"{type(exc).__name__}: {exc}", None)
    finally:
        parent_conn.close()
        proc.join()
    if payload is None:
        return (False, None, f"WorkerExited: process ended without a result (exit code {proc.exitcode})", None)
    return payload


def _resolve_decorated(module: str, qualname: str) -> Callable[..., Any]:
    obj: Any = importlib.import_module(module)
    for part in qualname.split("."):
        obj = getattr(obj, part)
    return cast("Callable[..., Any]", getattr(obj, "_func", obj))


class _RunnerFunc:
    def __init__(self, func: Callable[..., Any], module: str, qualname: str) -> None:
        self._func = func
        self._module = module
        self._qualname = qualname
        wraps(func)(self)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._func(*args, **kwargs)

    def __reduce__(self) -> tuple[Any, ...]:
        return (_resolve_decorated, (self._module, self._qualname))


class TaskHandle(Generic[R]):
    def __init__(self, index: int, item: Any, worker: Thread | None = None) -> None:
        self.index = index
        self.item = item
        self._worker = worker
        self._done = Event()
        self._outcome: Outcome[Any, R] | None = None

    def set_outcome(self, outcome: Outcome[Any, R]) -> None:
        self._outcome = outcome
        self._done.set()

    def done(self) -> bool:
        return self._done.is_set()

    @property
    def outcome(self) -> Outcome[Any, R]:
        self._done.wait()
        assert self._outcome is not None
        return self._outcome

    def result(self, timeout: float | None = None) -> R:
        if not self._done.wait(timeout):
            msg = f"Task timed out after {timeout}s"
            raise TimeoutError(msg)
        assert self._outcome is not None
        if not self._outcome.ok:
            raise TaskError(self._outcome)
        return cast("R", self._outcome.value)


class _TaskRunner(Generic[P, R]):
    """Callable wrapper returned by :func:`mpf_task`.

    Usage::

        @mpf_task(method="thread")
        def work(x): ...


        handle = work(1)  # background single call -> TaskHandle
        results = work.map(items)  # parallel run -> list[Outcome]
        direct = work.fn(1)  # plain synchronous call
    """

    def __init__(
        self,
        func: Callable[P, R],
        *,
        method: Method | str | None = None,
        workers: int | None = None,
        chunksize: int | None = None,
        max_in_flight: int | None = None,
        maxtasksperchild: int | None = None,
        progress: ProgressKind | None = None,
        ordered: bool = True,
        on_error: ErrorMode = "collect",
        mp_context: StartMethod | None = None,
        backend: str | None = None,
        description: str | None = None,
        logging: bool = False,
        daemon: bool = False,
    ) -> None:
        wraps(func)(self)
        for name, value in (("workers", workers), ("max_in_flight", max_in_flight)):
            if value is not None and value < 1:
                msg = f"{name} must be >= 1"
                raise ValueError(msg)
        self._func = func
        self._method = Method.parse(method) if method is not None else None
        self._workers = workers
        self._chunksize = chunksize
        self._max_in_flight = max_in_flight
        self._maxtasksperchild = maxtasksperchild
        self._progress = progress
        self._ordered = ordered
        self._on_error = on_error
        self._mp_context = mp_context
        self._backend = backend
        self._description = description or getattr(func, "__name__", "Processing")
        self._logging = logging
        self._daemon = daemon
        self._call_method = self._method or Method.THREAD
        self._in_process = self._call_method not in UNPICKLED_METHODS
        self._ctx: Any = None  # resolved lazily (see _resolved_ctx)
        limit = max_in_flight or workers or _resolve_workers(self._call_method, None, 64)
        self._semaphore = Semaphore(limit)

    # -- the wrapped function -------------------------------------------------
    @property
    def fn(self) -> Callable[P, R]:
        """The undecorated function (plain synchronous call)."""
        return self._func

    def _target(self) -> Callable[..., Any]:
        module = getattr(self._func, "__module__", None)
        name = getattr(self._func, "__qualname__", "")
        mod = sys.modules.get(module) if module else None
        if mod is not None and "." not in name and getattr(mod, name, None) is self:
            return _RunnerFunc(self._func, cast("str", module), name)
        return self._func

    def _resolved_ctx(self) -> Any:
        # The multiprocessing context is resolved on first use so that
        # decorating a function never imports multiprocessing by itself.
        if self._ctx is None:
            self._ctx = _resolve_mp_context(self._mp_context) if self._in_process else False
        return self._ctx or None

    def _supervise(self, handle: TaskHandle[R], args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        outcome: Outcome[Any, R] | None = None
        try:
            with self._semaphore:
                if self._in_process:
                    ok, value, error, tb = _run_in_child(
                        self._resolved_ctx(), self._target(), args, kwargs, self._daemon
                    )
                else:
                    try:
                        ok, value, error, tb = True, self._func(*args, **kwargs), None, None
                    except Exception as exc:
                        ok, value, error, tb = False, None, f"{type(exc).__name__}: {exc}", traceback.format_exc()
            outcome = Outcome(
                handle.index,
                handle.item,
                value=value if ok else None,
                error=None if ok else (error or "unknown error"),
                traceback=tb,
            )
        except Exception as exc:
            outcome = Outcome(
                handle.index,
                handle.item,
                error=f"{type(exc).__name__}: {exc}",
                traceback=traceback.format_exc(),
            )
        finally:
            if outcome is None:
                outcome = Outcome(handle.index, handle.item, error="WorkerExited: task ended without an outcome")
            handle.set_outcome(outcome)

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> TaskHandle[R]:
        item_repr = (args, kwargs) if kwargs else (args[0] if len(args) == 1 else args)
        handle: TaskHandle[R] = TaskHandle(0, item_repr)
        worker = Thread(
            target=self._supervise,
            args=(handle, args, kwargs),
            name=f"mpf-{getattr(self._func, '__name__', 'task')}",
            daemon=self._daemon,
        )
        handle._worker = worker
        worker.start()
        _track(worker)
        return handle

    def submit(self, *args: P.args, **kwargs: P.kwargs) -> TaskHandle[R]:
        """Alias for calling the decorated function (background single task)."""
        return self(*args, **kwargs)

    def map(
        self,
        items: Iterable[Any],
        *,
        method: Method | str | None = None,
        workers: int | None = None,
        chunksize: int | None = None,
        max_in_flight: int | None = None,
        maxtasksperchild: int | None = None,
        progress: ProgressKind | None = None,
        ordered: bool | None = None,
        on_error: ErrorMode | None = None,
        mp_context: StartMethod | None = None,
        backend: str | None = None,
        description: str | None = None,
        logging: bool | None = None,
    ) -> list[Outcome[Any, R]]:
        """Run *func* over *items* in parallel (same parameters as :func:`mpf`)."""
        if method is not None:
            effective_method = Method.parse(method)
        else:
            effective_method = self._method or Method.IMAP_UNORDERED
        return mpf(
            self._target(),
            items,
            method=effective_method,
            workers=workers if workers is not None else self._workers,
            chunksize=chunksize if chunksize is not None else self._chunksize,
            max_in_flight=max_in_flight if max_in_flight is not None else self._max_in_flight,
            maxtasksperchild=maxtasksperchild if maxtasksperchild is not None else self._maxtasksperchild,
            progress=progress if progress is not None else self._progress,
            ordered=ordered if ordered is not None else self._ordered,
            on_error=on_error if on_error is not None else self._on_error,
            mp_context=mp_context if mp_context is not None else self._mp_context,
            backend=backend if backend is not None else self._backend,
            description=description if description is not None else self._description,
            logging=logging if logging is not None else self._logging,
        )


def mpf_task(
    func: Callable[P, R] | None = None,
    *,
    method: Method | str | None = None,
    workers: int | None = None,
    chunksize: int | None = None,
    max_in_flight: int | None = None,
    maxtasksperchild: int | None = None,
    progress: ProgressKind | None = None,
    ordered: bool = True,
    on_error: ErrorMode = "collect",
    mp_context: StartMethod | None = None,
    backend: str | None = None,
    description: str | None = None,
    logging: bool = False,
    daemon: bool = False,
) -> _TaskRunner[P, R] | Callable[[Callable[P, R]], _TaskRunner[P, R]]:
    """Use the parallel job helper as a decorator.

    Both forms work::

        @mpf_task  # defaults (thread backend)
        def work(x): ...


        @mpf_task(method="imap_unordered", workers=4, ordered=True)
        def work(x): ...

    The decorated object is a :class:`_TaskRunner`:

    * ``work(items)`` / ``work.submit(x)`` -- run ONE call in the background
      (in a thread, or an isolated child process for process methods) and
      return a :class:`TaskHandle` immediately; ``handle.result()`` waits
      for the value (raises :class:`TaskError` on failure);
    * ``work.map(items)`` -- run the function over many items in parallel
      with the configured backend, returning ``list[Outcome]`` (see
      :func:`mpf`, :func:`values`, :func:`failures`);
    * ``work.fn(x)`` -- call the plain function synchronously;
    * ``mymodule.join_tasks()`` waits for all outstanding handles.

    The wrapper preserves the wrapped function's metadata (``__name__``,
    ``__doc__``, ...) and stays picklable when it decorates a module-level
    function, so it can be used directly as a worker for process backends.
    """

    def _decorate(fn: Callable[P, R]) -> _TaskRunner[P, R]:
        return _TaskRunner(
            fn,
            method=method,
            workers=workers,
            chunksize=chunksize,
            max_in_flight=max_in_flight,
            maxtasksperchild=maxtasksperchild,
            progress=progress,
            ordered=ordered,
            on_error=on_error,
            mp_context=mp_context,
            backend=backend,
            description=description,
            logging=logging,
            daemon=daemon,
        )

    if func is not None:
        return _decorate(func)
    return _decorate


# ===========================================================================
# SIMPLE LOGGER -- a tiny drop-in stderr logger (kept from the original).
# Internal module code logs through the stdlib ``LOG`` logger instead (see
# enable_debug()); this ``logger`` object is kept for backwards
# compatibility with code that imported it from the old module.
# ===========================================================================


class SimpleLogger:
    _LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}

    def __init__(self) -> None:
        self._threshold = 20

    def remove(self) -> None:
        return None

    def add(self, sink: object, level: str = "INFO") -> int:
        self._threshold = self._LEVELS.get(str(level).upper(), 20)
        return 0

    def _log(self, level: str, message: object) -> None:
        if self._LEVELS[level] >= self._threshold:
            sys.stderr.write(f"{level}: {message}\n")

    def debug(self, message: object) -> None:
        self._log("DEBUG", message)

    def info(self, message: object) -> None:
        self._log("INFO", message)

    def warning(self, message: object) -> None:
        self._log("WARNING", message)

    def error(self, message: object) -> None:
        self._log("ERROR", message)


# ===========================================================================
#  Advanced Logger
# ===========================================================================
