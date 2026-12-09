from pathlib import Path
from typing import Any


def atomic_write(path: Path, data: Any) -> None:
    import os

    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
