import os
import shutil
import subprocess
import threading
import uuid


class ShellError(RuntimeError):
    pass


class DeviceShell:
    def __init__(self, backend: str = "auto", serial: str | None = None, timeout: float = 15.0):
        self.serial = serial
        self.timeout = timeout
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
                ["rish"],
                input="id\nexit\n",
                capture_output=True,
                text=True,
                timeout=4,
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

    def _ensure_open(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._proc = subprocess.Popen(
            self._spawn_cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

    def run(self, command: str, timeout: float | None = None) -> str:
        wait_s = timeout if timeout is not None else self.timeout
        with self._lock:
            self._ensure_open()
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            sentinel = f"__ARV_{uuid.uuid4().hex}__"
            payload = f"( {command}\n) </dev/null 2>&1\necho {sentinel}\n"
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
                        if s == sentinel:
                            done.set()
                            return
                        lines.append(s)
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
            return "\n".join(lines)

    def close(self) -> None:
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

    def __enter__(self) -> "DeviceShell":
        return self

    def __exit__(self, *args) -> None:
        self.close()


def default_config_path() -> str:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = xdg if xdg else os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "adb-rish-viewer", "config.json")
