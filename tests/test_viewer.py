import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from adb_rish_viewer.cli import build_parser, load_config, main, save_config
from adb_rish_viewer.fifo_shell import ShellError, app_logs
from adb_rish_viewer.modes import FreeRoamDriver, GuardError, ModeError, SpectatorObserver, TargetedDriver, _infront_shell_fn
from adb_rish_viewer.parser import (
    diff_elements,
    find_matching_element,
    parse_focus,
    parse_ui_nodes,
    validate_package,
    validate_type_text,
)
from adb_rish_viewer.shell import DeviceShell


SAMPLE_XML = (
    '<hierarchy>'
    '<node text="Hello App" package="com.example.app" clickable="true" password="false" bounds="[0,0][200,100]"/>'
    '<node text="hunter2" package="com.example.app" clickable="true" password="true" bounds="[0,100][200,200]"/>'
    '<node text="Private SMS 123456" package="com.google.android.apps.messaging" clickable="false" password="false" bounds="[0,200][400,300]"/>'
    '<node text="" content-desc="Settings" package="com.example.app" clickable="true" password="false" bounds="[200,0][300,100]"/>'
    '</hierarchy>'
)


class FakeShell:
    def __init__(self, responses: dict[str, str] | None = None, backend: str = "rish"):
        self.backend = backend
        self.responses = responses or {}
        self.commands: list[str] = []

    def run(self, command: str, timeout: float | None = None) -> str:
        self.commands.append(command)
        for key, val in self.responses.items():
            if key in command:
                return val
        return ""

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


class ParserTests(unittest.TestCase):
    def test_validate_package_accepts_valid_and_rejects_injection(self):
        self.assertEqual(validate_package("com.example.app_1"), "com.example.app_1")
        for bad in ("", "singleword", "com.example; rm -rf /", "com.example$(id)", "123.bad"):
            with self.assertRaises(ValueError):
                validate_package(bad)

    def test_validate_type_text_rejects_shell_metachars(self):
        self.assertEqual(validate_type_text("hello world-1.txt"), "hello world-1.txt")
        for bad in ("", "a;b", "$(whoami)", "foo`bar`", "a|b", "a&b"):
            with self.assertRaises(ValueError):
                validate_type_text(bad)

    def test_parse_ui_nodes_filters_package_and_masks_passwords(self):
        els = parse_ui_nodes(SAMPLE_XML, allowed_pkg="com.example.app", mask_passwords=True)
        texts = [e.text for e in els]
        self.assertEqual(texts, ["Hello App", "[REDACTED]", "Settings"])
        self.assertNotIn("Private SMS 123456", texts)
        self.assertNotIn("hunter2", texts)
        self.assertTrue(els[1].redacted)

    def test_parse_ui_nodes_unrestricted_still_masks_passwords_by_default(self):
        els = parse_ui_nodes(SAMPLE_XML, allowed_pkg=None, mask_passwords=True)
        texts = [e.text for e in els]
        self.assertIn("Private SMS 123456", texts)
        self.assertIn("[REDACTED]", texts)
        self.assertNotIn("hunter2", texts)

    def test_parse_focus_handles_popup_windows_for_target(self):
        dump = (
            "  mCurrentFocus=Window{123 u0 Pop-Up Window}\n"
            "  mFocusedApp=ActivityRecord{456 u0 com.example.app/.MainActivity t1}\n"
        )
        st = parse_focus(dump, target_pkg="com.example.app")
        self.assertIsNotNone(st)
        self.assertEqual(st.package, "com.example.app")
        self.assertTrue(st.is_popup)

    def test_parse_focus_normal_app(self):
        dump = "  mCurrentFocus=Window{abc u0 com.google.android.apps.messaging/.Main}\n"
        st = parse_focus(dump, target_pkg="com.example.app")
        self.assertIsNotNone(st)
        self.assertEqual(st.package, "com.google.android.apps.messaging")

    def test_find_matching_element_prefers_exact_over_partial(self):
        els = parse_ui_nodes(
            '<node text="Extract here" package="a.b" bounds="[0,0][10,10]"/>'
            '<node text="Extract" package="a.b" bounds="[20,20][30,30]"/>',
            allowed_pkg="a.b",
        )
        m = find_matching_element(els, "Extract")
        self.assertIsNotNone(m)
        self.assertEqual(m.text, "Extract")

    def test_diff_elements_tracks_added_and_removed(self):
        e1 = parse_ui_nodes('<node text="A" package="a.b" bounds="[0,0][10,10]"/>', allowed_pkg="a.b")
        e2 = parse_ui_nodes(
            '<node text="A" package="a.b" bounds="[0,0][10,10]"/>'
            '<node text="B" package="a.b" bounds="[0,0][10,10]"/>',
            allowed_pkg="a.b",
        )
        d = diff_elements(e1, e2)
        self.assertTrue(d["changed"])
        self.assertEqual(d["added"], ["B"])
        self.assertEqual(d["removed"], [])


class ModeSecurityTests(unittest.TestCase):
    def test_spectator_is_strictly_read_only(self):
        sh = FakeShell()
        obs = SpectatorObserver(sh, "com.example.app")
        for forbidden in ("tap", "tapat", "type_text", "back", "swipe", "kill", "start"):
            self.assertFalse(hasattr(obs, forbidden), f"Spectator must not expose {forbidden}")
        parser = build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["spectator", "tap", "OK"])

    def test_spectator_refuses_when_target_not_in_front(self):
        sh = FakeShell(responses={"uiautomator": "__ARV_AWAY__"})
        obs = SpectatorObserver(sh, "com.example.app")
        with self.assertRaises(GuardError):
            obs.see()

    def test_targeted_blocks_start_when_user_in_other_app(self):
        sh = FakeShell(
            responses={
                "dumpsys window": "  mCurrentFocus=Window{1 u0 com.whatsapp/.HomeActivity}\n"
            }
        )
        drv = TargetedDriver(sh, "com.example.app")
        with self.assertRaises(GuardError):
            drv.start()

    def test_targeted_blocks_tap_when_target_leaves_front(self):
        sh = FakeShell(responses={"input tap": ""})
        drv = TargetedDriver(sh, "com.example.app")
        with self.assertRaises(GuardError):
            drv.tapat(100, 200)

    def test_targeted_screenshot_validates_png_and_infront(self):
        png = b"\x89PNG\r\n\x1a\nfake"
        sh = FakeShell(responses={"screencap": base64.b64encode(png).decode("ascii")})
        drv = TargetedDriver(sh, "com.example.app")
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "shot.png"
            drv.screenshot(out)
            self.assertEqual(out.read_bytes(), png)

    def test_free_roam_requires_explicit_acknowledgement(self):
        sh = FakeShell()
        with self.assertRaises(GuardError):
            FreeRoamDriver(sh, acknowledged=False)

    def test_free_roam_cli_rejects_without_flag(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            with patch("adb_rish_viewer.cli.DeviceShell", return_value=FakeShell()), patch(
                "sys.stdin.isatty", return_value=False
            ):
                rc = main(["--config", str(cfg), "free-roam", "status"])
                self.assertEqual(rc, 1)

    def test_config_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            rc = main(["--config", str(cfg), "config", "--pkg", "com.example.demo", "--backend", "rish"])
            self.assertEqual(rc, 0)
            loaded = load_config(cfg)
            self.assertEqual(loaded["package"], "com.example.demo")
            self.assertEqual(loaded["backend"], "rish")

    def test_shell_extract_framed_output_strips_pty_echo_and_prompts(self):
        raw = (
            'OP611FL1:/ $ printf \'\\n%s\\n\' __ARVB_""abc123__; ( wm size\r\n'
            ') </dev/null 2>&1; printf \'\\n%s\\n\' __ARVE_""abc123__\r\n'
            "\r\n"
            "__ARVB_abc123__\r\n"
            "Physical size: 1272x2772\r\n"
            "\r\n"
            "__ARVE_abc123__\r\n"
            "OP611FL1:/ $ "
        )
        out = DeviceShell._extract_framed_output(raw, "__ARVB_abc123__", "__ARVE_abc123__")
        self.assertEqual(out, "Physical size: 1272x2772")

    def test_screenshot_discards_on_mid_capture_focus_loss(self):
        sh = FakeShell(responses={"screencap": "__ARV_AWAY__"})
        drv = TargetedDriver(sh, "com.example.app")
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "shot.png"
            with self.assertRaises(GuardError):
                drv.screenshot(out)
            self.assertFalse(out.exists())
        # Verify post-capture infront check and remote file cleanup are present
        self.assertEqual(sh.commands[0].count("infront ||"), 2)
        self.assertIn("rm -f $f", sh.commands[0])

    def test_screenshot_handles_pty_crlf_wrapped_base64(self):
        png = b"\x89PNG\r\n\x1a\nfakebytes"
        b64 = base64.b64encode(png).decode("ascii")
        noisy = f"  {b64[:8]}\r\n{b64[8:]}\r\n "
        sh = FakeShell(responses={"screencap": noisy})
        drv = TargetedDriver(sh, "com.example.app")
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "shot.png"
            drv.screenshot(out)
            self.assertEqual(out.read_bytes(), png)

    def test_infront_shell_fn_matches_exact_window_prefix(self):
        fn = _infront_shell_fn("com.example.app")
        self.assertIn("mCurrentFocus=Window", fn)
        self.assertIn("mFocusedApp=ActivityRecord", fn)

    def test_unknown_focus_refuses_start(self):
        sh = FakeShell(responses={"dumpsys window": ""})
        with tempfile.TemporaryDirectory() as td:
            drv = TargetedDriver(sh, "com.example.app", state_dir=Path(td))
            self.assertFalse(drv._can_take_focus())
            with self.assertRaises(GuardError):
                drv.start()

    def test_unclaimed_app_refuses_start_kill_and_home(self):
        sh = FakeShell(
            responses={"dumpsys window": "  mCurrentFocus=Window{1 u0 com.example.app/.MainActivity}\n"}
        )
        with tempfile.TemporaryDirectory() as td:
            drv = TargetedDriver(sh, "com.example.app", state_dir=Path(td))
            with self.assertRaises(GuardError):
                drv.start()
            with self.assertRaises(GuardError):
                drv.kill()
            with self.assertRaises(GuardError):
                drv.home()

    def test_missing_markers_raise_shell_error(self):
        with self.assertRaises(ShellError):
            DeviceShell._extract_framed_output("broken raw text", "__B__", "__E__")

    def test_empty_screen_read_raises_mode_error(self):
        sh = FakeShell(responses={"uiautomator": ""})
        obs = SpectatorObserver(sh, "com.example.app")
        with patch("time.sleep"):
            with self.assertRaises(ModeError):
                obs.see()

    def test_uid_app_logs_filters_by_uid_and_tails_after(self):
        sh = FakeShell(
            responses={
                "pm list packages -U": "package:com.example.app uid:10667\n",
                "logcat -d -v time --uid=10667": "--------- beginning of main\n12-20 05:00:00.000 E/App: boom\n",
            }
        )
        lines = app_logs(sh, "com.example.app", lines=20, level="E")
        self.assertEqual(lines, ["12-20 05:00:00.000 E/App: boom"])
        self.assertIn("--uid=10667", sh.commands[-1])
        self.assertIn("tail -n 20", sh.commands[-1])


if __name__ == "__main__":
    unittest.main()
