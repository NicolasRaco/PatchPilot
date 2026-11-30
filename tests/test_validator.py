"""P2 tests: T-04 (bad patches fail for the right reason) and T-11 (original untouched),
plus the review fixes B-04, B-10/B-16, B-11, B-12, B-13 and B-14.

Every case runs in the local sandbox, which is fine here because these patches are ours. The same cases run in the docker sandbox too when
the image is built (docker build -t patchpilot-validator:0.1 -f docker/Dockerfile.validator .);
CI builds it on Ubuntu, so there NF-05 is checked inside a real network-less container.
"""
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import textwrap

from bad_patches import BAD, CORRECT, ORIGINAL_BODY, SAME_CC, reply
from patchpilot import validator as v

SAMPLE = Path(__file__).resolve().parent.parent / "sample_repo"
SHIPPING = {"id": "shipping.py::shipping_cost", "file": "shipping.py",
            "function": "shipping_cost", "start_line": 1}
FAST_TIMEOUT = 5  # FR-09's 60 s floor, shortened so the infinite-loop case finishes quickly

SANDBOXES = [
    "local",
    pytest.param("docker", marks=pytest.mark.skipif(not v.docker_available(),
                                                    reason="docker image not built")),
]


def snapshot(repo):
    return {p.relative_to(repo).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(repo.rglob("*")) if p.is_file()}


@pytest.fixture(scope="module", params=SANDBOXES)
def baseline(request):
    return v.run_baseline(SAMPLE, sandbox=request.param)


def check(baseline, patch, issue=SHIPPING):
    return v.validate_patch(SAMPLE, issue, patch, baseline=baseline,
                            sandbox=baseline.sandbox, min_timeout=FAST_TIMEOUT)


def test_baseline_sees_every_sample_test(baseline):
    assert len(baseline.passed) == 23  # everything `pytest sample_repo` runs
    assert all("::" in test for test in baseline.passed)


@pytest.mark.parametrize("reason", sorted(BAD))
def test_T04_bad_patch_rejected_for_the_right_reason(baseline, reason):
    verdict = check(baseline, BAD[reason])
    assert (verdict.passed, verdict.reason) == (False, reason), verdict.detail
    assert verdict.detail, "a rejection must carry error output for the retry (FR-05)"


def test_T04_correct_patch_passes(baseline):
    verdict = check(baseline, CORRECT)
    assert verdict.passed, verdict.detail
    # B-04: the helper's complexity counts. Function 8 + _weight_surcharge 3 = 11, not 8.
    assert (verdict.cc_before, verdict.cc_function, verdict.cc_after) == (12, 8, 11)
    assert verdict.helpers == ["_weight_surcharge"]
    assert "_weight_surcharge" in verdict.patched_source


SIG = "def shipping_cost(weight_kg, zone, express=False, member=False, fragile=False):\n"
EXTRA = "    if express and fragile and member:\n        pass\n"


def test_B04_complexity_moved_into_a_helper_fails(baseline):
    helper_body = ORIGINAL_BODY.replace("    return round(cost, 2)\n", EXTRA + "    return round(cost, 2)\n")
    hidden = reply(SIG + "    return _cost(weight_kg, zone, express, member, fragile)\n\n\n"
                   "def _cost(weight_kg, zone, express, member, fragile):\n" + helper_body)
    verdict = check(baseline, hidden)
    assert (verdict.passed, verdict.reason) == (False, "cc_increased"), verdict.detail
    assert (verdict.cc_function, verdict.cc_after) == (1, 16)


def test_B04_nested_helper_is_counted(baseline):
    inner_body = ORIGINAL_BODY.replace("    return round(cost, 2)\n", EXTRA + "    return round(cost, 2)\n")
    nested = reply(SIG + "    def inner():\n" + textwrap.indent(inner_body, "    ") + "    return inner()\n")
    verdict = check(baseline, nested)
    assert (verdict.passed, verdict.reason) == (False, "cc_increased"), verdict.detail


def test_B10_B16_summary_uses_measured_cc_and_says_tests_are_not_proof(baseline):
    verdict = check(baseline, CORRECT)
    text = verdict.summary()
    assert "from 12 to 11" in text and "_weight_surcharge" in text
    assert "does not prove behaviour is unchanged" in text
    assert verdict.to_dict()["summary"] == text


def test_FR04_3_equal_cc_passes(baseline):
    verdict = check(baseline, SAME_CC)
    assert verdict.passed, verdict.detail
    assert verdict.cc_before == verdict.cc_after == 12


def test_FR04_2_detail_names_the_failing_test(baseline):
    verdict = check(baseline, BAD["tests_failed"])
    # local base price 5 -> 6 breaks exactly the four local-zone cases
    assert verdict.newly_failing == [f"tests.test_shipping::test_shipping_cost[{case}]"
                                     for case in ("kwargs0-5.0", "kwargs3-7.5", "kwargs5-8.0", "kwargs7-5.0")]
    assert "test_shipping_cost[kwargs0-5.0]" in verdict.detail


def test_T11_original_repo_untouched(baseline):
    before = snapshot(SAMPLE)
    for patch in [CORRECT, SAME_CC, *BAD.values()]:
        check(baseline, patch)
    assert snapshot(SAMPLE) == before


# ---- applying patches to other code shapes (no tests run, so these are fast)

def test_apply_keeps_decorators_and_method_indent():
    source = ("class Cart:\n"
              "    @staticmethod\n"
              "    def total(items):\n"
              "        return sum(items)\n"
              "\n"
              "    def other(self):\n"
              "        return 1\n")
    issue = {"file": "m.py", "function": "Cart.total", "start_line": 3}
    applied = v.apply_patch(source, issue, "def total(items):\n    return sum(list(items))\n", "total")
    assert applied.source == source.replace("return sum(items)", "return sum(list(items))")
    assert applied.def_line == 3


def test_apply_replaces_decorators_when_model_writes_them():
    source = "@cache\ndef f(x):\n    return x\n"
    applied = v.apply_patch(source, {"start_line": 2}, "@cache\ndef f(x):\n    return x * 1\n", "f")
    assert applied.source == "@cache\ndef f(x):\n    return x * 1\n"
    assert applied.def_line == 2


def test_apply_picks_the_right_one_of_two_same_named_functions():
    source = "def f(x):\n    return 1\n\n\ndef f(x):\n    return 2\n"
    applied = v.apply_patch(source, {"start_line": 5}, "def f(x):\n    return 3\n", "f")
    assert applied.source == "def f(x):\n    return 1\n\n\ndef f(x):\n    return 3\n"


def test_schema_invalid_reply_rejected_before_any_work(baseline):
    verdict = check(baseline, {"function_name": "shipping_cost", "new_code": "x"})  # no explanation
    assert verdict.reason == v.INVALID_PATCH


def test_qualified_name_in_reply_passes(baseline):
    assert check(baseline, reply(CORRECT["new_code"], name="shipping.shipping_cost")).passed


def run(source, expr):
    scope = {}
    exec(source, scope)
    return eval(expr, scope)


METHOD_WITH_STRING = (
    "class Report:\n"
    "    def render(self, n):\n"
    "        if n > 1:\n"
    "            return 'many'\n"
    '        return """one\n'
    "  indented line\n"
    'end"""\n'
)


def test_B13_multiline_string_in_a_method_is_not_reindented():
    issue = {"function": "Report.render", "start_line": 2}
    expected = run(METHOD_WITH_STRING, "Report().render(1)")
    # The model sends the method at column 0, as most replies do
    new = 'def render(self, n):\n    return "many" if n > 1 else """one\n  indented line\nend"""\n'
    applied = v.apply_patch(METHOD_WITH_STRING, issue, new, "render")
    assert run(applied.source, "Report().render(1)") == expected
    # ...and indented as a method, as some replies do (string lines stay as written)
    indented = ('    def render(self, n):\n'
                '        return "many" if n > 1 else """one\n  indented line\nend"""\n')
    applied = v.apply_patch(METHOD_WITH_STRING, issue, indented, "render")
    assert run(applied.source, "Report().render(1)") == expected


def test_B13_fstring_lines_are_not_reindented():
    source = "class A:\n    def f(self, x):\n        return x\n"
    new = 'def f(self, x):\n    return f"""{x}\n  keep"""\n'
    applied = v.apply_patch(source, {"start_line": 2}, new, "f")
    assert run(applied.source, "A().f(1)") == "1\n  keep"


def test_B14_method_helper_goes_to_module_level_and_works():
    source = ("class Cart:\n"
              "    def total(self, items):\n"
              "        return sum(i for i in items if i > 0)\n"
              "\n"
              "\n"
              "def after():\n"
              "    return 1\n")
    new = ("def total(self, items):\n"
           "    return sum(_positive(items))\n"
           "\n"
           "def _positive(items):\n"
           "    return [i for i in items if i > 0]\n"
           "\n"
           "def _count(self):\n"
           "    return 0\n")
    applied = v.apply_patch(source, {"start_line": 2}, new, "total")
    assert run(applied.source, "Cart().total([1, -2, 3])") == 4       # module-level helper is found
    assert run(applied.source, "Cart()._count()") == 0                 # self-helper stayed a method
    assert run(applied.source, "after()") == 1                         # rest of the module intact
    assert sorted(applied.helpers) == ["_count", "_positive"]
    assert applied.source.index("def _positive") > applied.source.index("class Cart")


def test_B11_repo_with_no_passing_tests_is_refused(tmp_path):
    (tmp_path / "test_x.py").write_text("def test_broken():\n    assert False\n")
    with pytest.raises(RuntimeError, match="no test passes"):
        v.run_baseline(tmp_path, sandbox="local")


def test_B12_no_silent_fallback_without_docker():
    if v.docker_available():
        pytest.skip("docker is available here")
    with pytest.raises(RuntimeError, match="nowhere safe to run"):
        v.run_baseline(SAMPLE)  # default is docker


def test_B12_local_mode_hides_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-not-real")
    (tmp_path / "test_env.py").write_text(
        "import os\n"
        "def test_no_secrets():\n"
        "    assert 'OPENAI_API_KEY' not in os.environ\n"
        "    assert 'GITHUB_TOKEN' not in os.environ\n")
    assert v.run_baseline(tmp_path, sandbox="local").passed  # the test inside passed


# ---- second review round

def test_B11_empty_baseline_passed_in_is_refused():
    empty = v.Baseline(passed=set(), seconds=1.0, sandbox="local")
    with pytest.raises(ValueError, match="no passing tests"):
        v.validate_patch(SAMPLE, SHIPPING, CORRECT, baseline=empty, sandbox="local")


def test_B04_complexity_hidden_in_a_nested_class_fails(baseline):
    body = ORIGINAL_BODY.replace("    return round(cost, 2)\n", EXTRA + "    return round(cost, 2)\n")
    run_method = ("        def run(self, weight_kg, zone, express, member, fragile):\n"
                  + textwrap.indent(body, "        "))
    hidden = reply(SIG + "    class _Calc:\n" + run_method
                   + "    return _Calc().run(weight_kg, zone, express, member, fragile)\n")
    verdict = check(baseline, hidden)
    assert (verdict.passed, verdict.reason) == (False, "cc_increased"), verdict.detail
    assert verdict.cc_after == 16


def test_B04_helper_class_added_by_a_patch_is_counted(baseline):
    body = ORIGINAL_BODY.replace("    return round(cost, 2)\n", EXTRA + "    return round(cost, 2)\n")
    hidden = reply(SIG + "    return _Calc().run(weight_kg, zone, express, member, fragile)\n\n\n"
                   "class _Calc:\n"
                   "    def run(self, weight_kg, zone, express, member, fragile):\n"
                   + textwrap.indent(body, "    "))
    verdict = check(baseline, hidden)
    assert (verdict.passed, verdict.reason) == (False, "cc_increased"), verdict.detail
    assert "_Calc" in verdict.helpers


def test_B04_original_nested_class_counts_in_cc_before():
    source = ("def f(x):\n"
              "    class K:\n"
              "        def g(self, y):\n"
              "            if y:\n"
              "                return 1\n"
              "            return 2\n"
              "    return K().g(x)\n")
    assert v._cc_in(source, [v._span(source, 1)]) == 3  # f is 1, K.g is 2


def test_B14_original_decorator_stays_on_the_function_not_a_helper_above_it():
    source = ("import functools\n"
              "\n"
              "\n"
              "@functools.lru_cache(maxsize=None)\n"
              "def f(x):\n"
              "    return x + 1\n")
    new = "def _inc(x):\n    return x + 1\n\n\ndef f(x):\n    return _inc(x)\n"
    applied = v.apply_patch(source, {"start_line": 5}, new, "f")
    assert run(applied.source, "hasattr(f, 'cache_info')") is True
    assert run(applied.source, "hasattr(_inc, 'cache_info')") is False
    assert run(applied.source, "f(2)") == 3
    assert applied.def_line == applied.source.split("\n").index("def f(x):") + 1


def test_B14_property_stays_on_the_method_not_a_self_helper_above_it():
    source = ("class C:\n"
              "    @property\n"
              "    def total(self):\n"
              "        return 1 + 2\n")
    new = "def _part(self):\n    return 3\n\ndef total(self):\n    return self._part()\n"
    applied = v.apply_patch(source, {"start_line": 3}, new, "total")
    assert run(applied.source, "C().total") == 3          # still a property
    assert run(applied.source, "C()._part()") == 3        # helper is a plain method


# B-15: the install script must stop on any failed install. Run with a fake pip.
needs_sh = pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX shell")


def install(tmp_path, files, dist="", fail_on="never-matches", setup_name=""):
    repo = tmp_path / "repo"
    repo.mkdir()
    for name, text in files.items():
        (repo / name).write_text(text)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "pip.log"
    for tool, body in {"pip": 'echo "$@" >> "$PIP_LOG"\ncase "$*" in *"$FAIL_ON"*) exit 1;; esac\n',
                       "python": 'if [ "$1" = setup.py ]; then echo "$SETUP_NAME"; '
                                 'else echo "python $*" >> "$PIP_LOG"; fi\n'}.items():
        path = bin_dir / tool
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
    script = tmp_path / "install.sh"
    script.write_text(v.INSTALL_SCRIPT)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "PIP_LOG": str(log),
           "FAIL_ON": fail_on, "SETUP_NAME": setup_name}
    proc = subprocess.run(["sh", str(script), str(repo), "test", dist], env=env,
                          capture_output=True, text=True)
    return proc, (log.read_text() if log.exists() else "")


@needs_sh
def test_B15_failed_requirements_install_stops_the_build(tmp_path):
    proc, log = install(tmp_path, {"requirements.txt": "x\n", "pyproject.toml": ""}, dist="demo",
                        fail_on="-r requirements.txt")
    assert proc.returncode != 0
    assert ".[test]" not in log  # stopped at the first failure


@needs_sh
def test_B15_failed_package_install_stops_the_build(tmp_path):
    proc, _ = install(tmp_path, {"pyproject.toml": ""}, dist="demo", fail_on=".[test]")
    assert proc.returncode != 0


@needs_sh
def test_B15_unknown_package_name_stops_the_build(tmp_path):
    proc, _ = install(tmp_path, {"setup.py": ""}, dist="", setup_name="")
    assert proc.returncode != 0 and "cannot tell the package name" in proc.stderr


@needs_sh
def test_B15_successful_install_installs_then_strips_the_package(tmp_path):
    proc, log = install(tmp_path, {"requirements.txt": "x\n", "pyproject.toml": ""}, dist="demo")
    assert proc.returncode == 0, proc.stderr
    assert "-r requirements.txt" in log and ".[test]" in log
    assert ".patchpilot_strip.py demo" in log
    assert "uninstall" not in log  # uninstalling also deleted the metadata tests need


def test_B15_dockerfile_runs_the_strict_script():
    assert "|| true" not in v.target_dockerfile("test", "demo") and "set -eu" in v.INSTALL_SCRIPT


# B-15 follow-up: click's tests call importlib.metadata.version("click"). `pip uninstall`
# removed that metadata, so every test failed with PackageNotFoundError. The strip script
# must keep the metadata but delete the installed code, so tests import the patched copy.

def fake_site(tmp_path, extra_files=()):
    """A site-packages folder laid out the way `pip install .` leaves it."""
    site = tmp_path / "site"
    (site / "demo").mkdir(parents=True)
    (site / "demo" / "__init__.py").write_text("WHERE = 'installed'\n")
    (site / "demo" / "core.py").write_text("X = 1\n")
    (site / "demo" / "__pycache__").mkdir()
    (site / "demo" / "__pycache__" / "core.cpython-311.pyc").write_bytes(b"")
    (site / "demo_helpers.py").write_text("Y = 2\n")
    info = site / "demo-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n")
    files = ["demo/__init__.py", "demo/core.py", "demo/__pycache__/core.cpython-311.pyc",
             "demo_helpers.py", *extra_files, "demo-1.0.dist-info/METADATA", "demo-1.0.dist-info/RECORD"]
    for f in extra_files:
        (site / f).write_text("")
    (info / "RECORD").write_text("".join(f"{f},,\n" for f in files))
    return site


def run_py(code_or_args, pythonpath, cwd=None):
    args = ["-c", code_or_args] if isinstance(code_or_args, str) else code_or_args
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, pythonpath))}
    env.pop("PYTHONSAFEPATH", None)
    return subprocess.run([sys.executable, *args], env=env, cwd=cwd, capture_output=True, text=True)


def strip(tmp_path, site, name="demo"):
    script = tmp_path / "strip.py"
    script.write_text(v.STRIP_SCRIPT)
    return run_py([str(script), name], [site])


def test_B15_strip_keeps_metadata_and_removes_installed_code(tmp_path):
    site = fake_site(tmp_path)
    proc = strip(tmp_path, site)
    assert proc.returncode == 0, proc.stderr
    assert not (site / "demo").exists() and not (site / "demo_helpers.py").exists()
    assert (site / "demo-1.0.dist-info" / "METADATA").exists()


def test_B15_tests_get_metadata_and_import_the_patched_copy(tmp_path):
    site = fake_site(tmp_path)
    assert strip(tmp_path, site).returncode == 0
    work = tmp_path / "work"
    (work / "src" / "demo").mkdir(parents=True)
    (work / "src" / "demo" / "__init__.py").write_text("WHERE = 'patched'\n")
    # Same search order as the container: the mounted copy first, then site-packages.
    check = "import importlib.metadata as m, demo; print(m.version('demo'), demo.WHERE)"
    proc = run_py(check, [work / "src", work, site])
    assert proc.stdout.split() == ["1.0", "patched"], proc.stderr
    # Without the patched copy nothing is importable, so the installed copy cannot sneak in.
    proc = run_py("import demo", [site])
    assert "ModuleNotFoundError" in proc.stderr


def test_B15_strip_fails_for_an_editable_install(tmp_path):
    site = fake_site(tmp_path, extra_files=["__editable__.demo-1.0.pth"])
    proc = strip(tmp_path, site)
    assert proc.returncode != 0 and "editable" in proc.stderr


def test_B15_strip_fails_when_the_package_is_not_installed(tmp_path):
    proc = strip(tmp_path, fake_site(tmp_path), name="not-installed")
    assert proc.returncode != 0 and "not installed" in proc.stderr


def test_B15_build_context_ships_the_strip_script():
    assert ".patchpilot_strip.py" in v.INSTALL_SCRIPT and "pip uninstall" not in v.INSTALL_SCRIPT


# System packages for benchmark repos (click's pager tests need `less`).

def test_system_packages_are_installed_with_apt_before_the_repo():
    text = v.target_dockerfile("test", "click", ["less", "libxml2-dev", "g++"])
    apt = next(line for line in text.splitlines() if "apt-get install" in line)
    assert apt.split()[-4:-1] == ["g++", "less", "libxml2-dev"]          # all three, sorted
    assert text.index("apt-get install") < text.index("COPY . /src")     # before the repo
    assert "rm -rf /var/lib/apt/lists/*" in text
    assert "||" not in text                                               # a failed apt stops the build


def test_no_system_packages_means_no_apt_step():
    assert "apt-get" not in v.target_dockerfile("test", "click")


@pytest.mark.parametrize("bad", ["less; rm -rf /", "Less", "$(id)", "-y", "", "a b", 7])
def test_invalid_system_package_names_are_refused(bad):
    with pytest.raises(ValueError, match="Debian package names"):
        v.target_dockerfile("test", "click", [bad])


def test_build_image_refuses_bad_names_before_calling_docker(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(v.subprocess, "run", lambda *a, **k: calls.append(a))
    with pytest.raises(ValueError):
        v.build_image(tmp_path, system_packages=["less && curl x"])
    assert calls == []
