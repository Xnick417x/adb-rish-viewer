import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__
from .modes import FREE_ROAM_BANNER, FreeRoamDriver, GuardError, ModeError, SpectatorObserver, TargetedDriver
from .parser import validate_package
from .shell import DeviceShell, ShellError, default_config_path


def load_config(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _print_elements(elements, as_json: bool) -> None:
    if as_json:
        print(json.dumps([e.to_dict() for e in elements], ensure_ascii=False, indent=2))
        return
    for el in elements:
        print(f"{el.x:4d} {el.y:4d}  {el.text!r}")


def _resolve_pkg(args, cfg: dict) -> str:
    pkg = getattr(args, "pkg", None) or os.environ.get("ARV_PACKAGE") or cfg.get("package")
    if not pkg:
        raise ModeError(
            "No target package configured. Run `adb-rish-viewer config --pkg com.example.app` "
            "or pass `--pkg com.example.app`."
        )
    return validate_package(pkg)


def _check_free_roam_ack(args) -> bool:
    if getattr(args, "i_understand_the_risks", False):
        return True
    if os.environ.get("ARV_FREE_ROAM_ACK") == "1":
        return True
    if sys.stdin.isatty():
        print(FREE_ROAM_BANNER, file=sys.stderr)
        ans = input('Type "I ACCEPT FREE ROAM" to continue: ').strip()
        return ans == "I ACCEPT FREE ROAM"
    return False


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="adb-rish-viewer",
        description="Privacy-scoped Android UI viewer and test driver over Shizuku rish or ADB.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--backend", choices=("auto", "rish", "adb"), default=None, help="Shell transport")
    p.add_argument("--serial", default=None, help="ADB device serial")
    p.add_argument("--pkg", default=None, help="Target Android package name")
    p.add_argument("--config", default=default_config_path(), help="Config JSON path")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    sub = p.add_subparsers(dest="command", required=True)

    # Config command
    c = sub.add_parser("config", help="View or set default target package and backend")
    c.add_argument("--pkg", dest="set_pkg", help="Set default target package name")
    c.add_argument("--backend", dest="set_backend", choices=("auto", "rish", "adb"), help="Set default backend")
    c.add_argument("--list-apps", action="store_true", help="List installed third-party packages")

    # Status command
    sub.add_parser("status", help="Check active backend, configured package, and focus")

    # Targeted Testing mode
    t = sub.add_parser("targeted", help="Automated testing strictly scoped to one target package")
    tsub = t.add_subparsers(dest="action", required=True)
    tsub.add_parser("start", help="Launch target app (only from Termux/launcher/target)")
    tsub.add_parser("see", help="Read UI elements from target app only")
    t_tap = tsub.add_parser("tap", help="Wait for and tap matching text inside target app")
    t_tap.add_argument("text")
    t_tap.add_argument("--wait", type=float, default=10.0)
    t_xy = tsub.add_parser("tapat", help="Tap coordinates inside target app")
    t_xy.add_argument("x", type=int)
    t_xy.add_argument("y", type=int)
    t_type = tsub.add_parser("type", help="Type safe text into focused field of target app")
    t_type.add_argument("text")
    tsub.add_parser("back", help="Send Back key to target app")
    tsub.add_parser("up", help="Scroll up inside target app")
    tsub.add_parser("down", help="Scroll down inside target app")
    t_shot = tsub.add_parser("shot", help="Save PNG screenshot of target app")
    t_shot.add_argument("output", type=Path)
    t_logs = tsub.add_parser("logs", help="Read PID-scoped logcat for target app")
    t_logs.add_argument("--lines", type=int, default=80)
    t_logs.add_argument("--level", choices=("V", "D", "I", "W", "E", "F"), default="W")
    tsub.add_parser("kill", help="Force-stop target app")
    tsub.add_parser("home", help="Force-stop target app and return to Termux (on rish)")

    # Spectator mode (strictly read-only!)
    s = sub.add_parser("spectator", help="Strictly read-only live observer for one target package")
    ssub = s.add_subparsers(dest="action", required=True)
    ssub.add_parser("see", help="Read current UI elements from target app (read-only)")
    s_watch = ssub.add_parser("watch", help="Watch screen diffs and app logs live while you use the app")
    s_watch.add_argument("--interval", type=float, default=1.5, help="UI poll interval in seconds")
    s_watch.add_argument("--duration", type=float, default=None, help="Optional max seconds to watch")
    s_watch.add_argument("--log", type=Path, default=None, help="Append JSONL timeline to file")
    s_watch.add_argument("--no-logs", action="store_true", help="Disable app logcat lines")
    s_watch.add_argument("--level", choices=("V", "D", "I", "W", "E", "F"), default="W")
    s_logs = ssub.add_parser("logs", help="Read PID-scoped logcat for target app")
    s_logs.add_argument("--lines", type=int, default=80)
    s_logs.add_argument("--level", choices=("V", "D", "I", "W", "E", "F"), default="W")
    s_shot = ssub.add_parser("shot", help="Save PNG screenshot of target app (read-only)")
    s_shot.add_argument("output", type=Path)

    # Free Roam mode (unrestricted, explicit opt-in)
    f = sub.add_parser("free-roam", help="UNRESTRICTED full-device mode (requires explicit opt-in)")
    f.add_argument(
        "--i-understand-the-risks",
        action="store_true",
        help="Required acknowledgement for unrestricted full-device access",
    )
    f.add_argument(
        "--show-passwords",
        action="store_true",
        help="Disable password field redaction (not recommended)",
    )
    fsub = f.add_subparsers(dest="action", required=True)
    fsub.add_parser("status", help="Show currently focused app/activity across the device")
    fsub.add_parser("see", help="Read UI elements from ANY foreground app")
    f_tap = fsub.add_parser("tap", help="Tap matching text on ANY foreground screen")
    f_tap.add_argument("text")
    f_tap.add_argument("--wait", type=float, default=10.0)
    f_xy = fsub.add_parser("tapat", help="Tap coordinates on ANY foreground screen")
    f_xy.add_argument("x", type=int)
    f_xy.add_argument("y", type=int)
    f_type = fsub.add_parser("type", help="Type safe text on ANY foreground screen")
    f_type.add_argument("text")
    fsub.add_parser("back", help="Send Back key")
    f_start = fsub.add_parser("start", help="Launch any package")
    f_start.add_argument("target_pkg")
    f_kill = fsub.add_parser("kill", help="Force-stop any package")
    f_kill.add_argument("target_pkg")
    f_shot = fsub.add_parser("shot", help="Save PNG screenshot of current screen")
    f_shot.add_argument("output", type=Path)
    f_logs = fsub.add_parser("logs", help="Read logcat (all or filtered by --pkg)")
    f_logs.add_argument("--lines", type=int, default=80)
    f_logs.add_argument("--level", choices=("V", "D", "I", "W", "E", "F"), default="W")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg_path = Path(args.config)
    cfg = load_config(cfg_path)
    backend = args.backend or cfg.get("backend") or "auto"

    try:
        if args.command == "config":
            if args.set_pkg:
                cfg["package"] = validate_package(args.set_pkg)
            if args.set_backend:
                cfg["backend"] = args.set_backend
            if args.set_pkg or args.set_backend:
                save_config(cfg_path, cfg)
            if args.list_apps:
                with DeviceShell(backend=backend, serial=args.serial) as sh:
                    out = sh.run("pm list packages -3 | sed 's/^package://' | sort", timeout=10)
                    pkgs = [line.strip() for line in out.splitlines() if line.strip()]
                if args.as_json:
                    print(json.dumps({"packages": pkgs}, indent=2))
                else:
                    for item in pkgs:
                        print(item)
                return 0
            if not args.set_pkg and not args.set_backend and sys.stdin.isatty():
                cur = cfg.get("package", "")
                prompt = f"Target package [{cur}]: " if cur else "Target package (e.g. com.example.app): "
                entered = input(prompt).strip()
                if entered:
                    cfg["package"] = validate_package(entered)
                    save_config(cfg_path, cfg)
            if args.as_json:
                print(json.dumps({"config_path": str(cfg_path), **cfg}, indent=2))
            else:
                print(f"Config:  {cfg_path}")
                print(f"Package: {cfg.get('package', '(not set)')}")
                print(f"Backend: {cfg.get('backend', 'auto')}")
            return 0

        with DeviceShell(backend=backend, serial=args.serial) as sh:
            if args.command == "status":
                pkg = args.pkg or os.environ.get("ARV_PACKAGE") or cfg.get("package")
                obs_focus = None
                in_front = False
                if pkg:
                    obs = SpectatorObserver(sh, pkg)
                    obs_focus = obs.focus()
                    in_front = obs_focus is not None and obs_focus.package == obs.pkg
                info = {
                    "backend": sh.backend,
                    "package": pkg,
                    "target_in_front": in_front,
                    "activity": obs_focus.activity if (in_front and obs_focus) else None,
                }
                if args.as_json:
                    print(json.dumps(info, indent=2))
                else:
                    print(f"Backend:         {info['backend']}")
                    print(f"Target package:  {info['package'] or '(not set)'}")
                    print(f"Target in front: {'yes' if info['target_in_front'] else 'no'}")
                    if info["activity"]:
                        print(f"Activity:        {info['activity']}")
                return 0

            if args.command == "targeted":
                drv = TargetedDriver(sh, _resolve_pkg(args, cfg))
                if args.action == "start":
                    st = drv.start()
                    out = {"started": drv.pkg, "activity": st.activity if st else ""}
                    print(json.dumps(out) if args.as_json else f"Started {drv.pkg}")
                elif args.action == "see":
                    _print_elements(drv.see(), args.as_json)
                elif args.action == "tap":
                    el = drv.tap(args.text, wait_seconds=args.wait)
                    print(json.dumps(el.to_dict()) if args.as_json else f"Tapped {el.text!r} at {el.x},{el.y}")
                elif args.action == "tapat":
                    drv.tapat(args.x, args.y)
                    print(json.dumps({"tapped": [args.x, args.y]}) if args.as_json else f"Tapped {args.x},{args.y}")
                elif args.action == "type":
                    drv.type_text(args.text)
                    print(json.dumps({"typed": True}) if args.as_json else "Typed text")
                elif args.action == "back":
                    drv.back()
                    print(json.dumps({"key": "BACK"}) if args.as_json else "Sent Back")
                elif args.action == "up":
                    drv.swipe(600, 1800, 600, 800, 250)
                    print(json.dumps({"swipe": "up"}) if args.as_json else "Scrolled up")
                elif args.action == "down":
                    drv.swipe(600, 800, 600, 1800, 250)
                    print(json.dumps({"swipe": "down"}) if args.as_json else "Scrolled down")
                elif args.action == "shot":
                    path = drv.screenshot(args.output)
                    print(json.dumps({"screenshot": str(path)}) if args.as_json else f"Saved {path}")
                elif args.action == "logs":
                    lines = drv.logs(lines=args.lines, level=args.level)
                    if args.as_json:
                        print(json.dumps({"package": drv.pkg, "lines": lines}, indent=2))
                    else:
                        for line in lines:
                            print(line)
                elif args.action == "kill":
                    drv.kill()
                    print(json.dumps({"killed": drv.pkg}) if args.as_json else f"Force-stopped {drv.pkg}")
                elif args.action == "home":
                    drv.home()
                    print(json.dumps({"home": True}) if args.as_json else "Stopped target and returned home")
                return 0

            if args.command == "spectator":
                obs = SpectatorObserver(sh, _resolve_pkg(args, cfg))
                if args.action == "see":
                    _print_elements(obs.see(), args.as_json)
                elif args.action == "watch":
                    obs.watch(
                        interval=args.interval,
                        duration=args.duration,
                        log_file=args.log,
                        include_logs=not args.no_logs,
                        log_level=args.level,
                        as_json=args.as_json,
                    )
                elif args.action == "logs":
                    lines = obs.logs(lines=args.lines, level=args.level)
                    if args.as_json:
                        print(json.dumps({"package": obs.pkg, "lines": lines}, indent=2))
                    else:
                        for line in lines:
                            print(line)
                elif args.action == "shot":
                    path = obs.screenshot(args.output)
                    print(json.dumps({"screenshot": str(path)}) if args.as_json else f"Saved {path}")
                return 0

            if args.command == "free-roam":
                ack = _check_free_roam_ack(args)
                drv = FreeRoamDriver(sh, acknowledged=ack, mask_passwords=not args.show_passwords)
                if args.action == "status":
                    st = drv.focus()
                    info = {
                        "backend": sh.backend,
                        "package": st.package if st else None,
                        "activity": st.activity if st else None,
                    }
                    print(json.dumps(info, indent=2) if args.as_json else f"Focused: {info['package']}/{info['activity']}")
                elif args.action == "see":
                    _print_elements(drv.see(), args.as_json)
                elif args.action == "tap":
                    el = drv.tap(args.text, wait_seconds=args.wait)
                    print(json.dumps(el.to_dict()) if args.as_json else f"Tapped {el.text!r} at {el.x},{el.y}")
                elif args.action == "tapat":
                    drv.tapat(args.x, args.y)
                    print(json.dumps({"tapped": [args.x, args.y]}) if args.as_json else f"Tapped {args.x},{args.y}")
                elif args.action == "type":
                    drv.type_text(args.text)
                    print(json.dumps({"typed": True}) if args.as_json else "Typed text")
                elif args.action == "back":
                    drv.back()
                    print(json.dumps({"key": "BACK"}) if args.as_json else "Sent Back")
                elif args.action == "start":
                    st = drv.start(args.target_pkg)
                    print(json.dumps({"started": args.target_pkg, "activity": st.activity if st else ""}) if args.as_json else f"Started {args.target_pkg}")
                elif args.action == "kill":
                    drv.kill(args.target_pkg)
                    print(json.dumps({"killed": args.target_pkg}) if args.as_json else f"Force-stopped {args.target_pkg}")
                elif args.action == "shot":
                    path = drv.screenshot(args.output)
                    print(json.dumps({"screenshot": str(path)}) if args.as_json else f"Saved {path}")
                elif args.action == "logs":
                    lines = drv.logs(pkg=args.pkg, lines=args.lines, level=args.level)
                    if args.as_json:
                        print(json.dumps({"lines": lines}, indent=2))
                    else:
                        for line in lines:
                            print(line)
                return 0
    except (GuardError, ModeError, ShellError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
