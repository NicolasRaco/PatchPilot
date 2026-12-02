"""F4 Validate patch: the gate every patch must pass (FR-04).

Takes one issue record (from the Prioritizer) and one patch reply (from the LLM Client)
and returns a Verdict: passed, or failed with a reason and the error output that goes
back to the model on a retry (FR-05).

"Passed" means the patch got through the checks below. It does NOT mean the change is
correct: tests only cover what they cover (R-01). The developer decides whether to apply
a passed patch, so the Reporter must show Verdict.summary(), which says exactly this.

Steps, in Blueprint Figure 3 order. Checks stop at the first failure, so a patch that
does not parse never reaches the test runner.

  F4.1 Create isolated copy   the target repo is copied to a temp dir; the original is
                              only ever read (FR-07)
  F4.2 Apply patch            the function's lines in the copy are replaced
  F4.3 Check syntax           the patched module must parse (FR-04.1)
  F4.4 Run tests              pytest in a container with no network (NF-05), outcomes read
                              from the exit code and JUnit XML (IF-05), killed after
                              max(3 x baseline, 60 s) (FR-09); every test that passed
                              before must still pass (FR-04.2)
  F4.5 Re-measure CC          radon on the patched function PLUS every helper function the
                              patch adds and every nested function, so complexity cannot
                              be hidden by moving it elsewhere (FR-04.3)
  F4.6 Decide                 pass only if all of the above hold (FR-04)

Sandboxes:
  "docker"  (default) pytest runs in a container started with --network none. The
            container only sees the copy, so model-written code cannot touch your files
            or read your environment. Needs an image: see build_image().
  "local"   pytest runs as a plain subprocess ON YOUR MACHINE. Model-written code could
            delete or read your files. Only for PatchPilot's own tests on trusted patches.
            Secrets are removed from the environment, but this is not a sandbox.
There is no silent fallback: if Docker is not available, the Validator refuses to run
unless "local" is asked for by name.

Try it:  python -m patchpilot.validator sample_repo shipping.py::shipping_cost patch.json
"""
from __future__ import annotations

import ast
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import tokenize
import uuid
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path

from jsonschema import ValidationError, validate as validate_json
from radon.complexity import cc_visit
from radon.visitors import Class

from patchpilot.schemas import PATCH_SCHEMA

DOCKER_IMAGE = "patchpilot-validator:0.1"   # pytest only; enough for sample_repo
MIN_TIMEOUT_S = 60.0        # FR-09: a test run gets max(3 x baseline, 60 s)
TIMEOUT_FACTOR = 3.0
MAX_ERROR_CHARS = 3000      # error output kept for the retry prompt (FR-05)
NETWORK_MARKER = "PatchPilot validator: network access is blocked (NF-05)"

# Folders never copied into the isolated copy: VCS data, caches, virtualenvs, secrets.
_IGNORE = shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".venv", "venv",
                                 "*.pyc", ".coverage", "coverage.json", "htmlcov", "runs",
                                 ".env", ".env.*")

# Environment variables never passed to model-written code in local mode (B-12).
_SECRET = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|OPENAI|AWS_|AZURE_|GITHUB_",
                     re.IGNORECASE)

# Loaded by Python at startup (sitecustomize) inside the sandbox. Defence in depth for NF-05:
# the container already has no network; this also covers local mode and gives a clear error.
_NETWORK_GUARD = f'''
import socket

def _blocked(*args, **kwargs):
    raise OSError({NETWORK_MARKER!r})

socket.socket.connect = _blocked
socket.socket.connect_ex = _blocked
socket.create_connection = _blocked
socket.getaddrinfo = _blocked
'''

# Reasons a Verdict can carry. Tests and the Reporter rely on these strings.
PASSED = "passed"
INVALID_PATCH = "invalid_patch"      # reply does not match PATCH_SCHEMA or names another function
APPLY_FAILED = "apply_failed"        # new_code holds no function with the right name
SYNTAX_ERROR = "syntax_error"        # FR-04.1
TESTS_FAILED = "tests_failed"        # FR-04.2
NETWORK_BLOCKED = "network_blocked"  # NF-05: the patched code tried to open a connection
TIMEOUT = "timeout"                  # FR-09
CC_INCREASED = "cc_increased"        # FR-04.3
SANDBOX_ERROR = "sandbox_error"      # the sandbox itself failed; not the patch's fault

CAVEAT = ("Passing means no test that passed before now fails. It does not prove behaviour is "
          "unchanged: code the tests do not exercise may behave differently. Review the diff "
          "before applying it.")


@dataclass
class Verdict:
    """The Validator's result. Every CC here is measured by radon, never taken from the model (B-10)."""
    passed: bool
    reason: str
    detail: str = ""                 # error output, sent back to the model on a retry (FR-05)
    cc_before: int | None = None     # original function, including its nested functions
    cc_after: int | None = None      # patched function + nested functions + helpers it added
    cc_function: int | None = None   # patched function on its own, for reference
    helpers: list[str] = field(default_factory=list)  # functions the patch added
    tests_checked: int = 0           # tests that passed before and were re-run
    newly_failing: list[str] = field(default_factory=list)
    patched_source: str | None = None  # the full patched module, for the Reporter's diff (IF-01)
    sandbox: str = ""
    seconds: float = 0.0

    def summary(self) -> str:
        """One paragraph for the report (IF-01). The Reporter prints this as is (B-10, B-16)."""
        if not self.passed:
            return f"Failed the checks ({self.reason}). " + self.detail.split("\n", 1)[0]
        helpers = f", counting the added helper(s) {', '.join(self.helpers)}" if self.helpers else ""
        unsafe = " Tests ran outside a container." if self.sandbox == "local" else ""
        return (f"Passed the checks: the code parses, all {self.tests_checked} tests that passed "
                f"before still pass, and cyclomatic complexity measured by radon went from "
                f"{self.cc_before} to {self.cc_after}{helpers}.{unsafe} {CAVEAT}")

    def to_dict(self) -> dict:
        data = asdict(self)
        data.pop("patched_source")
        data["summary"] = self.summary()
        return data


@dataclass
class Baseline:
    """Tests that pass on the untouched repo, and how long the suite takes (FR-04.2, FR-09)."""
    passed: set[str]
    seconds: float
    sandbox: str
    image: str = DOCKER_IMAGE


# ---------------------------------------------------------------- public API

def run_baseline(repo, sandbox: str = "docker", limit: float = 600.0,
                 image: str = DOCKER_IMAGE) -> Baseline:
    """Run the untouched repo's tests once, on a copy, and record which pass and how long they take.

    Run it once per repo and pass the result to every validate_patch call.
    Refuses a repo where no test passes: then "no test broke" would pass any patch (B-11).
    """
    repo = Path(repo)
    mode = _check_sandbox(sandbox, image)
    with tempfile.TemporaryDirectory(prefix="pp-base-") as tmp:
        copy = _copy_repo(repo, Path(tmp))
        run = _run_tests(copy, Path(tmp), mode, timeout=limit, image=image)
    if run.timed_out:
        raise RuntimeError(f"baseline tests in {repo} did not finish in {limit:.0f} s")
    if run.error:
        raise RuntimeError(f"baseline tests could not run in {repo}:\n{run.output}")
    if not run.passed:
        raise RuntimeError(f"no test passes in {repo}, so a patch cannot be checked against them. "
                           f"pytest output:\n{run.output[-MAX_ERROR_CHARS:]}")
    return Baseline(passed=run.passed, seconds=run.seconds, sandbox=mode, image=image)


def validate_patch(repo, issue: dict, patch: dict, baseline: Baseline | None = None,
                   sandbox: str = "docker", min_timeout: float = MIN_TIMEOUT_S,
                   image: str = DOCKER_IMAGE) -> Verdict:
    """F4: pass the patch only if FR-04.1 to FR-04.3 all hold. Never writes to `repo`."""
    started = time.monotonic()
    repo = Path(repo)
    if baseline is None:
        baseline = run_baseline(repo, sandbox, image=image)
    if not baseline.passed:
        # Same rule as run_baseline, for a Baseline built some other way (B-11).
        raise ValueError("the baseline has no passing tests, so a patch cannot be checked against them")
    mode = baseline.sandbox

    def verdict(passed, reason, detail="", **kw) -> Verdict:
        return Verdict(passed, reason, _trim(detail), sandbox=mode,
                       tests_checked=len(baseline.passed),
                       seconds=round(time.monotonic() - started, 2), **kw)

    # Reply contract (FR-03, IF-04): checked again here so the gate never trusts its input.
    try:
        validate_json(patch, PATCH_SCHEMA)
    except ValidationError as e:
        return verdict(False, INVALID_PATCH, f"The reply does not match the patch schema: {e.message}")
    target = issue["function"].split(".")[-1]  # 'Cart.total' -> 'total'
    if patch["function_name"].split(".")[-1] != target:
        return verdict(False, INVALID_PATCH,
                       f"function_name is {patch['function_name']!r}, expected {issue['function']!r}.")

    original = (repo / issue["file"]).read_text(encoding="utf-8")
    cc_before = _cc_in(original, [_span(original, issue["start_line"])])

    with tempfile.TemporaryDirectory(prefix="pp-val-") as tmp:
        # F4.1 Create isolated copy
        copy = _copy_repo(repo, Path(tmp))

        # F4.2 Apply patch
        try:
            applied = apply_patch(original, issue, patch["new_code"], target)
        except SyntaxError as e:
            return verdict(False, SYNTAX_ERROR, f"Your code does not parse: {_syntax_message(e)}",
                           cc_before=cc_before)
        except ValueError as e:
            return verdict(False, APPLY_FAILED, str(e), cc_before=cc_before)
        patched = applied.source

        # F4.3 Check syntax of the whole patched module (FR-04.1)
        try:
            ast.parse(patched)
        except SyntaxError as e:
            return verdict(False, SYNTAX_ERROR,
                           f"The patched module does not parse: {_syntax_message(e)}", cc_before=cc_before)
        (copy / issue["file"]).write_text(patched, encoding="utf-8")

        # F4.4 Run tests (FR-04.2, FR-09, NF-05, IF-05)
        timeout = max(TIMEOUT_FACTOR * baseline.seconds, min_timeout)
        run = _run_tests(copy, Path(tmp), mode, timeout=timeout, image=baseline.image)
        if run.timed_out:
            return verdict(False, TIMEOUT,
                           f"The tests did not finish within {run.timeout:.0f} s (FR-09). "
                           "The new code probably loops forever.", cc_before=cc_before)
        if run.error:
            return verdict(False, SANDBOX_ERROR, run.output, cc_before=cc_before)
        newly_failing = sorted(baseline.passed - run.passed)
        if newly_failing:
            reason = NETWORK_BLOCKED if NETWORK_MARKER in run.output else TESTS_FAILED
            head = ("The new code tried to open a network connection, which is not allowed.\n"
                    if reason == NETWORK_BLOCKED else "")
            return verdict(False, reason, head + "Tests that passed before now fail: "
                           + ", ".join(newly_failing) + "\n\n" + run.output,
                           cc_before=cc_before, newly_failing=newly_failing)

    # F4.5 Re-measure CC (FR-04.3): everything the patch inserted, at any depth (B-04)
    cc_function = _cc_in(patched, [_span(patched, applied.def_line)])
    cc_after = _cc_in(patched, applied.regions)
    measured = dict(cc_before=cc_before, cc_after=cc_after, cc_function=cc_function,
                    helpers=applied.helpers)
    if cc_after > cc_before:
        where = (f" (the function is {cc_function}; helpers {', '.join(applied.helpers)} add "
                 f"{cc_after - cc_function})" if applied.helpers else "")
        return verdict(False, CC_INCREASED,
                       f"The tests pass, but cyclomatic complexity rose from {cc_before} to "
                       f"{cc_after}{where}. Helpers count too; the total must not exceed the original.",
                       **measured)

    # F4.6 Decide
    return verdict(True, PASSED, patched_source=patched, **measured)


# ---------------------------------------------------------------- F4.2 apply

@dataclass
class Applied:
    source: str                     # the whole patched module
    def_line: int                   # line of the patched function's `def`
    helpers: list[str]              # names of functions and classes the patch added
    regions: list[tuple[int, int]]  # line ranges (1-based, inclusive) the patch inserted


def apply_patch(source: str, issue: dict, new_code: str, name: str) -> Applied:
    """Replace the issue's function in `source` with `new_code`.

    new_code may hold helpers next to the target:
      - for a plain function, they are inserted with it;
      - for a method, helpers that take self or cls (or are static/class methods or
        properties) stay in the class; everything else (plain functions, classes,
        constants) goes to module level right after the class, so a call like
        `_helper(x)` inside the method works (B-14).
    If new_code gives the target no decorators, the original decorators are kept and put
    directly on the target, never on a helper written above it (B-14).
    Lines inside multi-line strings are never re-indented (B-13).
    """
    tree = ast.parse(source)
    old = _function_at(tree, issue["start_line"])
    outer_class = _top_level_class_around(tree, old)

    code = _reindent(new_code.strip("\n"), "")
    new_tree = ast.parse(code)  # SyntaxError goes to the caller (FR-04.1)
    defs = [n for n in new_tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    matches = [n for n in defs if n.name == name]
    if len(matches) != 1:
        raise ValueError(f"new_code must define the function {name!r} exactly once; "
                         f"it defines {[n.name for n in defs] or 'no functions'}.")
    new_fn = matches[0]
    code_lines = code.split("\n")
    lines = source.split("\n")
    trailing = source.endswith("\n")
    if trailing:
        lines = lines[:-1]

    # The original decorators, moved onto the target when the model wrote none.
    first_old = min([old.lineno] + [d.lineno for d in old.decorator_list])
    old_decorators = (_reindent("\n".join(lines[first_old - 1 : old.lineno - 1]), "").split("\n")
                      if old.decorator_list and not new_fn.decorator_list else [])

    def segment(node) -> list[str]:
        first = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
        seg = code_lines[first - 1 : node.end_lineno]
        return old_decorators + seg if node is new_fn else seg

    # What goes in place of the old function, and what goes to module level.
    in_place, at_module = [], []
    for node in new_tree.body:
        seg = segment(node)
        if outer_class is None or node is new_fn or _is_method(node):
            in_place += ([""] if in_place else []) + seg
        else:
            at_module += [""] * 2 + seg

    # Module-level insertions go after the class: do them first, they sit below the method.
    module_start = None
    if at_module:
        insert_at = outer_class.end_lineno  # 1-based line of the class's last line
        lines[insert_at:insert_at] = at_module
        module_start = insert_at + 1

    block = _reindent("\n".join(in_place), " " * old.col_offset).split("\n")
    lines[first_old - 1 : old.end_lineno] = block
    if module_start is not None:
        module_start += len(block) - (old.end_lineno - first_old + 1)
    patched = "\n".join(lines) + ("\n" if trailing else "")

    regions = [(first_old, first_old + len(block) - 1)]
    if module_start is not None:
        regions.append((module_start, module_start + len(at_module) - 1))

    # Find the target and the added top-level helpers by position.
    def_line, helpers = first_old, []
    if _parses(patched):
        scope = _scope_body(ast.parse(patched), outer_class is not None)
        for node in scope:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if not any(a <= node.lineno <= b for a, b in regions):
                continue
            if node.name == name and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and regions[0][0] <= node.lineno <= regions[0][1]:
                def_line = node.lineno
            else:
                helpers.append(node.name)
    return Applied(patched, def_line, helpers, regions)


def _scope_body(tree: ast.Module, in_class: bool) -> list[ast.AST]:
    """Top-level statements, plus class bodies when the target is a method."""
    body = list(tree.body)
    if in_class:
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                body += node.body
    return body


def _function_at(tree: ast.AST, line: int) -> ast.FunctionDef:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.lineno == line:
            return node
    raise ValueError(f"no function starts on line {line}; the issue record is out of date.")


def _top_level_class_around(tree: ast.Module, fn: ast.AST) -> ast.ClassDef | None:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.lineno <= fn.lineno <= node.end_lineno:
            return node
    return None


def _is_method(node: ast.AST) -> bool:
    """A def that takes self or cls, or is a static/class method or property, belongs in the class."""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    decorators = {getattr(d, "id", getattr(d, "attr", "")) for d in node.decorator_list}
    if decorators & {"staticmethod", "classmethod", "property"}:
        return True
    args = node.args.posonlyargs + node.args.args
    return bool(args) and args[0].arg in ("self", "cls")


def _parses(source: str) -> bool:
    try:
        ast.parse(source)
        return True
    except SyntaxError:
        return False


def _string_interior_lines(code: str) -> set[int]:
    """1-based lines that lie inside a multi-line string, after its first line.

    Their leading spaces are part of the string's value, so re-indenting them would
    change what the code does (B-13).
    """
    interior: set[int] = set()
    open_fstring: list[int] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(code).readline):
            kind = tokenize.tok_name.get(tok.type, "")
            if kind == "STRING" and tok.end[0] > tok.start[0]:
                interior.update(range(tok.start[0] + 1, tok.end[0] + 1))
            elif kind == "FSTRING_START":          # Python 3.12+ tokenizes f-strings in parts
                open_fstring.append(tok.start[0])
            elif kind == "FSTRING_END" and open_fstring:
                first = open_fstring.pop()
                interior.update(range(first + 1, tok.end[0] + 1))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass  # unparseable code: F4.3 rejects it anyway
    return interior


def _reindent(code: str, indent: str) -> str:
    """Move code to a new indentation without touching the inside of multi-line strings."""
    lines = code.split("\n")
    interior = _string_interior_lines(textwrap.dedent(code))
    base = None
    for i, line in enumerate(lines, 1):
        if i not in interior and line.strip():
            base = line[: len(line) - len(line.lstrip())]
            break
    base = base or ""
    out = []
    for i, line in enumerate(lines, 1):
        if i in interior:
            out.append(line)
        elif not line.strip():
            out.append("")
        else:
            body = line[len(base):] if line.startswith(base) else line.lstrip()
            out.append(indent + body)
    return "\n".join(out)


def _syntax_message(e: SyntaxError) -> str:
    return f"{e.msg} (line {e.lineno})" + (f": {e.text.strip()}" if e.text else "")


def _trim(text: str, head: int = 600) -> str:
    """Keep the summary at the top and the end of the pytest output, where the errors are."""
    if len(text) <= MAX_ERROR_CHARS:
        return text
    return text[:head] + "\n[...]\n" + text[-(MAX_ERROR_CHARS - head):]


# ---------------------------------------------------------------- F4.5 measure

def _cc_in(source: str, regions: list[tuple[int, int]]) -> int:
    """Total CC (radon) of every function and method whose `def` lies in the given line ranges.

    Each one is counted on its own, at any depth: nested functions, methods of classes
    nested in a function, helper classes. radon leaves nested functions and nested
    classes out of the outer function's score, so counting every def once is what stops
    complexity hiding anywhere in the patch (B-04).
    """
    tree = ast.parse(source)
    lines = source.split("\n")
    total = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and \
                any(a <= node.lineno <= b for a, b in regions):
            total += _own_cc(lines, node)
    return total


def _own_cc(lines: list[str], node: ast.AST) -> int:
    """radon's CC for one def, without the functions or classes nested in it."""
    code = _reindent("\n".join(lines[node.lineno - 1 : node.end_lineno]), "")
    for block in cc_visit(code):
        if not isinstance(block, Class) and block.lineno == 1:
            return block.complexity
    raise ValueError(f"radon found no function on line {node.lineno}")


def _span(source: str, def_line: int) -> tuple[int, int]:
    node = _function_at(ast.parse(source), def_line)
    return (node.lineno, node.end_lineno)


# ---------------------------------------------------------------- F4.1 copy

def _copy_repo(repo: Path, tmp: Path) -> Path:
    copy = tmp / "repo"
    shutil.copytree(repo, copy, ignore=_IGNORE)
    return copy


# ---------------------------------------------------------------- F4.4 run tests

@dataclass
class _TestRun:
    passed: set[str]
    output: str
    seconds: float
    timeout: float
    timed_out: bool = False
    error: bool = False


def _run_tests(copy: Path, tmp: Path, mode: str, timeout: float, image: str = DOCKER_IMAGE) -> _TestRun:
    """Run pytest on the copy in the sandbox; read outcomes from JUnit XML (IF-05)."""
    out_dir = tmp / "out"
    guard_dir = tmp / "guard"
    out_dir.mkdir(exist_ok=True)
    guard_dir.mkdir(exist_ok=True)
    (guard_dir / "sitecustomize.py").write_text(_NETWORK_GUARD, encoding="utf-8")
    report = out_dir / "junit.xml"
    if report.exists():
        report.unlink()

    pytest_args = ["-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "junit_family=xunit2"]
    name = f"pp-validate-{uuid.uuid4().hex[:12]}"
    if mode == "docker":
        user = [] if os.name == "nt" else ["--user", f"{os.getuid()}:{os.getgid()}"]
        # Docker passes none of your environment variables unless asked, so no secrets go in.
        cmd = ["docker", "run", "--rm", "--name", name, "--network", "none",
               "--memory", "1g", "--pids-limit", "256", *user,
               "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "PYTHONPATH=/guard:/work/src:/work",
               "-e", "HOME=/tmp",
               "-v", f"{copy}:/work", "-v", f"{guard_dir}:/guard:ro", "-v", f"{out_dir}:/out",
               "-w", "/work", image, "python", *pytest_args, "--junitxml=/out/junit.xml"]
        env = None
    else:
        home = tmp / "home"
        home.mkdir(exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not _SECRET.search(k)}
        env.update({"PYTHONDONTWRITEBYTECODE": "1", "HOME": str(home), "USERPROFILE": str(home),
                    "PYTHONPATH": os.pathsep.join([str(guard_dir), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)})
        cmd = [sys.executable, *pytest_args, f"--junitxml={report}"]

    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=copy, env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as e:
        if mode == "docker":
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        output = _text(e.stdout) + _text(e.stderr)
        return _TestRun(set(), output, time.monotonic() - started, timeout, timed_out=True)
    seconds = time.monotonic() - started
    output = proc.stdout + proc.stderr

    # pytest exit codes: 0 all passed, 1 some failed, 5 no tests collected. Anything else means
    # pytest itself could not run (bad usage, internal error) or, for docker, 125 to 127.
    if proc.returncode not in (0, 1, 5) and not report.exists():
        return _TestRun(set(), output, seconds, timeout, error=True)
    return _TestRun(_passed_tests(report), output, seconds, timeout)


def _passed_tests(report: Path) -> set[str]:
    """Test ids that passed, from pytest's JUnit XML. A missing report means nothing passed."""
    if not report.exists():
        return set()
    passed = set()
    for case in ET.parse(report).getroot().iter("testcase"):
        if any(child.tag in ("failure", "error", "skipped") for child in case):
            continue
        passed.add(f"{case.get('classname')}::{case.get('name')}")
    return passed


def _text(data) -> str:
    if data is None:
        return ""
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else data


# ---------------------------------------------------------------- sandbox

def docker_available(image: str = DOCKER_IMAGE) -> bool:
    """True if the docker daemon answers and the image exists."""
    if shutil.which("docker") is None:
        return False
    try:
        probe = subprocess.run(["docker", "image", "inspect", image], capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


def _check_sandbox(sandbox: str, image: str) -> str:
    if sandbox == "local":
        return "local"
    if sandbox != "docker":
        raise ValueError(f"unknown sandbox {sandbox!r}: use docker, or local for trusted test patches only")
    if not docker_available(image):
        raise RuntimeError(
            f"Docker or the image {image} is not available, so patched code has nowhere safe to run. "
            "Start Docker and build the image: docker build -t patchpilot-validator:0.1 "
            "-f docker/Dockerfile.validator docker  (or build_image() for a repo with dependencies).")
    return "docker"


# Installs a target repo's dependencies into its sandbox image (B-15). `set -eu` makes any
# failed install stop the build; nothing is skipped quietly.
INSTALL_SCRIPT = r"""#!/bin/sh
set -eu
cd "$1"
extras="$2"
dist="$3"
pip install --no-cache-dir "pytest>=8"
for f in requirements*.txt requirements/*.txt; do
  if [ -f "$f" ]; then
    echo "PatchPilot: installing $f"
    pip install --no-cache-dir -r "$f"
  fi
done
if [ -f pyproject.toml ] || [ -f setup.py ]; then
  echo "PatchPilot: installing the package with extras [$extras] for its dependencies"
  pip install --no-cache-dir ".[$extras]"
  if [ -z "$dist" ] && [ -f setup.py ]; then
    dist="$(python setup.py --name 2>/dev/null || true)"
  fi
  if [ -z "$dist" ]; then
    echo "PatchPilot: cannot tell the package name, so its installed code cannot be removed and" >&2
    echo "tests would import the installed copy instead of the patched one. Pass dist= to build_image." >&2
    exit 1
  fi
  # Remove the package's code but keep its metadata (B-15): tests that call
  # importlib.metadata.version() still work, and imports can only come from /work.
  python "$1/.patchpilot_strip.py" "$dist"
fi
"""

# Run inside the image after `pip install .`: deletes the installed copy's code, keeps its
# .dist-info metadata, and fails if the package can still be imported from site-packages.
STRIP_SCRIPT = r"""
import importlib.metadata as md
import importlib.util
import os
import sys
from pathlib import Path

name = sys.argv[1]
try:
    dist = md.distribution(name)
except md.PackageNotFoundError:
    sys.exit(f"PatchPilot: {name} is not installed, so its tests cannot find its metadata")
site = Path(dist.locate_file("")).resolve()
removed, tops = [], set()
for f in dist.files or []:
    parts = Path(f).parts
    if parts[0].endswith((".dist-info", ".egg-info")):
        continue                                   # metadata: keep
    path = Path(dist.locate_file(f)).resolve()
    if site not in path.parents:
        continue                                   # console scripts in bin/: keep
    if path.suffix == ".pth":
        sys.exit(f"PatchPilot: {name} is an editable install ({f}); install it normally")
    if path.is_file():
        path.unlink()
        removed.append(f)
        top = parts[0]
        tops.add(top[:-3] if top.endswith(".py") else top.split(".")[0])
for top in tops:                                   # remove emptied package folders
    folder = site / top
    if folder.is_dir():
        for root, dirs, files in os.walk(folder, topdown=False):
            for leftover in files:
                if root.endswith("__pycache__"):
                    os.remove(os.path.join(root, leftover))
            if not os.listdir(root):
                os.rmdir(root)
if not removed:
    sys.exit(f"PatchPilot: found no installed code for {name} to remove")
still = [t for t in sorted(tops) if importlib.util.find_spec(t) is not None]
if still:
    sys.exit(f"PatchPilot: {still} can still be imported from the image, so tests would not use the patched copy")
md.version(name)                                   # metadata still readable
print(f"PatchPilot: removed {len(removed)} installed file(s) of {name} ({', '.join(sorted(tops))}); metadata kept")
"""

_TARGET_DOCKERFILE = """\
FROM python:3.11-slim
{system}COPY . /src
RUN sh /src/.patchpilot_install.sh /src "{extras}" "{dist}" && rm -rf /src
WORKDIR /work
"""

# Debian package names: lowercase letters, digits and + - . (e.g. less, libxml2-dev, g++).
# Checked so nothing but a package name can reach the RUN line.
_DEBIAN_NAME = re.compile(r"[a-z0-9][a-z0-9+.-]+")


def target_dockerfile(extras: str, dist: str, system_packages=()) -> str:
    """Dockerfile for a benchmark repo's sandbox image. System packages go in first, with apt,
    while the build still has network; a failed apt install stops the build."""
    packages = list(system_packages)
    bad = [p for p in packages if not isinstance(p, str) or not _DEBIAN_NAME.fullmatch(p)]
    if bad:
        raise ValueError(f"not valid Debian package names: {bad}")
    system = ""
    if packages:
        system = ("RUN apt-get update \\\n"
                  f" && apt-get install -y --no-install-recommends {' '.join(sorted(set(packages)))} \\\n"
                  " && rm -rf /var/lib/apt/lists/*\n")
    return _TARGET_DOCKERFILE.format(system=system, extras=extras, dist=dist)


def build_image(repo, tag: str | None = None, extras: str = "test,tests,testing",
                dist: str | None = None, system_packages=()) -> str:
    """Build a sandbox image with the repo's dependencies installed (B-15). Returns the tag.

    Run once per benchmark repo, with network, before any validation:
        python -c "from patchpilot.validator import build_image; print(build_image('path/to/repo'))"
    Then pass image=<tag> to run_baseline and validate_patch. If any dependency fails to
    install, the build fails and this raises; nothing is skipped quietly.

    system_packages: Linux (Debian) packages some repos' tests need, installed with apt.
    For example click's pager tests need `less`:
        build_image('path/to/click', system_packages=['less'])
    """
    target_dockerfile(extras, "", system_packages)  # check the names before any work
    repo = Path(repo).resolve()
    tag = tag or f"patchpilot-target-{re.sub(r'[^a-z0-9]+', '-', repo.name.lower()).strip('-')}:0.1"
    if dist is None:
        dist = ""
        pyproject = repo / "pyproject.toml"
        if pyproject.exists():
            import tomllib
            dist = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project", {}).get("name", "")
    with tempfile.TemporaryDirectory(prefix="pp-img-") as tmp:
        ctx = Path(tmp) / "ctx"
        shutil.copytree(repo, ctx, ignore=_IGNORE)
        (ctx / ".patchpilot_install.sh").write_text(INSTALL_SCRIPT, encoding="utf-8", newline="\n")
        (ctx / ".patchpilot_strip.py").write_text(STRIP_SCRIPT, encoding="utf-8", newline="\n")
        (ctx / "Dockerfile.patchpilot").write_text(
            target_dockerfile(extras, dist, system_packages), encoding="utf-8")
        subprocess.run(["docker", "build", "-t", tag, "-f", str(ctx / "Dockerfile.patchpilot"), str(ctx)],
                       check=True)
    return tag


# ---------------------------------------------------------------- command line

def locate(repo: Path, issue_id: str) -> dict:
    """Minimal issue record (file, function, start_line) from an id like 'shipping.py::shipping_cost'."""
    file, _, name = issue_id.partition("::")
    name, _, at = name.partition("@")
    source = (repo / file).read_text(encoding="utf-8")
    for block in cc_visit(source):
        if not isinstance(block, Class) and block.fullname == name and (not at or block.lineno == int(at)):
            return {"id": issue_id, "file": file, "function": name, "start_line": block.lineno}
    raise SystemExit(f"function {issue_id} not found")


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="Check one patch reply against a target repo (F4).")
    ap.add_argument("repo")
    ap.add_argument("issue_id", help="e.g. shipping.py::shipping_cost")
    ap.add_argument("patch", help="JSON file with function_name, new_code, explanation")
    ap.add_argument("--sandbox", choices=["docker", "local"], default="docker",
                    help="local runs the patched code directly on this machine: trusted patches only")
    ap.add_argument("--image", default=DOCKER_IMAGE)
    a = ap.parse_args(argv)
    if a.sandbox == "local":
        print("WARNING: --sandbox local runs model-written code on this machine.", file=sys.stderr)
    repo = Path(a.repo)
    result = validate_patch(repo, locate(repo, a.issue_id),
                            json.loads(Path(a.patch).read_text(encoding="utf-8")),
                            sandbox=a.sandbox, image=a.image)
    print(json.dumps(result.to_dict(), indent=2))
    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
