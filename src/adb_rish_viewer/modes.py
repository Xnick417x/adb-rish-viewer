import base64
import json
import re
import shlex
import shutil
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .fifo_shell import app_logs as _uid_app_logs
from .parser import (
    FocusState,
    UiElement,
    diff_elements,
    find_matching_element,
    parse_focus,
    parse_ui_nodes,
    validate_package,
    validate_type_text,
)
from .shell import DeviceShell

SAFE_RETURN_PKGS = ("com.termux",)
POPUP_PATTERN = "Pop-Up Window|PopupWindow:"
CLAIM_TTL_SECONDS = 300.0

FREE_ROAM_BANNER = (
    "WARNING: FREE ROAM MODE ENABLED (UNRESTRICTED DEVICE ACCESS)\n"
    "This mode can inspect and tap ANY app on the phone, including messages, 2FA codes, "
    "banking apps, and system settings. Use only on a test device or under direct supervision."
)


class ModeError(RuntimeError):
    pass


class GuardError(ModeError):
    pass


def _infront_shell_fn(pkg: str) -> str:
    return (
        "infront(){ "
        "w=$(dumpsys window | grep -E 'mCurrentFocus=Window|mFocusedApp=ActivityRecord'); "
        f"echo \"$w\" | grep 'mCurrentFocus=Window' | grep -q ' {pkg}/' && return 0; "
        f"echo \"$w\" | grep 'mCurrentFocus=Window' | grep -qE '{POPUP_PATTERN}' "
        f"&& echo \"$w\" | grep 'mFocusedApp=ActivityRecord' | grep -q ' {pkg}/'; "
        "}"
    )


def _read_app_logs(shell: DeviceShell, pkg: str, lines: int = 80, level: str = "W") -> list[str]:
    return _uid_app_logs(shell, pkg, lines=lines, level=level)


class SpectatorObserver:
    """Strictly read-only observer scoped to a single target package."""

    MODE = "spectator"

    def __init__(self, shell: DeviceShell, pkg: str, mask_passwords: bool = True):
        self.shell = shell
        self.pkg = validate_package(pkg)
        self.mask_passwords = mask_passwords

    def focus(self) -> FocusState | None:
        raw = self.shell.run(
            "dumpsys window | grep -E 'mCurrentFocus=Window|mFocusedApp=ActivityRecord'",
            timeout=6,
        )
        return parse_focus(raw, target_pkg=self.pkg)

    def is_target_in_front(self) -> bool:
        st = self.focus()
        return st is not None and st.package == self.pkg

    def see(self) -> list[UiElement]:
        # Filter XML strictly to target package on the phone before returning anything.
        fn = _infront_shell_fn(self.pkg)
        cmd = (
            f"{fn}; infront || {{ echo __ARV_AWAY__; exit; }}; "
            "f=/data/local/tmp/.arv-ui.xml; rm -f $f; "
            "uiautomator dump $f >/dev/null 2>&1; "
            f"sed 's/></>\\n</g' $f 2>/dev/null | grep -F 'package=\"{self.pkg}\"'; "
            "rm -f $f"
        )
        for attempt in range(5):
            raw = self.shell.run(cmd, timeout=15)
            if "__ARV_AWAY__" in raw.splitlines()[:2]:
                raise GuardError(f"Target app '{self.pkg}' is not in front; nothing read.")
            elements = parse_ui_nodes(raw, allowed_pkg=self.pkg, mask_passwords=self.mask_passwords)
            if elements:
                return elements
            if attempt < 4:
                time.sleep(0.2)
        raise ModeError(f"Could not read the screen for '{self.pkg}' after 5 attempts")

    def logs(self, lines: int = 80, level: str = "W") -> list[str]:
        return _read_app_logs(self.shell, self.pkg, lines=lines, level=level)

    def screenshot(self, output_path: Path) -> Path:
        fn = _infront_shell_fn(self.pkg)
        shared_dir = getattr(self.shell, "shared_dir", None)
        if self.shell.backend == "rish" and shared_dir is not None:
            tmp_png = Path(shared_dir) / f".__CAP_{uuid.uuid4().hex}__.png"
            # Verify focus BOTH before and after screencap; move directly with zero base64.
            cmd = (
                f"{fn}; f={shlex.quote(str(tmp_png))}; rm -f $f; "
                "infront || { echo __ARV_AWAY__; exit; }; "
                "screencap -p $f; "
                "infront || { rm -f $f; echo __ARV_AWAY__; exit; }; "
                "echo __ARV_OK__"
            )
            try:
                raw = self.shell.run(cmd, timeout=20)
                if "__ARV_AWAY__" in raw.splitlines()[:2]:
                    raise GuardError(f"Target app '{self.pkg}' is not in front; no screenshot taken.")
                if "__ARV_OK__" not in raw.splitlines() or not tmp_png.exists():
                    raise ModeError("Screenshot capture failed")
                head = tmp_png.read_bytes()[:8]
                if head != b"\x89PNG\r\n\x1a\n":
                    raise ModeError("Screenshot capture returned non-PNG data")
                output_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(tmp_png), str(output_path))
                return output_path
            finally:
                tmp_png.unlink(missing_ok=True)

        cmd = (
            f"{fn}; f=/data/local/tmp/.arv-cap.png; rm -f $f; "
            "infront || { echo __ARV_AWAY__; exit; }; "
            "screencap -p $f; "
            "infront || { rm -f $f; echo __ARV_AWAY__; exit; }; "
            "base64 $f; rm -f $f"
        )
        raw = self.shell.run(cmd, timeout=20)
        if "__ARV_AWAY__" in raw.splitlines()[:2]:
            raise GuardError(f"Target app '{self.pkg}' is not in front; no screenshot taken.")
        data = base64.b64decode(re.sub(r"[^A-Za-z0-9+/=]", "", raw))
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ModeError("Screenshot capture failed or returned non-PNG data")
        output_path.write_bytes(data)
        return output_path

    def watch(
        self,
        interval: float = 1.5,
        duration: float | None = None,
        log_file: Path | None = None,
        include_logs: bool = True,
        log_level: str = "W",
        as_json: bool = False,
        on_event=None,
    ) -> list[dict]:
        events: list[dict] = []
        prev_elements: list[UiElement] = []
        last_activity = ""
        last_log_line = ""
        last_dump_at = 0.0
        was_away = False
        start_time = time.monotonic()

        def emit(event: dict) -> None:
            events.append(event)
            if log_file is not None:
                with log_file.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(event, ensure_ascii=False) + "\n")
            if on_event is not None:
                on_event(event)
                return
            if as_json:
                print(json.dumps(event, ensure_ascii=False), flush=True)
            else:
                ts = event["ts"]
                kind = event["event"]
                if kind == "paused":
                    print(f"[{ts}] paused: {event['reason']}", flush=True)
                elif kind == "screen":
                    act = event.get("activity") or self.pkg
                    added = event.get("added") or []
                    removed = event.get("removed") or []
                    print(f"[{ts}] screen {act} (+{len(added)} / -{len(removed)})", flush=True)
                    for item in added[:12]:
                        print(f"  + {item}", flush=True)
                    for item in removed[:6]:
                        print(f"  - {item}", flush=True)
                elif kind == "log":
                    for line in event.get("lines", []):
                        print(f"[{ts}] log: {line}", flush=True)

        try:
            while True:
                now = time.monotonic()
                if duration is not None and (now - start_time) >= duration:
                    break
                st = self.focus()
                if st is None or st.package != self.pkg:
                    if not was_away:
                        emit(
                            {
                                "ts": time.strftime("%H:%M:%S"),
                                "event": "paused",
                                "reason": f"target '{self.pkg}' not in front",
                            }
                        )
                        was_away = True
                    time.sleep(0.4)
                    continue

                activity_changed = st.activity != last_activity
                if was_away or activity_changed or (now - last_dump_at) >= interval:
                    was_away = False
                    last_activity = st.activity
                    last_dump_at = now
                    try:
                        curr = self.see()
                    except (GuardError, ModeError):
                        continue
                    diff = diff_elements(prev_elements, curr)
                    if activity_changed or diff["changed"] or not prev_elements:
                        emit(
                            {
                                "ts": time.strftime("%H:%M:%S"),
                                "event": "screen",
                                "package": self.pkg,
                                "activity": st.activity,
                                "count": len(curr),
                                "added": diff["added"],
                                "removed": diff["removed"],
                                "elements": [e.to_dict() for e in curr],
                            }
                        )
                    prev_elements = curr

                if include_logs:
                    recent = self.logs(lines=30, level=log_level)
                    if recent:
                        if last_log_line in recent:
                            idx = len(recent) - 1 - recent[::-1].index(last_log_line)
                            fresh = recent[idx + 1 :]
                        else:
                            fresh = recent[-5:]
                        if fresh:
                            last_log_line = fresh[-1]
                            emit({"ts": time.strftime("%H:%M:%S"), "event": "log", "lines": fresh})

                time.sleep(0.35)
        except KeyboardInterrupt:
            pass
        return events


class TargetedDriver(SpectatorObserver):
    """Automated UI driver strictly scoped to a single target package."""

    MODE = "targeted"

    def __init__(self, shell: DeviceShell, pkg: str, mask_passwords: bool = True, state_dir: Path | None = None):
        super().__init__(shell, pkg, mask_passwords=mask_passwords)
        self._state_dir = Path(state_dir or Path.home() / ".cache/adb-rish-viewer")
        self._state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._claim_file = self._state_dir / f"claim_{self.pkg}.ts"

    def _has_valid_claim(self) -> bool:
        try:
            ts = float(self._claim_file.read_text().strip())
            return (time.time() - ts) < CLAIM_TTL_SECONDS
        except (OSError, ValueError):
            return False

    def _touch_claim(self) -> None:
        self._claim_file.write_text(f"{time.time():.3f}\n")

    def _clear_claim(self) -> None:
        self._claim_file.unlink(missing_ok=True)

    def _focus_with_retry(self, retries: int = 3) -> FocusState | None:
        for i in range(retries):
            st = self.focus()
            if st is not None:
                return st
            if i < retries - 1:
                time.sleep(0.15)
        return None

    def _can_take_focus(self) -> bool:
        st = self._focus_with_retry(3)
        # Unknown focus always refuses.
        if st is None:
            return False
        if st.package == self.pkg:
            return self._has_valid_claim()
        return any(st.package.startswith(prefix) for prefix in SAFE_RETURN_PKGS)

    def _has_work_in_progress(self, launcher_act: str) -> str | None:
        main_short = launcher_act.split("/")[-1].split(".")[-1]
        extra = self.shell.run(
            f"dumpsys activity activities | grep -E '(Hist|Run) .*ActivityRecord' "
            f"| grep ' {self.pkg}/' | grep -v {shlex.quote(main_short)} || true",
            timeout=6,
        ).strip()
        if extra:
            return f"extra activity open ({extra.splitlines()[0]})"
        fg_svc = self.shell.run(
            f"dumpsys activity services {self.pkg} | grep 'isForeground=true' || true",
            timeout=6,
        ).strip()
        if fg_svc:
            return "active foreground service running"
        return None

    def _do_if_in_front(self, action_cmd: str) -> None:
        fn = _infront_shell_fn(self.pkg)
        out = self.shell.run(f"{fn}; infront && {{ {action_cmd}; echo __ARV_DONE__; }}", timeout=10)
        if "__ARV_DONE__" not in out.splitlines():
            raise GuardError(f"Target app '{self.pkg}' is not in front; action blocked.")
        if self._has_valid_claim():
            self._touch_claim()

    def _resolve_launcher(self) -> str:
        out = self.shell.run(f"cmd package resolve-activity --brief {self.pkg}", timeout=8)
        for line in reversed(out.splitlines()):
            s = line.strip()
            if "/" in s and s.startswith(self.pkg):
                return s
        raise ModeError(f"Could not find launcher activity for '{self.pkg}'")

    def start(self, clear_task: bool = True) -> FocusState:
        st = self._focus_with_retry(3)
        if st is None:
            raise GuardError("Foreground app is unknown; refusing to steal focus.")
        has_claim = self._has_valid_claim()
        if st.package == self.pkg and not has_claim:
            raise GuardError(
                f"Target app '{self.pkg}' is already open without a test claim (user may be using it); refusing."
            )
        if st.package != self.pkg and not any(st.package.startswith(p) for p in SAFE_RETURN_PKGS):
            raise GuardError(f"Phone is in use by '{st.package}'; refusing to steal focus.")
        act = self._resolve_launcher()
        if not has_claim:
            wip = self._has_work_in_progress(act)
            if wip:
                raise GuardError(f"Refusing to launch '{self.pkg}': {wip}.")
        flag = "--activity-clear-task" if clear_task else ""
        self.shell.run(f"am start {flag} -a android.intent.action.MAIN -n {act}", timeout=10)
        self._touch_claim()
        # Poll every 0.1s up to 4s to confirm app came to front.
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            cur = self.focus()
            if cur is not None and cur.package == self.pkg:
                self._touch_claim()
                return cur
            time.sleep(0.1)
        raise ModeError(f"App '{self.pkg}' did not come to front within 4s")

    def run_sequence(self, shell_body: str, timeout: float = 15.0) -> str:
        """Run a timing-critical check-wait-tap sequence in a single shell command."""
        fn = _infront_shell_fn(self.pkg)
        out = self.shell.run(f"{fn}; {shell_body}", timeout=timeout)
        if self._has_valid_claim():
            self._touch_claim()
        return out

    def tap(self, query: str, wait_seconds: float = 10.0) -> UiElement:
        deadline = time.monotonic() + wait_seconds
        last_seen: list[UiElement] = []
        while True:
            last_seen = self.see()
            match = find_matching_element(last_seen, query)
            if match is not None:
                self.tapat(match.x, match.y)
                time.sleep(0.35)
                return match
            if time.monotonic() >= deadline:
                preview = ", ".join(e.text for e in last_seen[:12])
                raise ModeError(f"Text {query!r} not found within {wait_seconds:.0f}s. Seen: {preview}")
            time.sleep(0.3)

    def tapat(self, x: int, y: int) -> None:
        self._do_if_in_front(f"input tap {int(x)} {int(y)}")

    def type_text(self, text: str) -> None:
        clean = validate_type_text(text)
        escaped = clean.replace(" ", "%s")
        self._do_if_in_front(f"input text {shlex.quote(escaped)}")

    def back(self) -> None:
        self._do_if_in_front("input keyevent 4")
        time.sleep(0.35)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 250) -> None:
        self._do_if_in_front(f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(ms)}")
        time.sleep(0.35)

    def kill(self) -> None:
        if not self._has_valid_claim():
            raise GuardError(f"No active test claim for '{self.pkg}'; refusing to force-stop.")
        self.shell.run(f"am force-stop {self.pkg}", timeout=8)
        self._clear_claim()

    def home(self, return_pkg: str = "com.termux/.app.TermuxActivity") -> None:
        if not self._has_valid_claim():
            raise GuardError(f"No active test claim for '{self.pkg}'; refusing to stop/home.")
        was_in_front = self.is_target_in_front()
        if was_in_front and self.shell.backend == "rish":
            self.shell.run(f"am start -n {return_pkg}", timeout=8)
        self.shell.run(f"am force-stop {self.pkg}", timeout=8)
        self._clear_claim()
        self.shell.stop()


@dataclass
class FreeRoamDriver:
    """Unrestricted full-device driver. Requires explicit safety opt-in."""

    MODE = "free-roam"

    shell: DeviceShell
    acknowledged: bool
    mask_passwords: bool = True

    def __post_init__(self) -> None:
        if not self.acknowledged:
            raise GuardError(
                "Free Roam mode is unrestricted and disabled by default.\n"
                "Re-run with --i-understand-the-risks (or set ARV_FREE_ROAM_ACK=1) to proceed."
            )
        print(FREE_ROAM_BANNER, file=sys.stderr)

    def focus(self) -> FocusState | None:
        raw = self.shell.run(
            "dumpsys window | grep -E 'mCurrentFocus=Window|mFocusedApp=ActivityRecord'",
            timeout=6,
        )
        return parse_focus(raw, target_pkg=None)

    def see(self) -> list[UiElement]:
        cmd = (
            "f=/data/local/tmp/.arv-ui.xml; rm -f $f; "
            "uiautomator dump $f >/dev/null 2>&1; "
            "cat $f 2>/dev/null; rm -f $f"
        )
        for attempt in range(5):
            raw = self.shell.run(cmd, timeout=15)
            elements = parse_ui_nodes(raw, allowed_pkg=None, mask_passwords=self.mask_passwords)
            if elements:
                return elements
            if attempt < 4:
                time.sleep(0.2)
        raise ModeError("Could not read the screen after 5 attempts")

    def tap(self, query: str, wait_seconds: float = 10.0) -> UiElement:
        deadline = time.monotonic() + wait_seconds
        last_seen: list[UiElement] = []
        while True:
            last_seen = self.see()
            match = find_matching_element(last_seen, query)
            if match is not None:
                self.tapat(match.x, match.y)
                time.sleep(0.35)
                return match
            if time.monotonic() >= deadline:
                preview = ", ".join(e.text for e in last_seen[:12])
                raise ModeError(f"Text {query!r} not found within {wait_seconds:.0f}s. Seen: {preview}")
            time.sleep(0.3)

    def tapat(self, x: int, y: int) -> None:
        self.shell.run(f"input tap {int(x)} {int(y)}", timeout=8)

    def type_text(self, text: str) -> None:
        clean = validate_type_text(text)
        escaped = clean.replace(" ", "%s")
        self.shell.run(f"input text {shlex.quote(escaped)}", timeout=8)

    def back(self) -> None:
        self.shell.run("input keyevent 4", timeout=8)
        time.sleep(0.35)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 250) -> None:
        self.shell.run(f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(ms)}", timeout=8)
        time.sleep(0.35)

    def start(self, pkg: str) -> FocusState | None:
        clean = validate_package(pkg)
        out = self.shell.run(f"cmd package resolve-activity --brief {clean}", timeout=8)
        act = ""
        for line in reversed(out.splitlines()):
            s = line.strip()
            if "/" in s and s.startswith(clean):
                act = s
                break
        if not act:
            raise ModeError(f"Could not find launcher activity for '{clean}'")
        self.shell.run(f"am start -a android.intent.action.MAIN -n {act}", timeout=10)
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            cur = self.focus()
            if cur is not None and cur.package == clean:
                return cur
            time.sleep(0.1)
        return self.focus()

    def kill(self, pkg: str) -> None:
        clean = validate_package(pkg)
        self.shell.run(f"am force-stop {clean}", timeout=8)

    def screenshot(self, output_path: Path) -> Path:
        shared_dir = getattr(self.shell, "shared_dir", None)
        if self.shell.backend == "rish" and shared_dir is not None:
            tmp_png = Path(shared_dir) / f".__CAP_{uuid.uuid4().hex}__.png"
            try:
                self.shell.run(f"screencap -p {shlex.quote(str(tmp_png))}", timeout=20)
                if not tmp_png.exists() or tmp_png.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
                    raise ModeError("Screenshot capture failed or returned non-PNG data")
                output_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(tmp_png), str(output_path))
                return output_path
            finally:
                tmp_png.unlink(missing_ok=True)
        cmd = "f=/data/local/tmp/.arv-cap.png; rm -f $f; screencap -p $f && base64 $f; rm -f $f"
        raw = self.shell.run(cmd, timeout=20)
        data = base64.b64decode(re.sub(r"[^A-Za-z0-9+/=]", "", raw))
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ModeError("Screenshot capture failed or returned non-PNG data")
        output_path.write_bytes(data)
        return output_path

    def logs(self, pkg: str | None = None, lines: int = 80, level: str = "W") -> list[str]:
        if pkg:
            return _read_app_logs(self.shell, validate_package(pkg), lines=lines, level=level)
        lvl = level if level in ("V", "D", "I", "W", "E", "F") else "W"
        out = self.shell.run(
            f"logcat -d -v time '*:{lvl}' | grep -v '^--------- ' | tail -n {int(lines)}",
            timeout=8,
        )
        return [line for line in out.splitlines() if line.strip()]
