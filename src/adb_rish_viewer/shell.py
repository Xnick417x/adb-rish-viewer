import base64
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .fifo_shell import FifoShell, ShellError


class DeviceShell:
    """Persistent shell transport over Shizuku (`rish` via FifoShell) or `adb`.

    For `rish`, delegates to `FifoShell` so a single background `rish` session
    outlives each CLI invocation (~0.08-0.11s per separate command). For `adb`,
    uses a persistent `adb shell` pipe with strict sentinel framing.
    """

    def __init__(self, backend: str = "auto", serial: str | None = None, timeout: float = 15.0):
        self.serial = serial
        self.timeout = timeout
        self._fifo = FifoShell()
        self.shared_dir: Path = self._fifo.shared
        self.backend = self._resolve_backend(backend)
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def _resolve_backend(self, backend: str) -> str:
        if backend in ("rish", "adb"):
            if not shutil.which(backend):
                raise ShellError(f"Backend '{backend}' not found on PATH")
            return backend
        if backend != "auto":
            raise ShellError(f"Unknown backend: {backend!r} (use auto, rish, or adb)")
        if shutil.which("rish"):
            # Skip `rish -c id` probe when the persistent FIFO shell is already open.
            if self._fifo.is_alive() or self._probe_rish():
                return "rish"
        if shutil.which("adb") and self._probe_adb():
            return "adb"
        raise ShellError(
            "No working Android shell backend found. Start Shizuku (rish) or connect a device via adb."
        )

    def _probe_rish(self) -> bool:
        try:
            out = self._fifo.run("id", timeout=5.0)
            return "uid=" in out
        except Exception:
            return False

    def _probe_adb(self) -> bool:
        cmd = ["adb"]
        if self.serial:
            cmd += ["-s", self.serial]
        cmd += ["shell", "id"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=4)
            return r.returncode == 0 and "uid=" in r.stdout
        except Exception:
            return False

    def _spawn_adb_cmd(self) -> list[str]:
        cmd = ["adb"]
        if self.serial:
            cmd += ["-s", self.serial]
        cmd.append("shell")
        return cmd

    def _ensure_adb_open(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._close_adb()
        self._proc = subprocess.Popen(
            self._spawn_adb_cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

    @staticmethod
    def _extract_framed_output(raw_text: str, begin_mark: str, end_mark: str) -> str:
        """Slice strictly between exact BEGIN and END sentinel lines; raise on missing markers."""
        normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
        lines = normalized.split("\n")
        start_idx = -1
        end_idx = -1
        for i, ln in enumerate(lines):
            s = ln.strip()
            if s == begin_mark:
                start_idx = i
            elif s == end_mark:
                end_idx = i
        if 0 <= start_idx < end_idx:
            return "\n".join(lines[start_idx + 1 : end_idx]).strip("\n")
        raise ShellError(f"Missing framing markers ({begin_mark}/{end_mark}) in shell output")

    def _run_pipe(self, command: str, wait_s: float) -> str:
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        tag = uuid.uuid4().hex[:12]
        b_mark = f"__ARVB_{tag}__"
        e_mark = f"__ARVE_{tag}__"
        b_lit = f'__ARVB_""{tag}__'
        e_lit = f'__ARVE_""{tag}__'
        payload = (
            f"printf '\\n%s\\n' {b_lit}\n( {command}\n) </dev/null 2>&1\nprintf '\\n%s\\n' {e_lit}\n"
        )
        try:
            self._proc.stdin.write(payload)
            self._proc.stdin.flush()
        except BrokenPipeError:
            self._close_adb()
            raise ShellError("Android shell closed unexpectedly")

        lines: list[str] = []
        done = threading.Event()
        err: list[Exception] = []

        def reader() -> None:
            try:
                assert self._proc is not None and self._proc.stdout is not None
                for line in self._proc.stdout:
                    s = line.rstrip("\r\n")
                    lines.append(s)
                    if s.strip() == e_mark:
                        done.set()
                        return
                done.set()
            except Exception as exc:
                err.append(exc)
                done.set()

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        if not done.wait(wait_s):
            self._close_adb()
            raise ShellError(f"Android shell timed out after {wait_s:.1f}s")
        if err:
            self._close_adb()
            raise ShellError(f"Shell read failed: {err[0]}")
        return self._extract_framed_output("\n".join(lines), b_mark, e_mark)

    def run(self, command: str, timeout: float | None = None) -> str:
        wait_s = timeout if timeout is not None else self.timeout
        if self.backend == "rish":
            return self._fifo.run(command, timeout=wait_s)
        with self._lock:
            self._ensure_adb_open()
            return self._run_pipe(command, wait_s)

    def pull_bytes(self, remote_path: str, timeout: float = 45.0) -> bytes:
        """Transfer remote file bytes cleanly (shared-storage copy on rish, base64 on adb)."""
        if self.backend == "rish":
            tmp = self.shared_dir / f".__PULL_{uuid.uuid4().hex}__.bin"
            try:
                self.run(f"cp {shlex.quote(remote_path)} {shlex.quote(str(tmp))}", timeout=timeout)
                return tmp.read_bytes()
            finally:
                tmp.unlink(missing_ok=True)
        raw = self.run(f"base64 {shlex.quote(remote_path)}", timeout=timeout)
        cleaned = re.sub(r"[^A-Za-z0-9+/=]", "", raw)
        return base64.b64decode(cleaned) if cleaned else b""

    def _close_adb(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write("exit\n")
                proc.stdin.flush()
                proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def close(self) -> None:
        """Close local adb pipe; keep persistent rish FifoShell alive between CLI calls."""
        self._close_adb()

    def stop(self) -> None:
        """Explicitly stop the background rish FifoShell (e.g. at the end of a test round)."""
        self._close_adb()
        if self.backend == "rish":
            self._fifo.stop()

    def __enter__(self) -> "DeviceShell":
        return self

    def __exit__(self, *args) -> None:
        self.close()


def default_config_path() -> str:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = xdg if xdg else os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "adb-rish-viewer", "config.json")
