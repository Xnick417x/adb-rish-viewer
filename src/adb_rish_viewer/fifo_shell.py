import fcntl
import os
import signal
import subprocess
import time
import uuid
from pathlib import Path


class ShellError(RuntimeError):
    pass


class FifoShell:
    """One rish shell that outlives this process, so every CLI call reuses it."""

    def __init__(self, state=None, shared="/storage/emulated/0/Download/.arv", life=1800):
        self.state = Path(state or Path.home() / ".cache/adb-rish-viewer")
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.fifo = self.state / "shell.fifo"
        self.pidfile = self.state / "shell.pid"
        # rish cannot write to Termux's home, so output goes through shared storage.
        self.shared = Path(shared)
        self.shared.mkdir(parents=True, exist_ok=True)
        self.life = life

    def is_alive(self) -> bool:
        return bool(self._pid() and self.fifo.is_fifo())

    def _pid(self):
        try:
            pid = int(self.pidfile.read_text())
            # The command line check stops a recycled pid from passing as our shell.
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
            return pid if str(self.fifo).encode() in cmdline else None
        except (OSError, ValueError):
            return None

    def _open(self):
        if self._pid() and self.fifo.is_fifo():
            return
        self.fifo.unlink(missing_ok=True)
        os.mkfifo(self.fifo, 0o600)
        # Opened read AND write, so the pipe never reaches EOF and rish stays up.
        script = 'exec 7<>"$1"; timeout "$2" rish <&7 >/dev/null 2>&1; rm -f "$1"'
        proc = subprocess.Popen(
            ["bash", "-c", script, "arv", str(self.fifo), str(self.life)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.pidfile.write_text(str(proc.pid))

    def _sweep(self):
        # A timed-out command can still finish late and write its file again.
        for old in self.shared.glob(".__END_*.txt"):
            old.unlink(missing_ok=True)

    def run(self, command, timeout=15.0):
        # The lock keeps two CLI calls from mixing their commands.
        with open(self.state / "shell.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._open()
            self._sweep()
            tag = f"__END_{uuid.uuid4().hex}__"
            out = self.shared / f".{tag}.txt"
            # am and input refuse a shared storage file as their output, hence the cat.
            line = (
                f"( {command}\n) 2>&1 </dev/null | cat > {out}; "
                f"{{ echo; echo {tag}; }} >> {out}\n"
            )
            try:
                # Nonblocking: fails at once if nobody holds the other end.
                fd = os.open(self.fifo, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                # bash may not have opened the pipe yet on a fresh start.
                time.sleep(0.3)
                fd = os.open(self.fifo, os.O_WRONLY | os.O_NONBLOCK)
            try:
                os.write(fd, line.encode())
            finally:
                os.close(fd)
            end = f"\n{tag}\n".encode()
            deadline = time.monotonic() + timeout
            try:
                while time.monotonic() < deadline:
                    try:
                        data = out.read_bytes()
                    except OSError:
                        data = b""
                    if data.endswith(end):
                        return data[: -len(end)].decode("utf-8", "replace")
                    time.sleep(0.02)
                # Never resend: the tap may have landed even if the answer did not.
                self._kill()
                raise ShellError(f"no answer after {timeout:.0f}s")
            finally:
                out.unlink(missing_ok=True)

    def _kill(self):
        pid = self._pid()
        if pid:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.fifo.unlink(missing_ok=True)
        self.pidfile.unlink(missing_ok=True)

    def stop(self):
        """Only at the very end of a test round, not after each command."""
        self._kill()
        self._sweep()


def app_logs(shell, pkg, lines=80, level="W"):
    listing = shell.run(f"pm list packages -U {pkg}")
    uid = next(
        (
            l.split("uid:")[1].split(",")[0].strip()
            for l in listing.splitlines()
            if l.startswith(f"package:{pkg} uid:")
        ),
        None,
    )
    if uid is None:
        raise ShellError(f"{pkg} is not installed")
    lvl = level if level in ("V", "D", "I", "W", "E", "F") else "W"
    out = shell.run(
        f"logcat -d -v time --uid={uid} '*:{lvl}' | "
        f"grep -v '^--------- ' | tail -n {int(lines)}"
    )
    return [l for l in out.splitlines() if l.strip() and not l.startswith("--------- ")]
