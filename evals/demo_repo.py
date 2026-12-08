"""Build the git repository of the regression demo (M5 Task 7).

    python evals/demo_repo.py <new empty folder>

Three commits of ShopLite: `base` as it is, `fixed` with bug N1 fixed (the fix is taken from
the answer key), and `broken` which also moves the free-shipping threshold. Prints the commands
to run. Only this script, the scorer and `snapshot --eval` read the answer key.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHIPPING = ("app/services/pricing.py", "FREE_SHIPPING_THRESHOLD_CENTS = 5_000",
            "FREE_SHIPPING_THRESHOLD_CENTS = 6_000")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=TestPulse demo",
                    "-c", "user.email=demo@testpulse.invalid", "-c", "commit.gpgsign=false",
                    "-c", "core.autocrlf=false", *args], check=True, capture_output=True,
                   stdin=subprocess.DEVNULL)


def _replace(repo: Path, rel: str, old: str, new: str) -> None:
    path = repo / rel
    text = path.read_text(encoding="utf-8")
    if old not in text:
        raise SystemExit(f"text to replace not found in {rel}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")


def _commit(repo: Path, name: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", name)
    _git(repo, "tag", name)


def build(dest: Path) -> None:
    key = json.loads((ROOT / "evals" / "shoplite_answer_key.json").read_text(encoding="utf-8"))
    fix = next(bug["fix"] for bug in key["bugs"] if bug["id"] == "N1")
    shutil.copytree(ROOT / "fixtures" / "shoplite", dest, dirs_exist_ok=False,
                    ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.db"))
    _git(dest, "init")
    _commit(dest, "base")
    _replace(dest, fix["file"], fix["buggy"], fix["fixed"])
    _commit(dest, "fixed")
    _replace(dest, *SHIPPING)
    _commit(dest, "broken")
    _git(dest, "checkout", "base")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    target = Path(sys.argv[1]).resolve()
    build(target)
    task = "fix tax rounding to half-up"
    print(f'python -m testpulse snapshot "{target}" --eval shoplite')
    print(f'python -m testpulse change "{target}" --base base --head fixed --task "{task}"')
    print(f'python -m testpulse change "{target}" --base fixed --head broken --task "{task}"')
