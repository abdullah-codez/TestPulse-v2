"""
Sandbox runners (CONTRACTS §7). A runner is started once, then runs many test batches.

- WarmDockerSandbox ("docker", default): one long-lived, network-less, resource-capped
  container per worker; the snapshot is streamed in once and each batch is a `docker exec`.
- LocalSandbox ("local", explicit opt-in for dev): the same layout in a temp dir, run with the
  host interpreter and a minimal environment.

There is no fallback from docker to local.
"""

from __future__ import annotations

import io
import itertools
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Protocol

import structlog

from testpulse import ledger
from testpulse.config import Settings, get_settings
from testpulse.models import RunResult
from testpulse.sandbox.results import parse_results, test_function_names

logger = structlog.get_logger(__name__)

# Host variables the local sandbox passes through; everything else (API keys) is withheld.
_LOCAL_ENV_ALLOWLIST = ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT",
                        "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "LANG", "LC_ALL")
_PYTEST_INI = "[pytest]\n"  # stops pytest from picking up configuration further up the tree
_FILE_NAME = re.compile(r"^[A-Za-z0-9_]+\.(py|ini)$")
_LOG_LINES = 60
_container_numbers = itertools.count()


class SandboxUnavailableError(RuntimeError):
    """The configured sandbox backend cannot run."""


class SandboxRunner(Protocol):
    def start(self, snapshot_dir: Path, support_files: dict[str, str],
              extra_env: dict[str, str] | None = None) -> None: ...
    def run_tests(self, files: dict[str, str], *, select: list[str] | None = None,
                  seed: int | None = None, coverage_file: str | None = None,
                  observe: bool = False, timeout_s: int | None = None,
                  purpose: str = "run", target: str | None = None) -> RunResult: ...
    def apply_mutant(self, rel_path: str, new_source: str) -> None: ...
    def restore(self, rel_path: str) -> None: ...
    def stop(self) -> None: ...


def _node_ids(files: dict[str, str], select: list[str]) -> list[str]:
    where = {name: file for file, code in files.items() for name in test_function_names(code)}
    unknown = [n for n in select if n not in where]
    if unknown:
        raise ValueError(f"selected tests not found in the given files: {unknown}")
    return [f"{where[n]}::{n}" for n in select]


def _read_observed(text: str | None) -> tuple[dict[str, list[str]], dict[str, str]]:
    observed: dict[str, list[tuple[int, str]]] = {}
    errors: dict[str, str] = {}
    for line in (text or "").splitlines():
        row = json.loads(line)
        observed.setdefault(row["test"], []).append((row["index"], row["repr"]))
        if not row["ok"]:
            errors.setdefault(row["test"], row["repr"])
    return {t: [r for _, r in sorted(v)] for t, v in observed.items()}, errors


class _Runner:
    """What both backends share; subclasses provide the file and process operations."""

    app_dir = ""  # where the app copy lives, as pytest sees it
    out_dir = ""

    def __init__(self, settings: Settings | None = None, run_id: str | None = None) -> None:
        self.settings = settings or get_settings()
        self.run_id = run_id
        self.support_files: dict[str, str] = {}

    def run_tests(self, files: dict[str, str], *, select: list[str] | None = None,
                  seed: int | None = None, coverage_file: str | None = None,
                  observe: bool = False, timeout_s: int | None = None,
                  purpose: str = "run", target: str | None = None) -> RunResult:
        if coverage_file:
            raise NotImplementedError("coverage collection arrives in M3")
        all_files = {**self.support_files, "pytest.ini": _PYTEST_INI, **files}
        for name in all_files:
            if not _FILE_NAME.match(name):
                raise ValueError(f"invalid test file name: {name!r}")
        targets = _node_ids(files, select) if select else ["."]

        self._clear()
        for name, source in all_files.items():
            self._write(name, source)

        args = [*targets, "-q", "--tb=long", "-p", "no:cacheprovider",
                f"--junitxml={self.out_dir}/junit.xml"]
        args += ["-p", "no:randomly"] if seed is None else ["-p", "randomly",
                                                             f"--randomly-seed={seed}"]
        env = {"TESTPULSE_OBSERVE_FILE": f"{self.out_dir}/observed.jsonl"} if observe else {}

        started = time.monotonic()
        exit_code, output, timed_out = self._pytest(
            args, env, timeout_s or self.settings.sandbox_timeout_seconds)
        duration = round(time.monotonic() - started, 2)
        log_tail = "\n".join(output.splitlines()[-_LOG_LINES:])

        outcomes = parse_results(
            self._read_out("junit.xml"), {n: c for n, c in files.items() if n.endswith(".py")},
            app_dir=self.app_dir, expected=select, log=log_tail, timed_out=timed_out)
        observed, observed_errors = ({}, {})
        if observe:
            observed, observed_errors = _read_observed(self._read_out("observed.jsonl"))

        ledger.log_sandbox_run(
            run_id=self.run_id, target=target, purpose=purpose, n_tests=len(outcomes),
            passed=sum(o.outcome == "passed" for o in outcomes),
            failed=sum(o.outcome == "failed" for o in outcomes),
            errors=sum(o.outcome == "error" for o in outcomes), seconds=duration)
        return RunResult(outcomes=outcomes, observed=observed, observed_errors=observed_errors,
                         duration_s=duration, exit_code=exit_code, log_tail=log_tail)

    def apply_mutant(self, rel_path: str, new_source: str) -> None:
        raise NotImplementedError("mutants arrive in M3")

    def restore(self, rel_path: str) -> None:
        raise NotImplementedError("mutants arrive in M3")

    # backend operations
    def _clear(self) -> None: raise NotImplementedError
    def _write(self, name: str, source: str) -> None: raise NotImplementedError
    def _read_out(self, name: str) -> str | None: raise NotImplementedError
    def _pytest(self, args: list[str], env: dict[str, str], timeout: int) -> tuple[int, str, bool]:
        raise NotImplementedError


class LocalSandbox(_Runner):
    """Host interpreter on a throw-away copy. Not isolated: development use only."""

    def __init__(self, settings: Settings | None = None, run_id: str | None = None) -> None:
        super().__init__(settings, run_id)
        self.work: Path | None = None
        self.env: dict[str, str] = {}

    def start(self, snapshot_dir: Path, support_files: dict[str, str],
              extra_env: dict[str, str] | None = None) -> None:
        self.work = Path(tempfile.mkdtemp(prefix="tp_local_")).resolve()
        shutil.copytree(snapshot_dir, self.work / "app")
        shutil.copytree(snapshot_dir, self.work / "pristine")
        (self.work / "tests").mkdir()
        (self.work / "out").mkdir()
        self.app_dir = (self.work / "app").as_posix()
        self.out_dir = (self.work / "out").as_posix()
        self.support_files = dict(support_files)
        self.env = {k: os.environ[k] for k in _LOCAL_ENV_ALLOWLIST if k in os.environ}
        self.env.update({
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(self.work / "app"),
            "PYTHONIOENCODING": "utf-8",
            "DATABASE_URL": f"sqlite:///{(self.work / 'app.db').as_posix()}",
            "TESTPULSE_SANDBOX": "1",
            **(extra_env or {}),
        })

    def _clear(self) -> None:
        for name in ("tests", "out"):
            shutil.rmtree(self.work / name, ignore_errors=True)
            (self.work / name).mkdir(exist_ok=True)

    def _write(self, name: str, source: str) -> None:
        (self.work / "tests" / name).write_text(source, encoding="utf-8")

    def _read_out(self, name: str) -> str | None:
        path = self.work / "out" / name
        return path.read_text(encoding="utf-8", errors="replace") if path.exists() else None

    def _pytest(self, args: list[str], env: dict[str, str], timeout: int) -> tuple[int, str, bool]:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", *args], cwd=self.work / "tests",
                env={**self.env, **env}, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, f"timed out after {timeout}s", True
        return proc.returncode, proc.stdout + proc.stderr, False

    def stop(self) -> None:
        if self.work:
            shutil.rmtree(self.work, ignore_errors=True)
            self.work = None


def _docker(*args: str, stdin: bytes | None = None,
            timeout: int = 60) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["docker", *args], input=stdin, capture_output=True, timeout=timeout)


def _snapshot_tar(snapshot_dir: Path) -> bytes:
    def normalise(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = info.gid = 0
        info.uname = info.gname = "root"
        info.mode = 0o755 if info.isdir() else 0o644
        return info

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        tar.add(snapshot_dir, arcname=".", filter=normalise)
    return buffer.getvalue()


class WarmDockerSandbox(_Runner):
    app_dir = "/work/app"
    out_dir = "/work/out"

    def __init__(self, settings: Settings | None = None, run_id: str | None = None) -> None:
        super().__init__(settings, run_id)
        self.name: str | None = None

    def _checked(self, *args: str, stdin: bytes | None = None, timeout: int = 60) -> bytes:
        proc = _docker(*args, stdin=stdin, timeout=timeout)
        if proc.returncode != 0:
            raise SandboxUnavailableError(
                f"docker {args[0]} failed: {proc.stderr.decode(errors='replace').strip()[:500]}")
        return proc.stdout

    def run_command(self, name: str, extra_env: dict[str, str] | None = None) -> list[str]:
        memory = self.settings.sandbox_memory_limit
        env = {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "/work/app", "HOME": "/tmp",
               "DATABASE_URL": "sqlite:////tmp/app.db", "TESTPULSE_SANDBOX": "1",
               **(extra_env or {})}
        return [
            "run", "-d", "--name", name, "--network=none", "--read-only",
            "--tmpfs", "/tmp:rw,size=256m", "--tmpfs", "/work:rw,exec,size=768m",
            f"--memory={memory}", f"--memory-swap={memory}",
            f"--cpus={self.settings.sandbox_cpus}", "--pids-limit=256",
            "--cap-drop=ALL", "--security-opt=no-new-privileges",
            *[item for key, value in env.items() for item in ("-e", f"{key}={value}")],
            self.settings.sandbox_image, "sleep", "infinity",
        ]

    def start(self, snapshot_dir: Path, support_files: dict[str, str],
              extra_env: dict[str, str] | None = None) -> None:
        owner = self.run_id or f"adhoc-{secrets.token_hex(3)}"
        self.name = f"tp-{owner}-w{next(_container_numbers)}"
        self.support_files = dict(support_files)
        try:
            self._checked(*self.run_command(self.name, extra_env), timeout=120)
            self._checked("exec", self.name, "mkdir", "-p", "/work/app", "/work/pristine",
                          "/work/tests", "/work/out")
            self._checked("exec", "-i", self.name, "tar", "-xf", "-", "-C", "/work/app",
                          stdin=_snapshot_tar(Path(snapshot_dir)), timeout=300)
            self._checked("exec", self.name, "cp", "-a", "/work/app/.", "/work/pristine/")
        except BaseException:
            self.stop()
            raise

    def _clear(self) -> None:
        self._checked("exec", self.name, "sh", "-c",
                      "rm -rf /work/tests /work/out && mkdir -p /work/tests /work/out")

    def _write(self, name: str, source: str) -> None:  # name is validated by run_tests
        self._checked("exec", "-i", self.name, "sh", "-c", f"cat > /work/tests/{name}",
                      stdin=source.encode("utf-8"))

    def _read_out(self, name: str) -> str | None:
        proc = _docker("exec", self.name, "cat", f"/work/out/{name}")
        return proc.stdout.decode("utf-8", errors="replace") if proc.returncode == 0 else None

    def _pytest(self, args: list[str], env: dict[str, str], timeout: int) -> tuple[int, str, bool]:
        env_args = [item for key, value in env.items() for item in ("-e", f"{key}={value}")]
        try:
            proc = _docker("exec", "-w", "/work/tests", *env_args, self.name,
                           "python", "-m", "pytest", *args, timeout=timeout)
        except subprocess.TimeoutExpired:
            _docker("exec", self.name, "pkill", "-9", "-f", "pytest")
            return 124, f"timed out after {timeout}s", True
        output = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
        return proc.returncode, output, False

    def stop(self) -> None:
        if self.name:
            _docker("rm", "-f", self.name)
            self.name = None


def check_docker(settings: Settings) -> None:
    build = (f"docker build -f docker/Dockerfile.sandbox -t {settings.sandbox_image} docker/")
    try:
        info = _docker("info", "--format", "{{.ServerVersion}}", timeout=30)
        image = _docker("image", "inspect", settings.sandbox_image, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SandboxUnavailableError(f"Docker is not available: {exc}") from exc
    if info.returncode != 0:
        raise SandboxUnavailableError(f"Docker daemon is not running. Start it, then: {build}")
    if image.returncode != 0:
        raise SandboxUnavailableError(
            f"Sandbox image '{settings.sandbox_image}' is not built. Run: {build}")


def make_runner(backend: str | None = None, *, settings: Settings | None = None,
                run_id: str | None = None) -> SandboxRunner:
    settings = settings or get_settings()
    chosen = backend or settings.sandbox_backend
    if chosen == "local":
        logger.warning("sandbox.local_backend", note="tests run on the host interpreter")
        return LocalSandbox(settings, run_id)
    if chosen != "docker":
        raise ValueError(f"unknown sandbox backend: {chosen!r}")
    check_docker(settings)
    return WarmDockerSandbox(settings, run_id)


class SandboxPool:
    """Up to `effective_workers()` warm runners for one run, started when first needed."""

    def __init__(self, run_id: str, settings: Settings, snapshot_dir: Path,
                 support_files: dict[str, str], extra_env: dict[str, str] | None = None,
                 backend: str | None = None) -> None:
        self.run_id, self.settings, self.backend = run_id, settings, backend
        self.snapshot_dir, self.support_files = snapshot_dir, support_files
        self.extra_env = extra_env
        self.size = settings.effective_workers()
        self._idle: queue.Queue[SandboxRunner] = queue.Queue()
        self._all: list[SandboxRunner] = []
        self._lock = threading.Lock()

    def acquire(self) -> SandboxRunner:
        with self._lock:
            if self._idle.empty() and len(self._all) < self.size:
                runner = make_runner(self.backend, settings=self.settings, run_id=self.run_id)
                runner.start(self.snapshot_dir, self.support_files, self.extra_env)
                self._all.append(runner)
                return runner
        return self._idle.get()

    def release(self, runner: SandboxRunner) -> None:
        self._idle.put(runner)

    def close(self) -> None:
        for runner in self._all:
            runner.stop()
        self._all.clear()
        self._idle = queue.Queue()


_POOLS: dict[str, SandboxPool] = {}


def open_pool(run_id: str, *args, **kwargs) -> SandboxPool:
    _POOLS[run_id] = SandboxPool(run_id, *args, **kwargs)
    return _POOLS[run_id]


def get_pool(run_id: str) -> SandboxPool:
    return _POOLS[run_id]


def close_pool(run_id: str) -> None:
    pool = _POOLS.pop(run_id, None)
    if pool:
        pool.close()
