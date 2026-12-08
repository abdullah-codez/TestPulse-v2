from __future__ import annotations

from pathlib import Path

import pytest

from testpulse.config import settings
from testpulse.prepare.setup_file import support_files
from testpulse.sandbox.runner import SandboxUnavailableError, WarmDockerSandbox, check_docker

MINI_APP = Path(__file__).parent / "fixtures" / "mini_app"


def _docker_ready() -> bool:
    try:
        check_docker(settings)
    except SandboxUnavailableError:
        return False
    return True


pytestmark = [pytest.mark.docker,
              pytest.mark.skipif(not _docker_ready(), reason="Docker or sandbox image missing")]


def test_start_write_run_observe_timeout_stop() -> None:
    code = ("import time\nfrom app.logic import order_total\nfrom tp_helpers import observe\n\n"
            "def test_total():\n    observe(order_total(100, 3))\n\n"
            "def test_slow():\n    time.sleep(60)\n")
    runner = WarmDockerSandbox()
    runner.start(MINI_APP, support_files("VALUE = 1\n"))
    try:
        result = runner.run_tests({"test_x.py": code}, select=["test_total"], observe=True, seed=3)
        assert [o.outcome for o in result.outcomes] == ["passed"], result.log_tail
        assert result.observed == {"test_total": ["300"]}
        slow = runner.run_tests({"test_x.py": code}, select=["test_slow"], timeout_s=5)
        assert [o.failure_kind for o in slow.outcomes] == ["timeout"]
        again = runner.run_tests({"test_x.py": code}, select=["test_total"], observe=True)
        assert [o.outcome for o in again.outcomes] == ["passed"], again.log_tail
    finally:
        runner.stop()
