from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from testpulse.prepare.setup_file import support_files
from testpulse.sandbox.runner import LocalSandbox, SandboxPool, make_runner

MINI_APP = Path(__file__).parent / "fixtures" / "mini_app"
TP_SETUP = "VALUE = 1\n"

TESTS = '''
import time

from app.logic import order_total
from tp_helpers import observe


def test_passes():
    assert order_total(100, 2) == 200


def test_fails():
    assert order_total(100, 2) == 201


def test_raises_in_app():
    order_total(100, 11)


def test_observes():
    observe(order_total(100, 3))
    observe({"a": [1, (2, None)]})


def test_observes_object():
    observe(object())


def test_sleeps():
    time.sleep(30)
'''


def _tree_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        digest.update(path.relative_to(root).as_posix().encode() + path.read_bytes())
    return digest.hexdigest()


@pytest.fixture
def sandbox():
    runner = LocalSandbox()
    runner.start(MINI_APP, support_files(TP_SETUP))
    yield runner
    runner.stop()


def test_outcomes_kinds_and_location(sandbox: LocalSandbox) -> None:
    before = _tree_hash(MINI_APP)
    result = sandbox.run_tests({"test_x.py": TESTS},
                               select=["test_passes", "test_fails", "test_raises_in_app"])
    by_name = {o.name: o for o in result.outcomes}
    assert by_name["test_passes"].outcome == "passed"
    assert by_name["test_fails"].failure_kind == "assertion"
    assert by_name["test_raises_in_app"].failure_kind == "exception_in_target"
    assert by_name["test_raises_in_app"].location == "app/logic.py:7"
    assert result.exit_code == 1 and result.log_tail
    assert _tree_hash(MINI_APP) == before


def test_observe_mode_records_values_and_flags_non_literals(sandbox: LocalSandbox) -> None:
    result = sandbox.run_tests({"test_x.py": TESTS}, observe=True,
                               select=["test_observes", "test_observes_object"], seed=7)
    assert result.observed["test_observes"] == ["300", "{'a': [1, (2, None)]}"]
    assert "test_observes_object" in result.observed_errors
    assert "test_observes" not in result.observed_errors


def test_timeout_marks_unfinished_tests(sandbox: LocalSandbox) -> None:
    result = sandbox.run_tests({"test_x.py": TESTS}, select=["test_sleeps"], timeout_s=5)
    assert [o.failure_kind for o in result.outcomes] == ["timeout"]


def test_broken_module_is_a_collection_error(sandbox: LocalSandbox) -> None:
    code = "import does_not_exist\n\ndef test_a():\n    pass\n"
    result = sandbox.run_tests({"test_broken.py": code})
    assert [(o.name, o.failure_kind) for o in result.outcomes] == [("test_a", "collection_error")]


def test_unknown_backend_and_pool_reuse(tmp_path: Path) -> None:
    from testpulse.config import settings

    with pytest.raises(ValueError):
        make_runner("host")
    pool = SandboxPool("run-x", settings, MINI_APP, support_files(TP_SETUP), backend="local")
    first = pool.acquire()
    pool.release(first)
    assert pool.acquire() is first
    pool.close()


def test_discarded_runner_is_never_reused(tmp_path: Path) -> None:
    """A runner that may hold a mutant is stopped and replaced, not handed out again."""
    from testpulse.config import settings

    pool = SandboxPool("run-y", settings.model_copy(update={"workers": 1}), MINI_APP,
                       support_files(TP_SETUP), backend="local")
    first = pool.acquire()
    first.apply_mutant("app/logic.py", "BROKEN = True\n")
    pool.discard(first)
    second = pool.acquire()  # the only slot was freed, so a fresh copy starts
    assert second is not first
    assert "BROKEN" not in (second.work / "app" / "app" / "logic.py").read_text(encoding="utf-8")
    pool.close()
