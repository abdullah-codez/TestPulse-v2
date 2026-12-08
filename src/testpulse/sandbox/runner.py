"""
Sandbox runners (CONTRACTS §7). A runner is started once, then runs many test batches.

- WarmDockerSandbox ("docker", default): one long-lived, network-less, resource-capped
  container per worker; the snapshot is streamed in once and each batch is a `docker exec`.
- LocalSandbox ("local", explicit opt-in for dev): the same layout in a temp dir, run with the
  host interpreter and a minimal environment.

There is no fallback from docker to local.
"""

from __future__ import annotations

import ast
import io
import itertools
import json
import os
import queue
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Protocol

import structlog

from testpulse import ledger
from testpulse.config import Settings, get_settings
from testpulse.models import CoverageData, RunResult
from testpulse.sandbox.coverage import parse_coverage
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


def _checked_rel(rel_path: str) -> str:
    """A path inside the app copy, with forward slashes."""
    path = PurePosixPath(rel_path.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts or ":" in str(path) or path.suffix != ".py":
        raise ValueError(f"not a Python file of the app: {rel_path!r}")
    return str(path)


def _node_ids(files: dict[str, str], select: list[str]) -> list[str]:
    where = {name: file for file, code in files.items() for name in test_function_names(code)}
    unknown = [n for n in select if n not in where]
    if unknown:
        raise ValueError(f"selected tests not found in the given files: {unknown}")
    return [f"{where[n]}::{n}" for n in select]


_PRIMITIVES = (int, float, str, bool, type(None), list, tuple, dict)


def _is_primitive_literal(text: str) -> bool:
    """Checked again here: the `ok` flag comes from inside the sandbox, and these values are
    written into tests that people may run on their own machine."""
    try:
        value = ast.literal_eval(text)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return False
    stack = [value]
    while stack:
        item = stack.pop()
        if not isinstance(item, _PRIMITIVES):
            return False
        if isinstance(item, list | tuple):
            stack.extend(item)
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
    return True


def _read_observed(text: str | None) -> tuple[dict[str, list[str]], dict[str, str]]:
    observed: dict[str, list[tuple[int, str]]] = {}
    errors: dict[str, str] = {}
    for line in (text or "").splitlines():
        row = json.loads(line)
        observed.setdefault(row["test"], []).append((row["index"], row["repr"]))
        if not row["ok"] or not _is_primitive_literal(str(row["repr"])):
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
        all_files = {**self.support_files, "pytest.ini": _PYTEST_INI, **files}
        for name in all_files:
            if not _FILE_NAME.match(name):
                raise ValueError(f"invalid test file name: {name!r}")
        targets = _node_ids(files, select) if select else ["."]

        self._reset(all_files)

        args = [*targets, "-q", "--tb=long", "-p", "no:cacheprovider", "-p", "time_machine",
                f"--junitxml={self.out_dir}/junit.xml"]
        if seed is not None:
            args += ["-p", "randomly", f"--randomly-seed={seed}"]
        # Only the plugins named here load: others add seconds to every run (langsmith,
        # hypothesis) and differ between machines.
        env = {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
        if observe:
            env["TESTPULSE_OBSERVE_FILE"] = f"{self.out_dir}/observed.jsonl"
        if coverage_file:
            args += ["-p", "pytest_cov", f"--cov={self.app_dir}", "--cov-branch",
                     "--cov-context=test", "--cov-report="]
            env["COVERAGE_FILE"] = f"{self.out_dir}/.coverage"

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
        coverage = self._coverage(coverage_file) if coverage_file else None

        ledger.log_sandbox_run(
            run_id=self.run_id, target=target, purpose=purpose, n_tests=len(outcomes),
            passed=sum(o.outcome == "passed" for o in outcomes),
            failed=sum(o.outcome == "failed" for o in outcomes),
            errors=sum(o.outcome == "error" for o in outcomes), seconds=duration)
        return RunResult(outcomes=outcomes, observed=observed, observed_errors=observed_errors,
                         coverage=coverage, duration_s=duration, exit_code=exit_code,
                         log_tail=log_tail)

    def _coverage(self, target_file: str) -> CoverageData:
        self._python(["-m", "coverage", "json", f"--data-file={self.out_dir}/.coverage",
                      "-o", f"{self.out_dir}/cov.json", "--show-contexts"])
        text = self._read_out("cov.json")  # missing when no test got far enough to be measured
        return parse_coverage(json.loads(text) if text else {}, target_file)

    # backend operations
    def apply_mutant(self, rel_path: str, new_source: str) -> None: raise NotImplementedError
    def restore(self, rel_path: str) -> None: raise NotImplementedError
    def _python(self, args: list[str]) -> None: raise NotImplementedError
    def _reset(self, files: dict[str, str]) -> None:
        """Empty the tests and report dirs, then write `files` into the tests dir."""
        raise NotImplementedError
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

    def _reset(self, files: dict[str, str]) -> None:
        for name in ("tests", "out"):
            shutil.rmtree(self.work / name, ignore_errors=True)
            (self.work / name).mkdir(exist_ok=True)
        for name, source in files.items():
            (self.work / "tests" / name).write_text(source, encoding="utf-8")

    def apply_mutant(self, rel_path: str, new_source: str) -> None:
        path = self.work / "app" / _checked_rel(rel_path)
        path.write_bytes(new_source.encode("utf-8"))

    def restore(self, rel_path: str) -> None:
        rel = _checked_rel(rel_path)
        shutil.copyfile(self.work / "pristine" / rel, self.work / "app" / rel)

    def _python(self, args: list[str]) -> None:
        subprocess.run([sys.executable, *args], cwd=self.work / "tests", env=self.env,
                       capture_output=True, stdin=subprocess.DEVNULL,
                       timeout=self.settings.sandbox_timeout_seconds)

    def _read_out(self, name: str) -> str | None:
        path = self.work / "out" / name
        return path.read_text(encoding="utf-8", errors="replace") if path.exists() else None

    def _pytest(self, args: list[str], env: dict[str, str], timeout: int) -> tuple[int, str, bool]:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", *args], cwd=self.work / "tests",
                env={**self.env, **env}, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return 124, f"timed out after {timeout}s", True
        return proc.returncode, proc.stdout + proc.stderr, False

    def stop(self) -> None:
        if self.work:
            shutil.rmtree(self.work, ignore_errors=True)
            self.work = None


def _docker(*args: str, stdin: bytes | None = None,
            timeout: int = 60) -> subprocess.CompletedProcess[bytes]:
    # stdin is never inherited: under the MCP server it is the protocol pipe, and a child
    # holding it can hang on Windows
    source = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run(["docker", *args], capture_output=True, timeout=timeout, **source)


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

    def _reset(self, files: dict[str, str]) -> None:  # names are validated by run_tests
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for name, source in files.items():
                data = source.encode("utf-8")
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(data), 0o644
                tar.addfile(info, io.BytesIO(data))
        self._checked("exec", "-i", self.name, "sh", "-c",  # one exec for the whole batch
                      "rm -rf /work/tests /work/out && mkdir -p /work/tests /work/out "
                      "&& tar -xf - -C /work/tests", stdin=buffer.getvalue())

    def apply_mutant(self, rel_path: str, new_source: str) -> None:
        path = shlex.quote(f"/work/app/{_checked_rel(rel_path)}")
        self._checked("exec", "-i", self.name, "sh", "-c", f"cat > {path}",
                      stdin=new_source.encode("utf-8"))

    def restore(self, rel_path: str) -> None:
        rel = _checked_rel(rel_path)
        self._checked("exec", self.name, "cp", f"/work/pristine/{rel}", f"/work/app/{rel}")

    def _python(self, args: list[str]) -> None:
        _docker("exec", "-w", "/work/tests", self.name, "python", *args,
                timeout=self.settings.sandbox_timeout_seconds)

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
        self._slots = 0  # runners started or starting
        self._lock = threading.Lock()

    def acquire(self) -> SandboxRunner:
        while True:
            try:
                return self._idle.get_nowait()
            except queue.Empty:
                pass
            with self._lock:
                start = self._slots < self.size
                self._slots += start
            if start:  # outside the lock, so several containers start at once
                return self._start()
            try:
                return self._idle.get(timeout=1)
            except queue.Empty:
                continue  # a start may have failed and freed its slot

    def _start(self) -> SandboxRunner:
        try:
            runner = make_runner(self.backend, settings=self.settings, run_id=self.run_id)
            runner.start(self.snapshot_dir, self.support_files, self.extra_env)
        except BaseException:
            with self._lock:
                self._slots -= 1
            raise
        with self._lock:
            self._all.append(runner)
        return runner

    def release(self, runner: SandboxRunner) -> None:
        self._idle.put(runner)

    def discard(self, runner: SandboxRunner) -> None:
        """Stop a runner whose app copy may be changed (a failed mutant restore) and free its
        slot, so the next acquire starts a clean one instead of reusing it."""
        with self._lock:
            if runner in self._all:
                self._all.remove(runner)
                self._slots -= 1
        try:
            runner.stop()
        except Exception as exc:  # noqa: BLE001 - a broken runner may not stop cleanly
            logger.warning("sandbox.discard_failed", error=str(exc)[:200])

    def close(self) -> None:
        with self._lock:
            runners, self._all, self._slots = self._all, [], 0
            self._idle = queue.Queue()
        for runner in runners:
            runner.stop()


_POOLS: dict[tuple[str, str], SandboxPool] = {}
_POOLS_LOCK = threading.Lock()


def get_pool(run_id: str, settings: Settings | None = None, snapshot_dir: Path | None = None,
             support_files: dict[str, str] | None = None,
             extra_env: dict[str, str] | None = None, name: str = "") -> SandboxPool:
    """The run's pool; the first caller that passes the settings creates it (thread-safe).
    A run over two app copies (base and head) names one pool for each."""
    with _POOLS_LOCK:
        if (run_id, name) not in _POOLS:
            if settings is None or snapshot_dir is None or support_files is None:
                raise KeyError(f"no sandbox pool for run {run_id}")
            _POOLS[run_id, name] = SandboxPool(run_id, settings, snapshot_dir, support_files,
                                               extra_env)
        return _POOLS[run_id, name]


def close_pool(run_id: str) -> None:
    """Close every pool of the run."""
    with _POOLS_LOCK:
        pools = [_POOLS.pop(key) for key in list(_POOLS) if key[0] == run_id]
    for pool in pools:
        pool.close()
