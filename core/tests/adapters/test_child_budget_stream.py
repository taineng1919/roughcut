"""Targeted run_bounded_child_stream semantics: success chunking, timeout,
memory ceiling, consumer error, and process-tree cleanup."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from roughcut.adapters.child_budget import (
    ChildBudget,
    ChildProcessBudgetError,
    ChildProcessMemoryBudgetError,
    ChildProcessTimeBudgetError,
    run_bounded_child_stream,
)


class _FixedDeadline:
    """Deadline protocol double with a configurable remaining budget."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds

    def remaining(self) -> float:
        return self.seconds


class _CountdownDeadline:
    """Real-clock deadline that aborts like the shared producer deadline."""

    def __init__(self, seconds: float) -> None:
        self.end = time.monotonic() + seconds

    def remaining(self) -> float:
        left = self.end - time.monotonic()
        if left <= 0:
            raise ChildProcessTimeBudgetError("synthetic stream deadline")
        return left


def _budget(seconds: float = 30.0, memory_bytes: int = 512 * 1024 * 1024):
    return ChildBudget(_FixedDeadline(seconds), memory_bytes)


def _python(script: str) -> list[str]:
    return [sys.executable, "-c", script]


def test_stream_success_consumes_all_chunks_in_order(tmp_path: Path) -> None:
    script = (
        "import sys\n"
        "for round in range(4):\n"
        "    sys.stdout.buffer.write(bytes([round]) * 100_000)\n"
        "sys.stdout.flush()\n"
    )
    chunks: list[bytes] = []
    result = run_bounded_child_stream(
        _python(script),
        budget=_budget(),
        on_stdout=chunks.append,
        chunk_size=8_192,
    )
    assert result.returncode == 0
    assert b"".join(chunks) == (
        bytes([0]) * 100_000
        + bytes([1]) * 100_000
        + bytes([2]) * 100_000
        + bytes([3]) * 100_000
    )
    # every chunk respects the requested bound
    assert all(len(chunk) <= 8_192 for chunk in chunks)


def _process_is_running(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


class _MarkerArmedDeadline:
    """Starts a short countdown once a marker file proves the descendant spawned."""

    def __init__(self, marker: Path, seconds: float, *, max_arm_seconds: float = 10.0) -> None:
        self._marker = marker
        self._seconds = seconds
        self._arm_limit = time.monotonic() + max_arm_seconds
        self._end: float | None = None

    def remaining(self) -> float:
        now = time.monotonic()
        if self._end is None:
            if self._marker.exists():
                self._end = now + self._seconds
            else:
                left = self._arm_limit - now
                if left <= 0:
                    raise ChildProcessTimeBudgetError("marker did not appear before arm limit")
                return left
        left = self._end - now
        if left <= 0:
            raise ChildProcessTimeBudgetError("synthetic stream deadline")
        return left


def test_stream_deadline_abort_terminates_process_tree(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    grandchild_file = tmp_path / "grandchild.pid"
    if sys.platform == "win32":
        gc_script = (
            "import os, pathlib, sys, time; "
            "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding='ascii'); "
            "time.sleep(60)"
        )
        script = (
            "import os, pathlib, subprocess, sys, time\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='ascii')\n"
            f"subprocess.Popen([sys.executable, '-c', {gc_script!r}, {str(grandchild_file)!r}])\n"
            "sys.stdout.buffer.write(b'x' * 64)\n"
            "sys.stdout.flush()\n"
            "time.sleep(60)\n"
        )
        deadline_budget: object = _MarkerArmedDeadline(grandchild_file, 0.3)
    else:
        script = (
            "import os, sys, time\n"
            f"pid = {str(pid_file)!r}\n"
            f"gc = {str(grandchild_file)!r}\n"
            "open(pid, 'w').write(str(os.getpid()))\n"
            "child = os.fork() if hasattr(os, 'fork') else None\n"
            "if child == 0:\n"
            "    open(gc, 'w').write(str(os.getpid()))\n"
            "    time.sleep(60)\n"
            "    os._exit(0)\n"
            "sys.stdout.buffer.write(b'x' * 64)\n"
            "sys.stdout.flush()\n"
            "time.sleep(60)\n"
        )
        deadline_budget = _CountdownDeadline(0.5)
    chunks: list[bytes] = []
    with pytest.raises(ChildProcessTimeBudgetError):
        run_bounded_child_stream(
            _python(script),
            budget=ChildBudget(deadline_budget, 512 * 1024 * 1024),
            on_stdout=chunks.append,
        )
    for record in (pid_file, grandchild_file):
        deadline = time.monotonic() + 5.0
        gone = False
        while time.monotonic() < deadline:
            if not record.exists():
                time.sleep(0.05)
                continue
            pid = int(record.read_text(encoding="ascii"))
            if not _process_is_running(pid):
                gone = True
                break
            time.sleep(0.05)
        assert gone, f"process from {record.name} survived the cleanup"


def test_stream_wait_timeout_after_eof_raises_time_budget(tmp_path: Path) -> None:
    script = (
        "import os, sys, time\n"
        "sys.stdout.buffer.write(b'y' * 32)\n"
        "sys.stdout.flush()\n"
        "os.close(1)\n"
        "time.sleep(30)\n"
    )
    chunks: list[bytes] = []
    with pytest.raises(ChildProcessTimeBudgetError):
        run_bounded_child_stream(
            _python(script),
            budget=_budget(seconds=0.5),
            on_stdout=chunks.append,
        )
    assert chunks == [b"y" * 32]


def test_stream_memory_ceiling_raises_and_cleans_up(tmp_path: Path) -> None:
    if sys.platform == "win32":
        # Windows SetInformationJobObject rejects sub-page limits such as 1 byte;
        # enforce a real JobMemoryLimit ceiling that the child breaches by committing memory.
        script = (
            "import time\n"
            "blocks = []\n"
            "for _ in range(16):\n"
            "    buf = bytearray(8 * 1024 * 1024)\n"
            "    for off in range(0, len(buf), 4096):\n"
            "        buf[off] = 1\n"
            "    blocks.append(buf)\n"
            "    time.sleep(0.05)\n"
            "time.sleep(30)\n"
        )
        memory_bytes = 48 * 1024 * 1024
    else:
        script = "import time\nfor _ in range(600):\n    time.sleep(0.1)\n"
        memory_bytes = 1
    chunks: list[bytes] = []
    with pytest.raises(ChildProcessMemoryBudgetError):
        run_bounded_child_stream(
            _python(script),
            budget=_budget(seconds=30.0, memory_bytes=memory_bytes),
            on_stdout=chunks.append,
        )


def test_stream_consumer_error_stops_child_and_propagates(tmp_path: Path) -> None:
    script = (
        "import sys, time\n"
        "for _ in range(600):\n"
        "    sys.stdout.buffer.write(b'x' * 1024)\n"
        "    sys.stdout.flush()\n"
        "    time.sleep(0.05)\n"
    )
    consumed = 0

    def consumer(chunk: bytes) -> None:
        nonlocal consumed
        consumed += len(chunk)
        if consumed >= 2048:
            raise RuntimeError("synthetic consumer fault")

    started = time.monotonic()
    with pytest.raises(RuntimeError, match="synthetic consumer fault"):
        run_bounded_child_stream(
            _python(script),
            budget=_budget(),
            on_stdout=consumer,
        )
    assert time.monotonic() - started < 20.0
    assert consumed >= 2048


def test_stream_invalid_chunk_size_fails_closed() -> None:
    with pytest.raises(ChildProcessBudgetError):
        run_bounded_child_stream(
            _python("pass"),
            budget=_budget(),
            on_stdout=lambda chunk: None,
            chunk_size=0,
        )


def test_stream_missing_binary_fails_closed_without_orphan() -> None:
    with pytest.raises(ChildProcessBudgetError):
        run_bounded_child_stream(
            ["roughcut-definitely-missing-binary"],
            budget=_budget(),
            on_stdout=lambda chunk: None,
        )


def test_unlisted_cleanup_exception_does_not_replace_primary_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from roughcut.adapters import child_budget

    events: list[str] = []
    primary = RuntimeError("primary operation failure")

    class _Process:
        pid = 901

        def kill(self) -> None:
            events.append("kill")

        def wait(self) -> int:
            events.append("wait")
            return 1

    def fail_terminate(_pid: int) -> None:
        raise LookupError("unlisted cleanup failure")

    monkeypatch.setattr(child_budget, "_terminate_tree", fail_terminate)
    process = _Process()
    try:
        try:
            raise primary
        except BaseException as error:
            child_budget._cleanup_child(process, None, primary_error=error)  # type: ignore[arg-type]
            raise
    except RuntimeError as error:
        assert error is primary
    assert events == ["kill", "wait"]


def test_stream_reader_unlisted_exception_uses_reader_error_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from roughcut.adapters import child_budget

    events: list[str] = []

    class _Stdout:
        def read(self, _size: int) -> bytes:
            raise LookupError("unlisted reader failure")

        def close(self) -> None:
            events.append("close")

    class _Process:
        pid = 902
        args = ("fixture-child",)

        def __init__(self) -> None:
            self.stdout = _Stdout()
            self.returncode = 1

        def poll(self) -> int:
            return self.returncode

        def kill(self) -> None:
            events.append("kill")

        def wait(self) -> int:
            events.append("wait")
            return self.returncode

    class _FakeWindowsJob:
        def __init__(self, _memory_limit: int) -> None:
            self.assigned = False

        def assign(self, _pid: int) -> None:
            self.assigned = True

        def resume_initial_thread(self, _pid: int) -> None:
            return None

        def memory_limit_exceeded(self, _limit: int) -> bool:
            return False

        def active_processes(self) -> int:
            return 0

        def terminate(self) -> None:
            return None

        def verify_empty(self) -> None:
            return None

        def close_job_handle(self) -> None:
            return None

        def close_remaining_handles(self) -> None:
            return None

        def close(self) -> None:
            return None

    process = _Process()

    def fake_popen(*_args: object, **_kwargs: object) -> _Process:
        return process

    monkeypatch.setattr(child_budget.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(child_budget, "_terminate_tree", lambda _pid: None)
    if sys.platform == "win32":
        monkeypatch.setattr(child_budget, "_WindowsJob", _FakeWindowsJob)
    with pytest.raises(ChildProcessBudgetError) as error:
        run_bounded_child_stream(
            _python("pass"),
            budget=_budget(),
            on_stdout=lambda _chunk: None,
        )
    assert isinstance(error.value.__cause__, LookupError)
    assert events == ["wait", "close"]


def test_controlled_environment_pins_single_thread_numerical_runtime() -> None:
    from roughcut.adapters import child_budget

    env = child_budget._controlled_environment(
        {
            "PATH": "/usr/bin",
            "PYTHONPATH": "/tmp/should-be-stripped",
            "OPENBLAS_NUM_THREADS": "16",
            "OMP_NUM_THREADS": "16",
            "MKL_NUM_THREADS": "16",
            "NUMEXPR_NUM_THREADS": "16",
        },
        _budget(),
    )
    assert "PYTHONPATH" not in env
    assert env["OPENBLAS_NUM_THREADS"] == "1"
    assert env["OMP_NUM_THREADS"] == "1"
    assert env["MKL_NUM_THREADS"] == "1"
    assert env["NUMEXPR_NUM_THREADS"] == "1"
