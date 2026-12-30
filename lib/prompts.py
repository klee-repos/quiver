"""Prompt loader: every LLM prompt lives in prompts/*.md, not in code.

``load_prompt('name')`` reads ``prompts/name.md`` (sub-paths like 'a/b' map to
``prompts/a/b.md``). Pass ``**kwargs`` ONLY when the prompt is a Python ``.format``
template; without kwargs it is returned raw, so its braces pass through.

Cached after the first read: a long-running process sees a prompt edit only after a restart.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"


@lru_cache(maxsize=None)
def _read(name: str) -> str:
    path = PROMPTS_DIR / f"{name}.md"
    if not path.exists():
        raise FileNotFoundError(f"prompt not found: {path}")
    return path.read_text(encoding="utf-8")


def load_prompt(name: str, **kwargs) -> str:
    """Return prompts/<name>.md. With kwargs, ``.format(**kwargs)`` the template;
    without, return it raw."""
    text = _read(name)
    return text.format(**kwargs) if kwargs else text
