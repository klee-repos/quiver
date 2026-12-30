#!/usr/bin/env python3
"""E2E for the untracked-reference guard: ``check_tracked_refs.py`` run as a subprocess against
throwaway git repos.

Both halves matter: it must detect real references, and it must stay silent on the ordinary.
Each fixture isolates the global git config, HOME and identity, so the developer's machine
never decides a case.

This file writes fixtures by name, so it opts out of being a referrer:
check-tracked-refs: ignore-file
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GUARD = REPO / "tests" / "check_tracked_refs.py"
PY = sys.executable

PASS = 0
FAIL = 0
_TMPDIRS: list[Path] = []


def ok(label: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}" + (f"\n         {detail}" if detail else ""))


class Fixture:
    """A real, hermetic git repo in a temp dir."""

    def __init__(self, init: bool = True) -> None:
        self.d = Path(tempfile.mkdtemp(prefix="quiver-refs-"))
        _TMPDIRS.append(self.d)
        self.env = {
            **os.environ,
            "HOME": str(self.d),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            # XDG_CONFIG_HOME also sources a global gitignore (~/.config/git/ignore); inherited, the
            # developer's excludes would decide the precision cases.
            "XDG_CONFIG_HOME": str(self.d / ".xdg"),
            "GIT_AUTHOR_NAME": "quiver-test", "GIT_AUTHOR_EMAIL": "quiver@test.invalid",
            "GIT_COMMITTER_NAME": "quiver-test", "GIT_COMMITTER_EMAIL": "quiver@test.invalid",
        }
        if init:
            self.git("init", "-q", "-b", "main", ".")

    def git(self, *a: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *a], cwd=self.d, env=self.env,
                              capture_output=True, text=True)

    def write(self, rel: str, text: str) -> Path:
        p = self.d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def track(self, *rels: str, msg: str = "c") -> None:
        """Commit exactly these paths (never `add -A`), so each case states its tracked and untracked sets."""
        self.git("add", "--", *rels)
        r = self.git("commit", "-qm", msg)
        assert r.returncode == 0, f"fixture commit failed: {r.stderr}"

    def guard(self) -> subprocess.CompletedProcess:
        """Run the REAL guard, as a subprocess, with the fixture as CWD."""
        return subprocess.run([PY, str(GUARD)], cwd=self.d, env=self.env,
                              capture_output=True, text=True)


# --------------------------------------------------------------------------- detection


def case_clean() -> None:
    f = Fixture()
    f.write("a.py", "x = 1\n")
    f.track("a.py")
    r = f.guard()
    ok("D1: a clean tree exits 0", r.returncode == 0, r.stdout + r.stderr)
    ok("D1: and says so with the suite's no-op marker", "PASS (no-op)" in r.stdout, r.stdout)


def case_python_from_import() -> None:
    """A function-level `from lib import benchmark as …` is caught, though the file holds neither
    the path nor `lib.benchmark`.
    """
    f = Fixture()
    f.write("lib/__init__.py", "")
    f.write("tick.py", "def rows():\n    from lib import benchmark as benchmark_lib\n"
                       "    return benchmark_lib\n")
    f.track("lib/__init__.py", "tick.py")
    f.write("lib/benchmark.py", "def window_return():\n    return None\n")
    r = f.guard()
    ok("D2: `from lib import benchmark as x` -> untracked lib/benchmark.py is caught",
       r.returncode == 1, r.stdout + r.stderr)
    ok("D2: names the referring file and line", "tick.py:2" in r.stdout, r.stdout)
    ok("D2: names the untracked target", "lib/benchmark.py" in r.stdout, r.stdout)
    ok("D2: prints the remedy", "git add lib/benchmark.py" in r.stdout, r.stdout)


def case_python_dotted_and_multiline() -> None:
    f = Fixture()
    f.write("lib/__init__.py", "")
    f.write("dotted.py", "import lib.bench\n")
    f.write("paren.py", "from lib import (\n    other,\n    bench,\n)\n")
    f.track("lib/__init__.py", "dotted.py", "paren.py")
    f.write("lib/bench.py", "x = 1\n")
    r = f.guard()
    ok("D3: `import lib.bench` is caught", "dotted.py:1" in r.stdout, r.stdout)
    ok("D3: a parenthesized multi-line `from lib import (…, bench, …)` is caught "
       "(AST, not regex)", "paren.py:1" in r.stdout, r.stdout)
    ok("D3: exits 1", r.returncode == 1, r.stdout)


def case_shell_suite_path() -> None:
    """A shell script naming a suite file by path is caught."""
    f = Fixture()
    f.write("run_e2e.sh", 'SUITES=(\n  "e2e-benchmark|tests/test_e2e_benchmark.py"\n)\n')
    f.track("run_e2e.sh")
    f.write("tests/test_e2e_benchmark.py", "print(1)\n")
    r = f.guard()
    ok("D4: a suite path in a tracked shell array is caught", r.returncode == 1, r.stdout)
    ok("D4: names run_e2e.sh:2", "run_e2e.sh:2" in r.stdout, r.stdout)


def case_esm_relative() -> None:
    f = Fixture()
    f.write("run/decide.mjs", 'import { a } from "./availability.mjs";\n')
    f.track("run/decide.mjs")
    f.write("run/availability.mjs", "export const a = 1;\n")
    r = f.guard()
    ok("D5: ESM `./availability.mjs` -> untracked sibling is caught", r.returncode == 1, r.stdout)
    ok("D5: names run/decide.mjs:1", "run/decide.mjs:1" in r.stdout, r.stdout)


def case_merge_conflict() -> None:
    """A tree mid-merge still gets a verdict (the guard reads `ls-files --others`, not HEAD)."""
    f = Fixture()
    f.write("shared.txt", "base\n")
    f.write("lib/__init__.py", "")
    f.write("tick.py", "def rows():\n    from lib import benchmark as b\n    return b\n")
    f.track("shared.txt", "lib/__init__.py", "tick.py")
    f.git("checkout", "-q", "-b", "other")
    f.write("shared.txt", "other side\n")
    f.track("shared.txt", msg="other")
    f.git("checkout", "-q", "main")
    f.write("shared.txt", "main side\n")
    f.track("shared.txt", msg="main")
    m = f.git("merge", "other")
    f.write("lib/benchmark.py", "x = 1\n")
    r = f.guard()
    ok("D6: fixture really is mid-merge", (f.d / ".git" / "MERGE_HEAD").exists(),
       f"merge rc={m.returncode}")
    # returncode==1 alone is not enough: an uncaught traceback also exits 1.
    ok("D6: still catches the violation mid-merge",
       r.returncode == 1 and "lib/benchmark.py" in r.stdout and "Traceback" not in r.stderr,
       f"rc={r.returncode}\n{r.stdout}\n{r.stderr}")


# --------------------------------------------------------------------------- precision


def case_basename_collision() -> None:
    """A scratch copy of a file whose basename is mentioned all over the repo gives no hit."""
    f = Fixture()
    f.write("README.md", "Run analyze.py to score a ticker. See analyze.py for details.\n")
    f.write("TICK.md", "`analyze.py` is the entry point; analyze.py writes reports.\n")
    f.write("runner.sh", "python3 analyze.py --ticker AAPL\n")
    f.track("README.md", "TICK.md", "runner.sh")
    f.write("scratch/analyze.py", "x = 1\n")
    r = f.guard()
    ok("P1: a scratch copy whose BASENAME is all over the repo is silent",
       r.returncode == 0, r.stdout)
    ok("P1: and it did look at it (reported as accounted-for, not skipped)",
       "scratch/analyze.py" in r.stdout and "0 failed" in r.stdout, r.stdout)


def case_substring_path() -> None:
    """`lib/x.py` must not match inside `sublib/x.py`, nor `benchmark.py` inside
    `test_e2e_benchmark.py`.
    """
    f = Fixture()
    f.write("ref.sh", 'A="sublib/x.py"\nB="tests/test_e2e_benchmark.py"\n')
    f.write("tests/test_e2e_benchmark.py", "print(1)\n")
    f.track("ref.sh", "tests/test_e2e_benchmark.py")
    f.write("lib/x.py", "x = 1\n")
    f.write("benchmark.py", "x = 1\n")
    r = f.guard()
    ok("P2: a path that is only a SUBSTRING of a tracked mention is silent",
       r.returncode == 0, r.stdout)


def case_non_code_extension() -> None:
    """The box's `.gcp-provisioned` (untracked, not ignored, named by tracked terraform) is not flagged."""
    f = Fixture()
    f.write("main.tf", 'if [ -f /opt/quiver/.gcp-provisioned ]; then :; fi\n')
    f.write("notes.md", "see scratch/design.md\n")
    f.track("main.tf", "notes.md")
    f.write(".gcp-provisioned", "")
    f.write("scratch/design.md", "# notes\n")
    r = f.guard()
    ok("P3: untracked non-source files referenced by tracked files are not this defect",
       r.returncode == 0, r.stdout)
    ok("P3: reported as a no-op (they never entered the suspect set)",
       "PASS (no-op)" in r.stdout, r.stdout)


def case_typescript_nodenext() -> None:
    """`./agent.js` naming `agent.ts` is correct TypeScript NodeNext and is not flagged."""
    f = Fixture()
    f.write("agent/agent.ts", "export const x = 1;\n")
    f.write("agent/validate.ts", 'import { x } from "./agent.js";\n')
    f.track("agent/agent.ts", "agent/validate.ts")
    # An unrelated untracked .mjs, so the relative-specifier rule runs: with nothing untracked
    # the guard short-circuits and this case passes vacuously.
    f.write("agent/scratch.mjs", "export const y = 2;\n")
    r = f.guard()
    ok("P4: TS NodeNext .js->.ts specifiers are not flagged", r.returncode == 0, r.stdout)
    ok("P4: and the specifier rule really ran (suspect set was non-empty)",
       "agent/scratch.mjs" in r.stdout and "PASS (no-op)" not in r.stdout, r.stdout)


def case_specifier_is_directory_aware() -> None:
    """A relative specifier resolves from its own file's directory; a same-named file is no match."""
    f = Fixture()
    f.write("agent/agent.ts", "export const x = 1;\n")
    f.write("agent/validate.ts", 'import { x } from "./agent.js";\n')
    f.track("agent/agent.ts", "agent/validate.ts")
    f.write("vendor/sdk/agent.js", "export const x = 1;\n")     # same basename, different dir
    quiet = f.guard()
    ok("P10: a same-basename file in an UNRELATED directory is not flagged",
       quiet.returncode == 0, quiet.stdout)

    # ...and the same specifier DOES fire when it really does resolve to the untracked file.
    g = Fixture()
    g.write("agent/validate.ts", 'import { x } from "./agent.js";\n')
    g.track("agent/validate.ts")
    g.write("agent/agent.js", "export const x = 1;\n")          # exactly where it resolves
    hit = g.guard()
    ok("P10: but the file the specifier actually resolves to IS flagged",
       hit.returncode == 1 and "agent/validate.ts:1" in hit.stdout, hit.stdout)


def case_unreferenced_scratch() -> None:
    """An untracked file nobody references is not a defect."""
    f = Fixture()
    f.write("a.py", "x = 1\n")
    f.track("a.py")
    f.write("wip_notes.py", "y = 2\n")
    r = f.guard()
    ok("P5: an unreferenced untracked source file is not a violation",
       r.returncode == 0, r.stdout)


def case_stdlib_shadowing() -> None:
    """A scratch file named after a stdlib or installed module (`json.py`) is not a dependency."""
    f = Fixture()
    f.write("app.py", "import json\nimport os\n")
    f.write("lib/__init__.py", "")
    f.write("user.py", "from lib import newmod\n")
    f.track("app.py", "lib/__init__.py", "user.py")
    f.write("json.py", "K = 1\n")                 # shadows the stdlib — NOT a dependency
    shadow_only = f.guard()
    ok("P11: a scratch file shadowing a stdlib module is not a violation",
       shadow_only.returncode == 0, shadow_only.stdout)

    # Real first-party detection still fires in the same tree.
    f.write("lib/newmod.py", "x = 1\n")
    both = f.guard()
    ok("P11: a genuine first-party module in the SAME tree is still caught",
       both.returncode == 1 and "user.py:1" in both.stdout, both.stdout)
    ok("P11: and the stdlib shadow is still not blamed",
       "json.py" not in both.stdout.split("REFERENCES")[-1], both.stdout)


def case_rooted_token_only() -> None:
    """A `/`-prefixed match counts only when the token is rooted: `vendor/lib/x.py` is not `lib/x.py`."""
    f = Fixture()
    f.write("other.sh", 'A="vendor/lib/x.py"\n')
    f.track("other.sh")
    f.write("lib/x.py", "x = 1\n")
    quiet = f.guard()
    ok("P12: a longer, unrelated path is not blamed on the suspect",
       quiet.returncode == 0, quiet.stdout)

    g = Fixture()
    g.write("unit.service", "ExecStart=/usr/bin/python3 /opt/quiver/lib/x.py\n")
    g.track("unit.service")
    g.write("lib/x.py", "x = 1\n")
    hit = g.guard()
    ok("P12: but a rooted absolute reference IS caught",
       hit.returncode == 1 and "unit.service:1" in hit.stdout, hit.stdout)


def case_systemd_unit_suspect() -> None:
    """An untracked systemd unit that a tracked script installs is caught."""
    f = Fixture()
    f.write("setup.sh", 'cp "$HOME/repo/deploy/backup.timer" /etc/systemd/system/\n')
    f.track("setup.sh")
    f.write("deploy/backup.timer", "[Timer]\nOnCalendar=daily\n")
    r = f.guard()
    ok("D10: an untracked .timer named by a tracked installer is caught",
       r.returncode == 1 and "setup.sh:1" in r.stdout, r.stdout)


def case_prose_mentions() -> None:
    """A doc or comment that names a file is not a dependency."""
    f = Fixture()
    f.write("README.md", "Run scripts/tool.py to rebuild the cache.\n")
    f.write("setup.sh", "# scripts/tool.py used to live here; see README\n")
    f.write("mod.py", '"""Docs: scripts/tool.py is the old entry point."""\nX = 1\n')
    f.track("README.md", "setup.sh", "mod.py")
    f.write("scripts/tool.py", "x = 1\n")
    r = f.guard()
    ok("P7: a .md mention, a # comment and a docstring are all prose, not references",
       r.returncode == 0, r.stdout)


def case_real_string_literal_still_caught() -> None:
    """The docstring exclusion is line-ranged: a string literal naming the same path still fires."""
    f = Fixture()
    f.write("runner.py",
            '"""Prose naming scripts/tool.py, which must NOT count."""\n'
            'import subprocess\n'
            'subprocess.run(["python3", "scripts/tool.py"])\n')
    f.track("runner.py")
    f.write("scripts/tool.py", "x = 1\n")
    r = f.guard()
    ok("P8: a real string-literal path reference is still caught in a file whose "
       "docstring also mentions it", r.returncode == 1, r.stdout)
    ok("P8: and it points at the CODE line, not the docstring line",
       "runner.py:3" in r.stdout and "runner.py:1" not in r.stdout, r.stdout)


def case_gitignored() -> None:
    """A gitignored file that tracked code imports on purpose is not flagged."""
    f = Fixture()
    f.write(".gitignore", "local_config.py\n")
    f.write("app.py", "import local_config\n")
    f.track(".gitignore", "app.py")
    f.write("local_config.py", "KEY = 1\n")
    r = f.guard()
    ok("P6: a deliberately gitignored dependency is excluded from the suspect set",
       r.returncode == 0, r.stdout)


# --------------------------------------------------------------------------- remedy / env


def case_remedy_clears() -> None:
    f = Fixture()
    f.write("lib/__init__.py", "")
    f.write("tick.py", "from lib import benchmark\n")
    f.track("lib/__init__.py", "tick.py")
    f.write("lib/benchmark.py", "x = 1\n")
    before = f.guard()
    f.git("add", "--", "lib/benchmark.py")          # staged, NOT committed
    after = f.guard()
    ok("R1: violation before `git add`", before.returncode == 1, before.stdout)
    ok("R1: STAGING alone clears it — no commit needed, which is the documented remedy",
       after.returncode == 0, after.stdout)


def case_not_a_repo() -> None:
    f = Fixture(init=False)
    f.write("tick.py", "from lib import benchmark\n")
    r = f.guard()
    ok("R2: a non-git directory is a no-op, not a crash", r.returncode == 0,
       r.stdout + r.stderr)
    ok("R2: says why", "not a git repository" in r.stdout, r.stdout)


def case_rooted_paths() -> None:
    """Rooted references (`/opt/quiver/...`, `"$REPO_ROOT/..."`, `./`) are caught."""
    f = Fixture()
    f.write("quiver.service", "ExecStart=/usr/bin/python3 /opt/quiver/lib/runner.py\n")
    f.write("wrap.sh", 'exec "$REPO_ROOT/deploy/boot.sh" --now\n')
    f.write("local.sh", "source ./lib/helper.sh\n")
    f.track("quiver.service", "wrap.sh", "local.sh")
    f.write("lib/runner.py", "x = 1\n")
    f.write("deploy/boot.sh", "echo hi\n")
    f.write("lib/helper.sh", "echo hi\n")
    r = f.guard()
    ok("D7: absolute /opt/quiver/... reference is caught",
       "quiver.service:1" in r.stdout, r.stdout)
    ok("D7: $VAR-rooted reference is caught", "wrap.sh:1" in r.stdout, r.stdout)
    ok("D7: ./-rooted reference is caught", "local.sh:1" in r.stdout, r.stdout)
    ok("D7: exits 1", r.returncode == 1, r.stdout)


def case_nested_relative_specifier() -> None:
    """A `../` ESM specifier is caught like a `./` one."""
    f = Fixture()
    f.write("agent/decide.mjs", 'import { r } from "../run/retry.mjs";\n')
    f.track("agent/decide.mjs")
    f.write("run/retry.mjs", "export const r = 1;\n")
    r = f.guard()
    ok("D8: a nested `../run/retry.mjs` specifier is caught",
       r.returncode == 1 and "agent/decide.mjs:1" in r.stdout, r.stdout)


def case_relative_python_import() -> None:
    """`from .availability import x` resolves against the file's own package."""
    f = Fixture()
    f.write("pkg/__init__.py", "")
    f.write("pkg/decide.py", "from .availability import probe\n")
    f.track("pkg/__init__.py", "pkg/decide.py")
    f.write("pkg/availability.py", "def probe():\n    return 1\n")
    r = f.guard()
    ok("D9: a relative python import of an untracked sibling is caught",
       r.returncode == 1 and "pkg/decide.py:1" in r.stdout, r.stdout)


def case_shadowed_module() -> None:
    """An untracked `lib/benchmark.py` beside a tracked `lib/benchmark/__init__.py` is not flagged."""
    f = Fixture()
    f.write("lib/__init__.py", "")
    f.write("lib/benchmark/__init__.py", "def window_return():\n    return 1\n")
    f.write("user.py", "import lib.benchmark\n")
    f.track("lib/__init__.py", "lib/benchmark/__init__.py", "user.py")
    f.write("lib/benchmark.py", "x = 1\n")
    r = f.guard()
    ok("P9: an import satisfied by a TRACKED module is not a missing dependency",
       r.returncode == 0, r.stdout)


def case_fails_closed() -> None:
    """When git cannot answer, the guard must not report clean: it gates `sync.sh` onto the live box."""
    f = Fixture()
    f.write("a.py", "x = 1\n")
    f.track("a.py")
    (f.d / ".git" / "index").write_text("GARBAGE", encoding="utf-8")
    r = f.guard()
    ok("R3: a broken git index does NOT report a clean tree", r.returncode != 0,
       f"rc={r.returncode}\n{r.stdout}")
    ok("R3: it exits 2 — 'could not check', distinct from 1 'found a violation'",
       r.returncode == 2, f"rc={r.returncode}\n{r.stdout}{r.stderr}")
    ok("R3: and says why, without a traceback",
       "CANNOT CHECK" in r.stderr and "Traceback" not in r.stderr, r.stderr)


def case_optout_marker() -> None:
    """The opt-out marker exempts only the file that carries it."""
    marker = "check-tracked-refs" + ": ignore-file"
    f = Fixture()
    f.write("fixtures.py", f'"""Test data. {marker}"""\nP = "lib/runner.py"\n')
    f.write("real.sh", 'exec python3 lib/runner.py\n')
    f.track("fixtures.py", "real.sh")
    f.write("lib/runner.py", "x = 1\n")
    r = f.guard()
    # The marked file still appears in the "opted out" line, so match the `<file>:<line>` of the
    # reference.
    ok("X1: the marked file is not reported as a referrer",
       "fixtures.py:2" not in r.stdout, r.stdout)
    ok("X1: an unmarked file referencing the same path IS still reported",
       "real.sh:1" in r.stdout and r.returncode == 1, r.stdout)
    ok("X1: the exemption is disclosed in the output, not silent",
       "opted out" in r.stdout, r.stdout)


def case_rev_mode() -> None:
    """`--rev HEAD` judges the commit the box pulls: WIP passes, a `commit -am` without the new
    file blocks.
    """
    f = Fixture()
    f.write("lib/__init__.py", "")
    f.write("tick.py", 'print("stable")\n')
    f.track("lib/__init__.py", "tick.py")
    f.write("lib/newthing.py", "x = 1\n")
    f.write("tick.py", 'print("stable")\nfrom lib import newthing\n')

    def guard(*extra: str) -> subprocess.CompletedProcess:
        return subprocess.run([PY, str(GUARD), ".", *extra], cwd=f.d, env=f.env,
                              capture_output=True, text=True)

    wip_rev = guard("--rev", "HEAD")
    wip_tree = guard()
    ok("X2: uncommitted WIP does NOT block the deploy gate (--rev HEAD)",
       wip_rev.returncode == 0, wip_rev.stdout)
    ok("X2: but the working-tree check still warns locally",
       wip_tree.returncode == 1, wip_tree.stdout)

    # `commit -am` stages tracked edits only: lib/newthing.py stays behind.
    f.git("commit", "-qam", "wire it in, forget to add it")
    shipped = guard("--rev", "HEAD")
    ok("X2: once committed, the deploy gate BLOCKS", shipped.returncode == 1, shipped.stdout)
    ok("X2: and names the committed referrer",
       "tick.py:2" in shipped.stdout and "lib/newthing.py" in shipped.stdout, shipped.stdout)


def case_anti_vacuous() -> None:
    """The guard takes its root from the CWD: two fixtures with different violations each name their
    own file.
    """
    f1 = Fixture()
    f1.write("one.sh", 'X="alpha/uniq_one.py"\n')
    f1.track("one.sh")
    f1.write("alpha/uniq_one.py", "x = 1\n")
    r1 = f1.guard()

    f2 = Fixture()
    f2.write("two.sh", 'X="beta/uniq_two.py"\n')
    f2.track("two.sh")
    f2.write("beta/uniq_two.py", "x = 1\n")
    r2 = f2.guard()

    ok("V1: fixture A's output names A's file and not B's",
       "alpha/uniq_one.py" in r1.stdout and "beta/uniq_two.py" not in r1.stdout, r1.stdout)
    ok("V1: fixture B's output names B's file and not A's",
       "beta/uniq_two.py" in r2.stdout and "alpha/uniq_one.py" not in r2.stdout, r2.stdout)


def case_real_repo_smoke() -> None:
    """The guard reaches a verdict on the real repo in both modes; a clean tree is not asserted."""
    for extra, name in (([], "working tree"), (["--rev", "HEAD"], "--rev HEAD")):
        r = subprocess.run([PY, str(GUARD), *extra], cwd=str(REPO),
                           capture_output=True, text=True)
        ok(f"S1: real repo, {name} — reaches a verdict (0 or 1), never 'cannot check'",
           r.returncode in (0, 1), f"rc={r.returncode}\n{r.stdout[-600:]}{r.stderr[-400:]}")
        ok(f"S1: real repo, {name} — no traceback",
           "Traceback" not in r.stderr, r.stderr[-600:])


def main() -> None:
    print("=== detection ===")
    case_clean()
    case_python_from_import()
    case_python_dotted_and_multiline()
    case_shell_suite_path()
    case_esm_relative()
    case_merge_conflict()
    case_rooted_paths()
    case_nested_relative_specifier()
    case_relative_python_import()
    print("=== precision ===")
    case_basename_collision()
    case_substring_path()
    case_non_code_extension()
    case_typescript_nodenext()
    case_unreferenced_scratch()
    case_specifier_is_directory_aware()
    case_stdlib_shadowing()
    case_rooted_token_only()
    case_systemd_unit_suspect()
    case_prose_mentions()
    case_real_string_literal_still_caught()
    case_gitignored()
    case_shadowed_module()
    print("=== remedy / environment ===")
    case_remedy_clears()
    case_not_a_repo()
    case_fails_closed()
    case_optout_marker()
    case_rev_mode()
    case_anti_vacuous()
    case_real_repo_smoke()


if __name__ == "__main__":
    try:
        main()
    finally:
        for d in _TMPDIRS:
            shutil.rmtree(d, ignore_errors=True)
    print(f"\n{PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)
