"""Crash-safe atomic text write: a temp file in the same directory, then os.replace."""

from __future__ import annotations

import os
from pathlib import Path


def atomic_write_text(path, text: str, *, encoding: str = "utf-8") -> None:
    """Write ``text`` to ``path`` atomically (temp file + os.replace).

    Creates parent dirs as needed. The temp file lives in the same directory so
    the final ``os.replace`` is a same-filesystem rename (atomic on POSIX).
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.parent / (p.name + ".tmp")
    tmp.write_text(text, encoding=encoding)
    os.replace(tmp, p)
