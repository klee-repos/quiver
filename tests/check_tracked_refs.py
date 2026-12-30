#!/usr/bin/env python3
"""Repo hygiene gate: no TRACKED file may reference a source file git does not carry.

`git commit -am` does not stage a new file, so a reference to it can ship while the file stays
on disk, and the box then fails to load it. The search starts from
`git ls-files --others --exclude-standard` and asks whether anything tracked names those files.

Not caught: a deleted tracked path, a dynamically built path, a reference from an untracked
file, a gitignored file, and a file outside `CODE_SUFFIXES`.

Exit 0: nothing untracked is referenced (not "every path resolves"). Exit 1: a reference was
found. Exit 2: the check could not run.
"""

from __future__ import annotations

import argparse
import ast
import importlib.machinery
import posixpath
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

# Only importable or executable sources count, so the box's untracked `.gcp-provisioned` is
# not flagged. Widen only with a precision case in test_tracked_refs.py.
CODE_SUFFIXES = {".py", ".mjs", ".js", ".cjs", ".ts", ".tsx", ".sh", ".bash",
                 # systemd units: a tracked script can install one that git does not carry.
                 ".service", ".timer"}

# Referrers that cannot break a tick: a doc naming a missing file must not block `sync.sh`.
DOC_SUFFIXES = {".md", ".rst", ".adoc", ".txt"}

# Opt-out markers, for a tracked file with path-shaped strings it does not depend on.
# Assembled from fragments so this module does not exempt itself.
_IGNORE_FILE = "check-tracked-refs" + ": ignore-file"   # whole file is never a referrer
_IGNORE_LINE = "check-tracked-refs" + ": ignore"        # this one line is never a referrer

# Comment marker per language: a path inside a comment is a mention, not a dependency.
_COMMENT_MARKERS = {
    ".py": ("#",), ".sh": ("#",), ".bash": ("#",), ".yaml": ("#",), ".yml": ("#",),
    ".toml": ("#",), ".cfg": ("#",), ".ini": ("#",), ".tf": ("#", "//"),
    ".js": ("//",), ".mjs": ("//",), ".cjs": ("//",), ".ts": ("//",), ".tsx": ("//",),
}


class GitUnavailable(RuntimeError):
    """git could not answer a question this check depends on."""


def _git(root: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", root, *args],
                          capture_output=True, text=True)


def _git_ok(root: str, *args: str) -> str:
    """Run git and require success.

    Fails closed: an error raises GitUnavailable, so the `sync.sh` deploy gate never reads
    "could not look" as clean.
    """
    r = _git(root, *args)
    if r.returncode != 0:
        raise GitUnavailable(f"`git {' '.join(args)}` failed ({r.returncode}): "
                             f"{r.stderr.strip() or 'no stderr'}")
    return r.stdout


def repo_root(start: str) -> str | None:
    r = _git(start, "rev-parse", "--show-toplevel")
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def untracked_code(root: str) -> list[str]:
    """Files that exist, are not tracked, are not ignored, and are source."""
    out = _git_ok(root, "ls-files", "--others", "--exclude-standard", "-z")
    return sorted(p for p in out.split("\0")
                  if p and PurePosixPath(p).suffix in CODE_SUFFIXES)


class Source:
    """The set of tracked files to search: the working tree, or the commit `rev`.

    `run_e2e.sh` checks the working tree. `sync.sh` must check the commit, because the box pulls
    commits and uncommitted work must not block a deploy. The suspect set comes from the working
    tree in both cases.
    """

    def __init__(self, root: str, rev: str | None = None) -> None:
        self.root = root
        self.rev = rev

    def label(self) -> str:
        return f"commit {self.rev}" if self.rev else "the working tree"

    def files(self) -> list[str]:
        if self.rev:
            out = _git_ok(self.root, "ls-tree", "-r", "--name-only", "-z", self.rev)
        else:
            out = _git_ok(self.root, "ls-files", "-z")
        return [p for p in out.split("\0") if p]

    def read(self, rel: str) -> str | None:
        if self.rev:
            r = _git(self.root, "show", f"{self.rev}:{rel}")
            return r.stdout if r.returncode == 0 else None
        try:
            return (Path(self.root) / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def grep(self, needle: str) -> list[tuple[str, int, str]]:
        """Fixed-string search over the tracked files of this source.

        Fixed strings only: BSD/macOS git regex has no `\\b` and silently matches nothing. Apply
        boundary rules in Python.
        """
        args = ["grep", "-n", "-I", "--no-color", "-F", "-e", needle]
        if self.rev:
            args.append(self.rev)
        r = _git(self.root, *args)
        if r.returncode not in (0, 1):        # 1 = no match; anything else is a real error
            raise GitUnavailable(f"`git grep` failed ({r.returncode}) searching for {needle!r}: "
                                 f"{r.stderr.strip() or 'no stderr'}")
        out = []
        for line in r.stdout.splitlines():
            rest = line
            if self.rev:                       # `git grep <rev>` prefixes each hit with `<rev>:`
                if not rest.startswith(self.rev + ":"):
                    continue
                rest = rest[len(self.rev) + 1:]
            f, _, tail = rest.partition(":")
            n, _, text = tail.partition(":")
            if n.isdigit():
                out.append((f, int(n), text.strip()))
        return out

    def grep_files(self, needle: str) -> set[str]:
        return {f for f, _, _ in self.grep(needle)}


def module_of(rel: str) -> str | None:
    """The dotted module a repo-relative .py path would be imported as."""
    p = PurePosixPath(rel)
    if p.suffix != ".py":
        return None
    parts = p.parent.parts if p.name == "__init__.py" else (*p.parent.parts, p.stem)
    return ".".join(parts) if parts else None


def satisfied_outside_repo(root: str, dotted: str) -> bool:
    """True when `dotted`'s top-level name comes from the stdlib or an installed package.

    A scratch `json.py` at the root is not what `import json` loads. The probe excludes the repo
    from the search path, so the shadow file cannot answer for itself.
    """
    top = dotted.split(".")[0]
    if top in getattr(sys, "stdlib_module_names", frozenset()):
        return True
    try:
        rootp = Path(root).resolve()
        elsewhere = [p for p in sys.path
                     if p and Path(p).resolve() != rootp]
        spec = importlib.machinery.PathFinder.find_spec(top, elsewhere)
    except (ImportError, ValueError, OSError, AttributeError):
        return False
    return spec is not None


def _package_of(rel: str) -> tuple[str, ...]:
    """The dotted package a repo-relative .py file lives in."""
    p = PurePosixPath(rel)
    return p.parent.parts if p.name != "__init__.py" else p.parent.parts


def _imported_modules(rel: str, src: str) -> dict[str, int]:
    """Every dotted module `rel` imports -> the first line that imports it.

    Parsed with the AST, not grepped. `from PKG import NAME` also yields `PKG.NAME`, every dotted
    prefix is yielded too (the parent `__init__.py` files), and relative imports resolve against
    the file's own package.
    """
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return {}
    pkg = _package_of(rel)
    out: dict[str, int] = {}

    def note(dotted: str, line: int) -> None:
        parts = [p for p in dotted.split(".") if p]
        for i in range(1, len(parts) + 1):
            out.setdefault(".".join(parts[:i]), line)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                note(a.name, node.lineno)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                # `from .x import y` / `from ..x import y` -- resolve against this file's package.
                base = pkg[:len(pkg) - (node.level - 1)] if node.level > 1 else pkg
                if len(pkg) < node.level - 1:
                    continue                     # escapes the repo root; not our business
                mod = ".".join((*base, *(node.module.split(".") if node.module else ())))
            else:
                mod = node.module or ""
            if not mod:
                continue
            note(mod, node.lineno)
            for a in node.names:
                if a.name != "*":
                    note(f"{mod}.{a.name}", node.lineno)
    return out


def _in_comment(text: str, needle: str, suffix: str) -> bool:
    """True when `needle` sits after this language's comment marker on the line."""
    i = text.find(needle)
    if i < 0:
        return False
    for marker in _COMMENT_MARKERS.get(suffix, ("#", "//")):
        j = text.find(marker)
        if 0 <= j < i:
            return True
    return False


def _docstring_lines(src: "Source", rel: str) -> set[int]:
    """Line numbers covered by docstrings in a tracked .py file; a path named there is no dependency."""
    try:
        text = src.read(rel)
        if text is None:
            return set()
        tree = ast.parse(text)
    except (OSError, SyntaxError):
        return set()
    lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)):
            lines.update(range(first.lineno, (first.end_lineno or first.lineno) + 1))
    return lines


def _whole_path(text: str, path: str) -> bool:
    """True when `path` appears in `text` as a whole path, not inside a longer one.

    A leading `/` counts only when the whole token is rooted (`/`, `~`, `$VAR`, `./`), so
    `/opt/quiver/tick.py` matches and `vendor/lib/x.py` does not match `lib/x.py`.
    """
    for m in re.finditer(rf"(?<![\w.\-]){re.escape(path)}(?![\w.\-/])", text):
        i = m.start()
        if i == 0 or text[i - 1] != "/":
            return True                       # the token starts at the match itself
        j = i - 1                             # walk back over the rest of the path token
        while j > 0 and text[j - 1] in "/.-_~${}" or (j > 0 and text[j - 1].isalnum()):
            j -= 1
        if text[j] in "/~$." :                # rooted: /abs, ~/home, $VAR/, ./rel
            return True
    return False


_SPECIFIER = re.compile(r"(?:\.{1,2}/)(?:[\w.\-]+/)*[\w.\-]+")


def _relative_targets(text: str, referrer: str) -> set[str]:
    """Every `./x` / `../y/z` specifier in `text`, RESOLVED against the referrer's directory.

    The caller requires an exact match with the suspect: a basename match would flag any
    same-named file.
    """
    parent = PurePosixPath(referrer).parent
    out = set()
    for m in _SPECIFIER.finditer(text):
        out.add(posixpath.normpath(str(parent / m.group(0))).lstrip("./") or m.group(0))
    return out


def exempt_referrers(src: "Source") -> set[str]:
    """Tracked files that opted out of being referrers; the summary lists them."""
    return src.grep_files(_IGNORE_FILE)


def violations(src: "Source", suspects: list[str]) -> list[dict]:
    tracked_py = [f for f in src.files() if f.endswith(".py")]
    found: list[dict] = []
    seen: set[tuple[str, int, str]] = set()

    def add(referrer: str, line: int, target: str, how: str, text: str) -> None:
        key = (referrer, line, target)
        if key not in seen:
            seen.add(key)
            found.append({"referrer": referrer, "line": line, "target": target,
                          "how": how, "text": text[:160]})

    _doc_cache: dict[str, set[int]] = {}
    exempt_files = exempt_referrers(src)

    def is_prose(referrer: str, line: int, text: str, needle: str) -> bool:
        """A mention that cannot make anything fail to load. See DOC_SUFFIXES/_in_comment."""
        if referrer in exempt_files or _IGNORE_LINE in text:
            return True
        suffix = PurePosixPath(referrer).suffix
        if suffix in DOC_SUFFIXES or _in_comment(text, needle, suffix):
            return True
        if suffix == ".py":
            if referrer not in _doc_cache:
                _doc_cache[referrer] = _docstring_lines(src, referrer)
            return line in _doc_cache[referrer]
        return False

    # Parse every tracked .py once, not once per suspect.
    import_index: dict[str, list[tuple[str, int, str]]] = {}
    module_owner: set[str] = set()               # dotted modules a TRACKED file already provides
    if any(module_of(u) for u in suspects):
        for f in tracked_py:
            owner = module_of(f)
            if owner:
                module_owner.add(owner)
            text = src.read(f)
            if text is None:
                continue
            lines = text.splitlines()
            for mod, line in _imported_modules(f, text).items():
                text = lines[line - 1].strip() if 0 < line <= len(lines) else ""
                import_index.setdefault(mod, []).append((f, line, text))

    for u in suspects:
        # 1. The repo-relative path, verbatim. Catches tests/run_e2e.sh's SUITES entries and any
        #    shell/config that names a file by its path.
        for f, n, t in src.grep(u):
            if _whole_path(t, u) and not is_prose(f, n, t, u):
                add(f, n, u, "path reference", t)

        # 2. Python imports, resolved by AST rather than by pattern (see _imported_modules).
        mod = module_of(u)
        if mod:
            # A dotted name that a TRACKED file already provides resolves to that file, not this one.
            if mod not in module_owner and not satisfied_outside_repo(src.root, mod):
                for f, n, text in import_index.get(mod, []):
                    if not is_prose(f, n, text, mod):
                        add(f, n, u, f"imports {mod}", text)
        else:
            # 3. Non-Python: an explicit RELATIVE specifier (ESM `./availability.mjs`). git greps the
            #    basename; Python resolves each specifier and requires it to point at this suspect.
            base = PurePosixPath(u).name
            for f, n, t in src.grep(base):
                if u in _relative_targets(t, f) and not is_prose(f, n, t, base):
                    add(f, n, u, "relative import specifier", t)
    return found


def main(argv: list[str]) -> int:
    """Exit 0 = clean, 1 = a tracked file references an untracked source file, 2 = could not
    check. 2 is distinct so that `sync.sh` never deploys on a check that did not run.
    """
    try:
        return _run(argv)
    except GitUnavailable as e:
        print(f"CANNOT CHECK — {e}", file=sys.stderr)
        print("Refusing to report a clean tree from an incomplete answer.", file=sys.stderr)
        print("0 checks passed, 1 failed")
        return 2


def _run(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        description="Fail if a tracked file references a source file git is not carrying.")
    ap.add_argument("path", nargs="?", default=".", help="anywhere inside the repo")
    ap.add_argument("--rev", metavar="REF",
                    help="search the files in REF (e.g. HEAD) instead of the working tree. "
                         "Use this on the DEPLOY path: a commit is what the box pulls, so an "
                         "in-progress edit must not block a re-deploy of a clean HEAD.")
    args = ap.parse_args(argv[1:])

    root = repo_root(args.path)
    if root is None:
        print(f"{args.path}: not a git repository — nothing to check")
        print("PASS (no-op)")
        return 0

    # The suspect set is the working tree either way: the question is always "does the code
    # being shipped name a file that is sitting on this disk instead of in git?"
    suspects = untracked_code(root)
    if not suspects:
        print("no untracked-and-unignored source files — nothing can be referenced")
        print("PASS (no-op)")
        return 0

    src = Source(root, args.rev)
    print(f"searching {src.label()} for references to "
          f"{len(suspects)} untracked, unignored source file(s):")
    for u in suspects:
        print(f"  ? {u}")
    for x in sorted(exempt_referrers(src)):
        print(f"  (not searched as a referrer, opted out: {x})")
    bad = violations(src, suspects)
    checked = len(suspects)
    if not bad:
        print(f"\nnone of them is referenced by {src.label()}")
        print(f"{checked} checks passed, 0 failed")
        return 0

    culprits = sorted({v["target"] for v in bad})
    where = f"{src.label().upper()} REFERENCES" if src.rev else "TRACKED CODE REFERENCES"
    print(f"\n{where} UNTRACKED FILES — what git carries would not include them:")
    for v in bad:
        print(f"  {v['referrer']}:{v['line']}  ->  {v['target']}   [{v['how']}]")
        print(f"      {v['text']}")
    print("\nFix each one, then re-run:")
    for c in culprits:
        print(f"  rm {c}   /   git add {c}")
    print("  Delete the file (or the reference) if it is a stray; `git add` it if it ships.")
    print(f"\n{checked - len(culprits)} checks passed, {len(culprits)} failed")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
