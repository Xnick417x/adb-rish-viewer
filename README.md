# adb-rish-viewer

Privacy-scoped Android UI viewer, live spectator, and automated test driver that runs over **Shizuku (`rish`)** on-device in Termux or over **ADB (`adb`)** from a computer — no root required.

Built for Android app developers and AI coding agents (Claude Code, Gemini CLI, Antigravity, Codex, etc.) who want to inspect UI hierarchies, watch live bug reproductions, or run automated UI tests on a real phone **without exposing messages, notifications, banking apps, or passwords**.

## The Three Modes

| Mode | Purpose | Scope | Can tap / type / restart? | Security guardrails |
|---|---|---|---|---|
| **Targeted Testing** (`targeted`) | Automated UI tests & agent-driven testing | One configured package | Yes | Phone-side focus gate (unknown refuses), 5-min test claim & work-in-progress guard, package-only XML filter, password redaction, UID-scoped crash-safe `logcat` |
| **Spectator** (`spectator`) | Live read-only debugging while *you* use your app | One configured package | **No (100% read-only)** | All input/control commands disabled; pauses automatically whenever you leave the target app; streams screen diffs + app `logcat` |
| **Free Roam** (`free-roam`) | Unrestricted full-device flows (pickers, Share sheets, cross-app tests) | Entire device | Yes | Disabled by default; requires explicit `--i-understand-the-risks` opt-in + warning banner; still masks password fields unless overridden |

---

## Security & Privacy Model (`targeted` and `spectator`)

1. **Phone-side filtering before data leaves the device:** Every UI capture runs `uiautomator dump` in `/data/local/tmp`, filters strictly to `package="<your.app>"` inside the Android shell, and deletes the XML file immediately. Text from messages, notifications, or any other app never crosses stdout or enters an AI agent's context.
2. **Pre- and post-capture focus gate on every read, tap, and screenshot:** Before reading the screen, taking a screenshot, or sending any tap/swipe/text, the tool verifies on the phone that `mCurrentFocus=Window` belongs to your configured target package (or its own popup menu). Screenshots re-verify focus immediately *after* `screencap -p` and delete the remote temp PNG before transfer if focus changed mid-capture — guaranteeing zero private screenshot retention.
3. **Fast persistent named-pipe `rish` session (~0.09–0.12 s per separate CLI call):** `rish` does **not** need a pseudo-terminal (`pty`) to stay open — it only needs an input that never reaches EOF. `FifoShell` opens a named pipe (`shell.fifo`) read+write (`exec 7<>"$1"`) with no echo, no prompt, and no `\r\n` noise, so separate CLI invocations reuse one background `rish` process (stopped cleanly by `home` or automatically after 30 minutes). Screenshots on `rish` write directly to shared storage (`.arv`), re-verify focus, and move with zero base64 overhead; every temp file is unlinked immediately.
4. **Password field redaction:** Accessibility nodes marked `password="true"` are replaced with `[REDACTED]` even inside your own target app.
5. **UID-scoped crash-safe logs:** `logcat` filters by your target app's Android UID (`logcat --uid=<uid>`) and trims with `tail -n` *after* level filtering, so crash traces still appear even after the app process dies.
6. **Strict read-only Spectator & test-claim ownership:** `SpectatorObserver` exposes zero input or app-control commands. `TargetedDriver` refuses unknown focus, checks for open sub-activities or running foreground services before taking over, and tracks a 5-minute test claim file so `start`, `kill`, and `home` never interrupt a user-opened session.

---

## Safety Warning: Free Roam Mode

> **WARNING — READ BEFORE USING `free-roam`:**
>
> **Free Roam** disables package isolation and focus checks. It can read text from **any** app currently on screen (including private messages, emails, 2FA/OTP codes, banking apps, notifications, and settings) and send taps or keystrokes anywhere on the phone.
>
> - **Never** run `free-roam` unattended with an AI agent on your personal phone.
> - Use a dedicated test device or emulator whenever possible.
> - `free-roam` is **off by default** and refuses to run unless you explicitly pass `--i-understand-the-risks` (or type `I ACCEPT FREE ROAM` in an interactive terminal, or set `ARV_FREE_ROAM_ACK=1`).
> - Password fields (`password="true"`) remain redacted as `[REDACTED]` unless you also pass `--show-passwords`.

---

## Requirements & Setup

- **Python 3.10+** (standard library only — zero pip packages to install)
- **One of two Android shell backends (auto-detected):**
  - **On-device (`rish`):** Install [Shizuku](https://shizuku.rikka.app/), enable Wireless Debugging, start Shizuku, and export `rish` into Termux (`PATH`).
  - **Desktop (`adb`):** Install Android Platform Tools (`adb`), enable USB Debugging or Wireless Debugging, and connect your phone (`adb devices`).

### Install

```sh
git clone https://github.com/Xnick417x/adb-rish-viewer.git
cd adb-rish-viewer
chmod +x adb-rish-viewer
```

Optional: symlink into your `PATH`:

```sh
ln -s "$PWD/adb-rish-viewer" ~/.local/bin/adb-rish-viewer
```

---

## Quick Start

### 1. Configure your target package

Type your app's package name interactively, pass it directly, or list installed third-party apps:

```sh
# Set default target package
./adb-rish-viewer config --pkg com.example.myapp

# Or enter it interactively
./adb-rish-viewer config

# List installed third-party packages on the device
./adb-rish-viewer config --list-apps

# Check active backend (rish/adb) and whether target is in front
./adb-rish-viewer status
```

You can override the package or backend on any command with `--pkg <package>`, `--backend rish|adb`, `--serial <adb-serial>`, or `ARV_PACKAGE=<package>`. Add `--json` to any command for machine-readable output.

---

### 2. Targeted Testing (`targeted`)

Automated testing strictly locked to your target package:

```sh
# Launch your app (refuses if you are using another app)
./adb-rish-viewer targeted start

# Read all visible text + tap coordinates inside your app
./adb-rish-viewer targeted see
./adb-rish-viewer --json targeted see

# Tap a button by label (waits up to 10s by default)
./adb-rish-viewer targeted tap "Settings"
./adb-rish-viewer targeted tap "Extract" --wait 15

# Tap exact coordinates, type text, scroll, press Back
./adb-rish-viewer targeted tapat 540 1200
./adb-rish-viewer targeted type "hello"
./adb-rish-viewer targeted up
./adb-rish-viewer targeted down
./adb-rish-viewer targeted back

# Capture a screenshot or app-only logcat (warnings/errors by default)
./adb-rish-viewer targeted shot screen.png
./adb-rish-viewer targeted logs --level E --lines 50

# Stop the app (and return to Termux when running on rish)
./adb-rish-viewer targeted kill
./adb-rish-viewer targeted home
```

---

### 3. Spectator Mode (`spectator`)

Use your app yourself while an AI agent (or terminal) watches live for UI transitions, wrong text, or crashes — **strictly read-only**:

```sh
# Live watch: prints Activity/screen diffs + real-time app logcat errors
./adb-rish-viewer spectator watch

# Save a structured JSONL timeline for an AI agent to analyze after you reproduce a bug
./adb-rish-viewer spectator watch --log bug-repro.jsonl --level W

# JSON stream on stdout (great for piping or live agent reading)
./adb-rish-viewer --json spectator watch --interval 1.5 --duration 60

# One-shot read-only snapshot, screenshot, or logs
./adb-rish-viewer spectator see
./adb-rish-viewer spectator shot bug.png
./adb-rish-viewer spectator logs --level E
```

Notes on Spectator timing:
- Window focus and Activity changes are polled every `~0.35s`, and UID-scoped `logcat --uid` streams errors/warnings as they happen (even across crashes).
- Full UI text snapshots use Android's `uiautomator dump`, which takes `~1.5–2.5s` per capture; Spectator only emits events when the screen or Activity actually changes.
- Whenever you switch away from your target app (for example to answer a text), Spectator prints `paused: target '<pkg>' not in front` and stops reading until you return.

---

### 4. Free Roam Mode (`free-roam`)

For testing system pickers, permission dialogs, "Open with" / Share sheets, or cross-app flows when you explicitly accept full-device access:

```sh
# Read whatever app is currently on screen
./adb-rish-viewer free-roam --i-understand-the-risks see

# Check currently focused package/activity
./adb-rish-viewer free-roam --i-understand-the-risks status

# Interact with any foreground screen
./adb-rish-viewer free-roam --i-understand-the-risks tap "Allow"
./adb-rish-viewer free-roam --i-understand-the-risks back
./adb-rish-viewer free-roam --i-understand-the-risks start com.example.myapp
./adb-rish-viewer free-roam --i-understand-the-risks shot full-screen.png
./adb-rish-viewer free-roam --i-understand-the-risks logs --level E
```

---

## Using with AI Agents & Persistent Python Suites

See [SKILL.md](SKILL.md) for a drop-in Agent Skill file compatible with Claude Code, Antigravity, and other Agent Skills tools. It instructs the agent to:
- Default to `spectator` (read-only) when watching the user reproduce a bug.
- Use `targeted` (scoped to one package) for automated UI testing after asking permission to take over the phone.
- Never enable `free-roam` without explicit user permission for that task.

For fast multi-step test suites (or separate CLI invocations reusing the same background `FifoShell` session at ~0.09–0.12 s/cmd), import `DeviceShell` and `TargetedDriver` directly:

```python
from pathlib import Path
from adb_rish_viewer.modes import TargetedDriver
from adb_rish_viewer.shell import DeviceShell

with DeviceShell(backend="rish") as sh:
    drv = TargetedDriver(sh, "com.example.myapp")
    drv.start()
    els = drv.see()
    drv.tap("Settings")
    drv.screenshot(Path("/tmp/settings.png"))
    drv.home()
```

---

## Running Unit Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

---

## License

Licensed under the **GNU General Public License v3.0 only (`GPL-3.0-only`)**. See [LICENSE](LICENSE).
