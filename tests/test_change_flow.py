"""verify_change end to end on a temp git copy of mini_app, offline."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from test_rulebook import embed, rule_reply
from test_setup_file import VALID_SETUP
from test_tools import _bow_embed

from testpulse import ledger
from testpulse.change.verify_change import ChangeError, export_ref
from testpulse.config import Settings, settings
from testpulse.generate.observe import unrewrite_asserts
from testpulse.generate.suite_store import load_suite
from testpulse.kb.knowledge_base import compute_workspace_id
from testpulse.llm.fake import FakeLLM
from testpulse.llm.router import LLMRouter
from testpulse.models import GeneratedTest
from testpulse.sandbox import runner
from testpulse.service import verify_change

MINI_APP = Path(__file__).parent / "fixtures" / "mini_app"
NODE = "app/logic.py::order_total"

PROTECT = """```python
import pytest
from app.logic import order_total
from tp_helpers import observe


def test_total():
    observe(order_total(100, 2))


@pytest.mark.obligations("O4")
def test_too_many():
    with pytest.raises(ValueError):
        order_total(100, 11)
```"""

TWIN = """```python
from app.logic import order_total
from tp_helpers import observe


def test_line_total():
    observe(order_total(250, 4))
```"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout.strip()


def _commit(repo: Path, fee: int) -> str:
    logic = repo / "app" / "logic.py"
    source = (MINI_APP / "app" / "logic.py").read_text(encoding="utf-8")
    source = source.replace("MAX_QUANTITY = 10", f"MAX_QUANTITY = 10\nFEE_CENTS = {fee}")
    source = source.replace("price_cents * quantity", "price_cents * quantity + FEE_CENTS")
    logic.write_text(source, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", f"fee {fee}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    shutil.copytree(MINI_APP, path)
    (path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    _git(path, "init")
    return path


def _writer(request: dict) -> str:
    content = request["messages"][1]["content"]
    return TWIN if "Write ONE test for the business rule" in content else PROTECT


def _oracle(request: dict) -> str:
    line_total = "unit price times the quantity" in request["messages"][1]["content"]
    return json.dumps({"applicable": line_total, "expected": 1000 if line_total else None,
                       "derivation": "250 x 4", "from_example": line_total,
                       "reason_if_not_applicable": None if line_total else "no value"})


def _reader(verdict: str):
    def reply(request: dict) -> str:
        assert "add a fee" in request["messages"][0]["content"]
        assert "FEE_CENTS" in request["messages"][1]["content"]  # the diff
        return json.dumps({"verdicts": [{"test_name": "test_total", "verdict": verdict,
                                         "reason": "because"}]})
    return reply


def _fake(monkeypatch: pytest.MonkeyPatch, verdict: str) -> FakeLLM:
    monkeypatch.setattr("testpulse.kb.rag.indexer.get_embeddings", embed)
    monkeypatch.setattr("testpulse.kb.rag.embedder.get_embedding", _bow_embed)
    monkeypatch.setattr(Settings, "effective_workers", lambda self: 2)
    monkeypatch.setattr(settings, "llm_cache", False)
    fake = FakeLLM({
        "setup_writer": [VALID_SETUP], "rule_reader": rule_reply, "writer": _writer,
        "oracle": _oracle, "change_reader": _reader(verdict),
        "equiv_judge": lambda _r: '{"equivalent": false, "reason": "differs"}',
        "triage_judge": lambda _r: '{"score": 0.9, "reason": "the fee breaks the rule"}'})
    monkeypatch.setattr(LLMRouter, "_completion", lambda self: fake)
    return fake


@pytest.mark.parametrize("verdict", ["intended", "regression"])
def test_changed_constant_is_replayed_judged_and_hunted(
        repo: Path, monkeypatch: pytest.MonkeyPatch, verdict: str) -> None:
    base = _commit(repo, 0)
    head = _commit(repo, 5)
    _fake(monkeypatch, verdict)

    out = verify_change(str(repo), base, head, "add a fee", settings=settings)

    assert not out["errors"]
    change = out["verdicts"][0]
    assert (change["target"], change["test_name"], change["verdict"]) == (
        NODE, "test_total", verdict)
    assert (change["old_value"], change["new_value"]) == ("200", "205")

    saved, entry = load_suite(compute_workspace_id(repo), NODE, settings)
    if verdict == "intended":
        assert "== 205" in saved and out["suite_updates"][0]["target"] == NODE
    else:  # the suite keeps the old value, so the regression cannot be locked in
        assert "== 200" in saved and not out["suite_updates"]

    finding = out["findings"][0]  # the documented line total no longer holds
    assert (finding["tier"], finding["expected"], finding["observed"]) == (
        "confirmed", "1000", "1005")
    assert ledger.findings_of(out["run_id"]) == out["findings"]
    report = Path(out["report_path"]).read_text(encoding="utf-8")
    headings = [line for line in report.splitlines() if line.startswith("## ")]
    assert [h.split(" (")[0] for h in headings] == [
        "## Behaviour changes", "## Findings", "## Targets", "## Open obligations", "## Notes"]
    assert not runner._POOLS
    assert ledger.run_with_targets(out["run_id"])["status"] == "done"


def test_export_leaves_secrets_out_and_rejects_bad_refs(repo: Path, tmp_path: Path) -> None:
    base = _commit(repo, 0)
    exported = export_ref(repo, base, tmp_path / "export")
    assert (exported / "app" / "logic.py").exists() and not (exported / ".env").exists()
    for ref in ("--output=x", "no-such-ref"):
        with pytest.raises(ChangeError):
            export_ref(repo, ref, tmp_path / "other")


def test_unrewrite_turns_literal_asserts_back_into_observe() -> None:
    test = GeneratedTest(
        name="test_a", target="t", kind="protect",
        source="def test_a():\n    x = f()\n    assert x == [1, 2]\n    assert x == y\n"
               "    assert (a and b) == True\n")
    source, pairs = unrewrite_asserts(test)
    assert "observe(x)" in source and "assert x == y" in source
    assert pairs == [("x", "[1, 2]"), ("a and b", "True")]
    with pytest.raises(ValueError):
        unrewrite_asserts(test.model_copy(update={"pinned": True}))
