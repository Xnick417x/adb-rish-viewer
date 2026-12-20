import base64
import os
import re
import select
import shlex
import shutil
import subprocess
import threading
import time
import uuid

try:
    import pty
    import termios
except ImportError:  # pragma: no cover - non-POSIX fallback
    pty = None
    termios = None


class ShellError(RuntimeError):
    pass


class DeviceShell:
    """Persistent shell transport over Shizuku (`rish` via PTY) or `adb`.

    Uses a single persistent PTY-backed `rish` session (~40-55 ms/cmd) with
    disabled echo and split-literal BEGIN/END sentinel framing so prompts and
    echoed command lines never leak into returned output.
    """

    def __init__(self, backend: str = "auto", serial: str | None = None, timeout: float = 15.0):
        self.serial = serial
        self.timeout = timeout
        self.backend = self._resolve_backend(backend)
        self._proc: subprocess.Popen | None = None
        self._pty_master: int | None = None
        self._lock = threading.Lock()

    def _resolve_backend(self, backend: str) -> str:
        if backend in ("rish", "adb"):
            if not shutil.which(backend):
                raise ShellError(f"Backend '{backend}' not found on PATH")
            return backend
        if backend != "auto":
            raise ShellError(f"Unknown backend: {backend!r} (use auto, rish, or adb)")
        if shutil.which("rish") and self._probe_rish():
            return "rish"
        if shutil.which("adb") and self._probe_adb():
            return "adb"
        raise ShellError(
            "No working Android shell backend found. Start Shizuku (rish) or connect a device via adb."
        )

    def _probe_rish(self) -> bool:
        try:
            r = subprocess.run(
                ["rish", "-c", "id"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return r.returncode == 0 and "uid=" in r.stdout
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

    def _spawn_cmd(self) -> list[str]:
        if self.backend == "rish":
            return ["rish"]
        cmd = ["adb"]
        if self.serial:
            cmd += ["-s", self.serial]
        cmd.append("shell")
        return cmd

    def _use_pty(self) -> bool:
        return self.backend == "rish" and pty is not None and termios is not None

    def _drain_pty(self, wait_s: float = 0.2) -> None:
        if self._pty_master is None:
            return
        end = time.monotonic() + wait_s
        while time.monotonic() < end:
            r, _, _ = select.select([self._pty_master], [], [], 0.05)
            if not r:
                continue
            try:
                os.read(self._pty_master, 65536)
            except OSError:
                break

    def _ensure_open(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self.close()
        if self._use_pty():
            assert pty is not None and termios is not None
            master, slave = pty.openpty()
            try:
                attrs = termios.tcgetattr(slave)
                attrs[3] &= ~termios.ECHO
                termios.tcsetattr(slave, termios.TCSANOW, attrs)
                self._proc = subprocess.Popen(
                    self._spawn_cmd(),
                    stdin=slave,
                    stdout=slave,
                    stderr=slave,
                    close_fds=True,
                )
            except Exception:
                os.close(master)
                os.close(slave)
                raise
            os.close(slave)
            self._pty_master = master
            time.sleep(0.45)
            self._drain_pty(0.25)
            os.write(self._pty_master, b"stty -echo 2>/dev/null; PS1=''\n")
            time.sleep(0.2)
            self._drain_pty(0.2)
            return

        self._proc = subprocess.Popen(
            self._spawn_cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

    @staticmethod
    def _extract_framed_output(raw_text: str, begin_mark: str, end_mark: str) -> str:
        """Slice strictly between exact BEGIN and END sentinel lines."""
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
        return normalized.strip("\n")

    def _run_pty(self, command: str, wait_s: float) -> str:
        assert self._pty_master is not None
        tag = uuid.uuid4().hex[:12]
        b_mark = f"__ARVB_{tag}__"
        e_mark = f"__ARVE_{tag}__"
        # Split sentinel literals with "" so echoed shell lines never match the markers.
        b_lit = f'__ARVB_""{tag}__'
        e_lit = f'__ARVE_""{tag}__'
        payload = (
            f"printf '\\n%s\\n' {b_lit}; ( {command}\n) </dev/null 2>&1; printf '\\n%s\\n' {e_lit}\n"
        ).encode("utf-8")
        try:
            os.write(self._pty_master, payload)
        except OSError as exc:
            self.close()
            raise ShellError(f"Persistent rish PTY write failed: {exc}") from exc

        buf = bytearray()
        e_lf = f"\n{e_mark}\n".encode("utf-8")
        e_crlf = f"\r\n{e_mark}\r\n".encode("utf-8")
        deadline = time.monotonic() + wait_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.close()
                raise ShellError(f"Android shell timed out after {wait_s:.1f}s")
            r, _, _ = select.select([self._pty_master], [], [], min(0.08, remaining))
            if not r:
                continue
            try:
                chunk = os.read(self._pty_master, 65536)
            except OSError as exc:
                self.close()
                raise ShellError(f"Persistent rish PTY read failed: {exc}") from exc
            if not chunk:
                self.close()
                raise ShellError("Android shell closed unexpectedly")
            buf.extend(chunk)
            if e_lf in buf or e_crlf in buf:
                break

        raw_text = buf.decode("utf-8", errors="replace")
        return self._extract_framed_output(raw_text, b_mark, e_mark)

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
            self.close()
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
            self.close()
            raise ShellError(f"Android shell timed out after {wait_s:.1f}s")
        if err:
            self.close()
            raise ShellError(f"Shell read failed: {err[0]}")
        return self._extract_framed_output("\n".join(lines), b_mark, e_mark)

    def run(self, command: str, timeout: float | None = None) -> str:
        wait_s = timeout if timeout is not None else self.timeout
        with self._lock:
            self._ensure_open()
            if self._pty_master is not None:
                return self._run_pty(command, wait_s)
            return self._run_pipe(command, wait_s)

    def pull_bytes(self, remote_path: str, timeout: float = 45.0) -> bytes:
        """Binary-safe file transfer over PTY/pipe using base64."""
        raw = self.run(f"base64 {shlex.quote(remote_path)}", timeout=timeout)
        cleaned = re.sub(r"[^A-Za-z0-9+/=]", "", raw)
        return base64.b64decode(cleaned) if cleaned else b""

    def close(self) -> None:
        proc = self._proc
        master = self._pty_master
        self._proc = None
        self._pty_master = None
        if master is not None:
            try:
                if proc is not None and proc.poll() is None:
                    os.write(master, b"exit\n")
                    proc.wait(timeout=2)
            except Exception:
                if proc is not None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            try:
                os.close(master)
            except OSError:
                pass
            return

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

    def __enter__(self) -> "DeviceShell":
        return self

    def __exit__(self, *args) -> None:
        self.close()


def default_config_path() -> str:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = xdg if xdg else os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "adb-rish-viewer", "config.json")
