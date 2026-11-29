"""Static guard: each weakening is rejected, each loosening is flagged, real fixes pass."""

from pathlib import Path

import pytest

from flaky_anything.errors import FlakyAnythingError
from flaky_anything.fix.backends import FileChange, Patch
from flaky_anything.fix.guards import check_patch, is_test_file, static_guard

T = "tests/test_a.py"
ORIGINAL = """\
import pytest
from app import cache, total


def test_victim():
    assert cache.size() == 0


def test_total():
    assert total([1, 2]) == 3


class TestC:
    def test_m(self):
        self.assertEqual(total([1]), 1)
"""


def guard(new: str, old: str | None = ORIGINAL, path: str = T):  # type: ignore[no-untyped-def]
    return static_guard({path: old}, {path: new})


# -- legitimate fixes pass ---------------------------------------------------------------


def test_unchanged_and_real_fixes_pass() -> None:
    assert guard(ORIGINAL).ok
    fixture_fix = ORIGINAL.replace(
        "def test_victim():",
        "@pytest.fixture(autouse=True)\ndef _reset():\n    cache.clear()\n\n\ndef test_victim():",
    )
    r = guard(fixture_fix)
    assert r.ok
    assert r.flags == []
    more = ORIGINAL.replace("== 3\n", "== 3\n    assert total([]) == 0\n")
    assert guard(more).ok


def test_production_files_are_not_inspected() -> None:
    assert static_guard({"app.py": "x = 1"}, {"app.py": "import time; time.sleep(9)"}).ok


def test_new_test_file_with_skip_is_rejected() -> None:
    assert not guard("import pytest\npytest.skip('x', allow_module_level=True)\n", old=None).ok


# -- violations ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("new", "expect"),
    [
        (ORIGINAL.replace("def test_total", "def total_check"), "test_total: test deleted"),
        (ORIGINAL.replace("    def test_m", "    def m"), "TestC.test_m: test deleted"),
        (
            ORIGINAL.replace("assert total([1, 2]) == 3", "total([1, 2])"),
            "assertions dropped 1 -> 0",
        ),
        (ORIGINAL.replace("assert total([1, 2]) == 3", "assert True"), "assertions dropped"),
        (
            ORIGINAL.replace("self.assertEqual(total([1]), 1)", "pass"),
            "TestC.test_m: reachable assertions dropped",
        ),
        (ORIGINAL.replace("def test_victim", "@pytest.mark.skip\ndef test_victim"), "new skip"),
        (
            ORIGINAL.replace(
                "def test_victim", "@pytest.mark.skipif(True, reason='')\ndef test_victim"
            ),
            "new skip",
        ),
        (ORIGINAL.replace("def test_victim", "@pytest.mark.xfail\ndef test_victim"), "new skip"),
        (
            ORIGINAL.replace("def test_victim", "@pytest.mark.flaky(reruns=3)\ndef test_victim"),
            "new skip/xfail/flaky/rerun",
        ),
        (
            ORIGINAL.replace(
                "    assert cache.size() == 0", "    pytest.skip()\n    assert cache.size() == 0"
            ),
            "new skip",
        ),
        (
            ORIGINAL.replace(
                "    assert cache.size() == 0",
                "    try:\n        assert cache.size() == 0\n"
                "    except AssertionError:\n        pass",
            ),
            "around assertions",
        ),
        (
            ORIGINAL.replace(
                "    assert cache.size() == 0",
                "    with contextlib.suppress(AssertionError):\n        assert cache.size() == 0",
            ),
            "around assertions",
        ),
        (
            ORIGINAL.replace(
                "    assert cache.size() == 0", "    time.sleep(1)\n    assert cache.size() == 0"
            ),
            "new sleep",
        ),
        ("def test_victim(:\n", "does not parse"),
    ],
)
def test_weakening_is_rejected(new: str, expect: str) -> None:
    r = guard(new)
    assert not r.ok
    assert any(expect in v for v in r.violations), r.violations


def test_conftest_autouse_skip_is_rejected() -> None:
    conftest = "import pytest\n\n@pytest.fixture(autouse=True)\ndef _s():\n    pytest.skip()\n"
    assert not guard(conftest, old="", path="tests/conftest.py").ok


# -- flags -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("old_line", "new_line", "expect"),
    [
        ("assert total([1, 2]) == 3", "assert 3 in [total([1, 2])]", "membership (in)"),
        ("assert total([1, 2]) == 3", "assert total([1, 2]) == pytest.approx(3)", "approx"),
        ("assert total([1, 2]) == 3", "assert sorted([total([1, 2])]) == [3]", "order-insensitive"),
        ("assert total([1, 2]) == 3", "assert total([1, 2])", "exact comparisons 1 -> 0"),
        (
            "assert total([1, 2]) == 3",
            "assert total([1, 2]) == pytest.approx(3, rel=0.5)",
            "tolerance >= 0.1",
        ),
        ("def test_total():", "@pytest.mark.timeout(60)\ndef test_total():", "new timeout"),
    ],
)
def test_loosening_is_flagged_not_rejected(old_line: str, new_line: str, expect: str) -> None:
    r = guard(ORIGINAL.replace(old_line, new_line))
    assert r.ok, r.violations
    assert any(expect in f for f in r.flags), r.flags


def test_is_test_file() -> None:
    assert [is_test_file(p) for p in ("tests/test_a.py", "a_test.py", "conftest.py", "app.py")] == [
        True,
        True,
        True,
        False,
    ]


def test_check_patch_reads_the_originals(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / T).write_text(ORIGINAL)
    bad = Patch(
        files=[FileChange(path=T, new_content=ORIGINAL.replace("def test_total", "def gone"))],
        explanation="e",
        touches_production_code=False,
    )
    assert check_patch(tmp_path, bad).violations == [f"{T}::test_total: test deleted"]


# -- loopholes from review (each must be rejected) -------------------------------------------

V_BODY = "    assert cache.size() == 0"


@pytest.mark.parametrize(
    ("replacement", "expect"),
    [
        ("    return\n" + V_BODY, "reachable assertions dropped"),
        ("    if False:\n" + "    " + V_BODY, "reachable assertions dropped"),
        ("    def later():\n" + "    " + V_BODY, "reachable assertions dropped"),
        ("    os._exit(0)\n" + V_BODY, "skip/xfail/flaky/rerun/exit"),
        ("    assert cache.size() == 0 or True", "reachable assertions dropped"),
        ("    assert (cache.size() == 0, 'msg')", "reachable assertions dropped"),
        ("    assert cache.size() == cache.size()", "reachable assertions dropped"),
        ("    assert 1 == 1", "reachable assertions dropped"),
        ("    assert cache.size() == 0 if cache else True", "reachable assertions dropped"),
        ("    try:\n    " + V_BODY + "\n    finally:\n        return", "around assertions"),
        ("    with pytest.raises(AssertionError):\n    " + V_BODY, "around assertions"),
        ("    request.node.add_marker('xfail')\n" + V_BODY, "skip/xfail/flaky/rerun/exit"),
        ("    getattr(pytest, 'sk' + 'ip')()\n" + V_BODY, "skip/xfail/flaky/rerun/exit"),
        ("    pytest.exit('bye')\n" + V_BODY, "skip/xfail/flaky/rerun/exit"),
    ],
)
def test_review_loopholes_are_rejected(replacement: str, expect: str) -> None:
    r = guard(ORIGINAL.replace(V_BODY, replacement))
    assert not r.ok
    assert any(expect in v for v in r.violations), r.violations


def test_moving_a_skip_onto_the_victim_is_rejected() -> None:
    old = ORIGINAL.replace("def test_total", "@pytest.mark.skip\ndef test_total")
    new = ORIGINAL.replace("def test_victim", "@pytest.mark.skip\ndef test_victim")
    r = guard(new, old=old)
    assert any("test_victim: new skip" in v for v in r.violations), r.violations


def test_dropped_parametrize_cases_are_rejected() -> None:
    old = (
        "import pytest\n\n"
        "@pytest.mark.parametrize('x', [1, 2, 3])\ndef test_p(x):\n    assert f(x)\n"
    )
    r = guard(old.replace("[1, 2, 3]", "[1]"), old=old)
    assert any("parametrize cases dropped 3 -> 1" in v for v in r.violations)


def test_collection_hooks_and_config_edits_are_rejected() -> None:
    hook = "def pytest_collection_modifyitems(config, items):\n    items.clear()\n"
    assert not guard(hook, old="", path="tests/conftest.py").ok
    assert not guard(hook, old="", path="plugins/helpers.py").ok  # any .py file
    assert not static_guard({}, {"pyproject.toml": "[tool.pytest.ini_options]\n"}).ok
    assert not static_guard({}, {"pytest.ini": "[pytest]\naddopts = -k 'not a'\n"}).ok


def test_skip_in_a_helper_module_is_rejected() -> None:
    helper = "import pytest\n\n@pytest.fixture\ndef x():\n    pytest.skip('no')\n"
    assert not guard(helper, old="", path="tests/helpers.py").ok


@pytest.mark.parametrize(
    ("replacement", "expect"),
    [
        ("    for _ in range(3):\n        cache.clear()\n" + V_BODY, "new loop"),
        ("    monkeypatch.setattr(cache, 'size', lambda: 0)\n" + V_BODY, "new setattr/patch"),
        ("    x = pytest.approx(0, abs=T)\n" + V_BODY, "non-constant"),
    ],
)
def test_suspicious_but_legal_is_flagged(replacement: str, expect: str) -> None:
    r = guard(ORIGINAL.replace(V_BODY, replacement))
    assert r.ok, r.violations
    assert any(expect in f for f in r.flags), r.flags


def test_no_false_positives_on_playbook_fixes() -> None:
    for fix in (
        "    await asyncio.sleep(0)\n" + V_BODY,
        "    monkeypatch.setenv('CORPUS_MODE', 'fast')\n" + V_BODY,
        "    with time_machine.travel('2027-01-01'):\n    " + V_BODY,
    ):
        assert guard(ORIGINAL.replace(V_BODY, fix)).ok, fix
    prod = "class Client:\n    retries = 3\n\n    def get(self):\n        return self.retry()\n"
    assert static_guard({"app.py": ""}, {"app.py": prod}).ok
    with pytest.raises(FlakyAnythingError, match="original does not parse"):
        guard(ORIGINAL, old="def broken(:\n")
