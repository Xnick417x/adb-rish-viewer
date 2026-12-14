---
name: adb-rish-viewer
description: Inspect, watch, or run automated UI tests on an Android app over Shizuku (rish) or ADB using adb-rish-viewer. Use Spectator mode to watch the user reproduce bugs read-only, Targeted Testing mode to drive one app safely, and never use Free Roam without explicit user consent.
---

# adb-rish-viewer Agent Skill

Use `adb-rish-viewer` to debug or test an Android app on a real phone (over Termux `rish` or desktop `adb`) without reading other apps, messages, or passwords.

## Choose the right mode

1. **Spectator (`spectator`) — default for bug hunting:**
   - Strictly read-only. Use when the user is tapping through their app to reproduce a bug.
   - Run `adb-rish-viewer spectator watch --log session.jsonl` (or `--json spectator watch --duration 30`) and inspect screen diffs + PID-scoped `logcat` errors.
2. **Targeted Testing (`targeted`) — automated tests on one app:**
   - Ask the user before starting a test that takes over the phone screen.
   - Always configure or pass `--pkg <package>`.
   - Use `start`, `see --json`, `tap "<text>"`, `type`, `back`, `up`, `down`, `shot`, `logs`, and finish with `home`.
3. **Free Roam (`free-roam`) — NEVER use unasked:**
   - Reads and taps ANY app on the phone. Only pass `--i-understand-the-risks` when the user explicitly requests cross-app / system-picker / full-device access for that specific task.

## Commands

```sh
adb-rish-viewer config --pkg com.example.app
adb-rish-viewer --json status

# Spectator (read-only)
adb-rish-viewer --json spectator see
adb-rish-viewer --json spectator watch --duration 30 --log repro.jsonl
adb-rish-viewer spectator logs --level E

# Targeted Testing (one app only)
adb-rish-viewer targeted start
adb-rish-viewer --json targeted see
adb-rish-viewer targeted tap "Settings"
adb-rish-viewer targeted back
adb-rish-viewer targeted logs --level W
adb-rish-viewer targeted home
```

## Rules

- Never switch to `free-roam` to bypass a `Target app is not in front` guard; wait for the user or ask first.
- Never pass `--show-passwords`.
- Always call `targeted home` (or `kill`) when finished with a Targeted Testing run so the phone returns cleanly to the user.
