#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.8 Start Screen pin acceptance tests (offline — no real Start Menu writes).

Every test that could touch the real ``%APPDATA%\\Microsoft\\Windows\\Start Menu``
folder is either mocked at the ``_run_powershell`` boundary or redirected into a
temporary directory, so running the suite never mutates the user's Start Menu.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src import start_menu as sm  # noqa: E402
from src.apple_server import AppleDesktopBackend, create_apple_http_server  # noqa: E402
from src.models import AppConfig  # noqa: E402

PIN_VERB_CN = "固定到\u201c开始\u201d屏幕"
UNPIN_VERB_CN = "从\u201c开始\u201d屏幕取消固定"


class TestVerbClassification(unittest.TestCase):
    def test_localized_pin_and_unpin_verbs(self) -> None:
        self.assertEqual(sm.classify_start_verb(PIN_VERB_CN), "pin")
        self.assertEqual(sm.classify_start_verb('固定到"开始"屏幕'), "pin")
        self.assertEqual(sm.classify_start_verb("固定到开始菜单"), "pin")
        self.assertEqual(sm.classify_start_verb(UNPIN_VERB_CN), "unpin")
        self.assertEqual(sm.classify_start_verb("取消固定到开始屏幕"), "unpin")

    def test_english_verbs_and_accelerator_marker(self) -> None:
        self.assertEqual(sm.classify_start_verb("Pin to Start"), "pin")
        self.assertEqual(sm.classify_start_verb("&Pin to Start"), "pin")
        self.assertEqual(sm.classify_start_verb("Unpin from Start"), "unpin")

    def test_non_start_verbs_are_ignored(self) -> None:
        for name in ("Open file location", "固定到任务栏", "Pin to Tas&kbar", "属性", ""):
            self.assertEqual(sm.classify_start_verb(name), "", name)

    def test_select_start_verbs_prefers_pin_when_unpinned(self) -> None:
        pin, unpin = sm.select_start_verbs(["Open", PIN_VERB_CN, "属性"])
        self.assertEqual(pin, PIN_VERB_CN)
        self.assertIsNone(unpin)

    def test_select_start_verbs_detects_already_pinned(self) -> None:
        pin, unpin = sm.select_start_verbs(["Open", UNPIN_VERB_CN])
        self.assertIsNone(pin)
        self.assertEqual(unpin, UNPIN_VERB_CN)

    def test_select_start_verbs_accepts_single_string(self) -> None:
        pin, unpin = sm.select_start_verbs(PIN_VERB_CN)
        self.assertEqual(pin, PIN_VERB_CN)
        self.assertIsNone(unpin)


class TestPathAndTargetResolution(unittest.TestCase):
    def test_programs_dir_follows_appdata(self) -> None:
        with mock.patch.dict(os.environ, {"APPDATA": r"C:\Fake\AppData"}):
            self.assertEqual(
                sm.get_start_menu_programs_dir(),
                os.path.join(
                    r"C:\Fake\AppData",
                    "Microsoft",
                    "Windows",
                    "Start Menu",
                    "Programs",
                ),
            )
            self.assertTrue(sm.get_shortcut_path().endswith(sm.SHORTCUT_FILE_NAME))

    def test_programs_dir_missing_appdata(self) -> None:
        # Only APPDATA is removed — clearing the whole environment would also
        # drop TEMP/SystemRoot and can race with other tests' background threads.
        saved = os.environ.pop("APPDATA", None)
        try:
            self.assertIsNone(sm.get_start_menu_programs_dir())
            self.assertIsNone(sm.get_shortcut_path())
        finally:
            if saved is not None:
                os.environ["APPDATA"] = saved

    def test_source_target_uses_pythonw_and_project_script(self) -> None:
        with mock.patch.object(sm, "_is_frozen", return_value=False):
            target = sm.resolve_launch_target()
        self.assertEqual(target["mode"], "source")
        self.assertTrue(target["target"].lower().endswith(".exe"))
        self.assertIn("steam_autolister_gui.py", target["arguments"])
        self.assertEqual(
            os.path.normcase(target["working_dir"]),
            os.path.normcase(PROJECT_ROOT),
        )

    def test_frozen_target_points_at_executable(self) -> None:
        with mock.patch.object(sm, "_is_frozen", return_value=True), mock.patch.object(
            sm.sys, "executable", r"C:\App\SteamAutoLister.exe"
        ):
            target = sm.resolve_launch_target()
        self.assertEqual(target["mode"], "frozen")
        self.assertEqual(target["arguments"], "")
        self.assertEqual(target["icon"], r"C:\App\SteamAutoLister.exe")

    def test_powershell_command_uses_encoded_command(self) -> None:
        cmd = sm.build_powershell_command("Write-Output 1")
        self.assertIn("-EncodedCommand", cmd)
        self.assertIn("-NoProfile", cmd)
        self.assertIn("-NonInteractive", cmd)
        self.assertIn("-ExecutionPolicy", cmd)
        # The payload must never be passed as a plain-text argument.
        self.assertNotIn("Write-Output 1", cmd)

    def test_extract_json_tolerates_surrounding_noise(self) -> None:
        data = sm._extract_json('noise\n{"ok": true, "verbs": ["a"]}\ntail')
        self.assertIsNotNone(data)
        self.assertTrue(data["ok"])
        self.assertIsNone(sm._extract_json("no json here"))


class TestPinFlowWithMockedShell(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.programs = os.path.join(self._tmp.name, "Programs")
        os.makedirs(self.programs, exist_ok=True)
        self.shortcut = os.path.join(self.programs, sm.SHORTCUT_FILE_NAME)
        self._env = mock.patch.dict(os.environ, {"APPDATA": self._tmp.name})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _prepare_payload(self, exists: bool, verbs) -> dict:
        return {
            "ok": True,
            "shortcut_path": self.shortcut,
            "shortcut_exists": exists,
            "verbs": list(verbs),
            "error": "",
        }

    def test_pin_creates_shortcut_and_verifies_pinned(self) -> None:
        calls = []

        def fake_run(script, env_extra, timeout_sec):
            calls.append((env_extra.get(sm.ENV_ACTION), env_extra.get(sm.ENV_VERB), timeout_sec))
            if env_extra.get(sm.ENV_ACTION) == "pin":
                with open(self.shortcut, "w", encoding="utf-8") as f:
                    f.write("lnk")
                return True, self._prepare_payload(True, ["Open", PIN_VERB_CN]), ""
            if env_extra.get(sm.ENV_ACTION) == "invoke":
                return True, {"ok": True, "invoked": True, "method": "verb"}, ""
            return True, self._prepare_payload(True, ["Open", UNPIN_VERB_CN]), ""

        with mock.patch.object(sm, "_run_powershell", side_effect=fake_run):
            rep = sm.pin_launch_icon()

        self.assertTrue(rep["ok"])
        self.assertTrue(rep["pinned"])
        self.assertTrue(rep["shortcut_exists"])
        self.assertTrue(os.path.exists(self.shortcut))
        actions = [c[0] for c in calls]
        self.assertEqual(actions, ["pin", "invoke", "status"])
        # The pin verb name must be forwarded to the invoke step.
        self.assertEqual(calls[1][1], PIN_VERB_CN)

    def test_pin_passes_launch_target_into_shortcut_creation(self) -> None:
        seen = {}

        def fake_run(script, env_extra, timeout_sec):
            seen.update(env_extra)
            if env_extra.get(sm.ENV_ACTION) == "pin":
                with open(self.shortcut, "w", encoding="utf-8") as f:
                    f.write("lnk")
                return True, self._prepare_payload(True, [PIN_VERB_CN]), ""
            if env_extra.get(sm.ENV_ACTION) == "invoke":
                return True, {"ok": True, "invoked": True}, ""
            return True, self._prepare_payload(True, [UNPIN_VERB_CN]), ""

        with mock.patch.object(sm, "_run_powershell", side_effect=fake_run):
            sm.pin_launch_icon()

        self.assertTrue(seen.get(sm.ENV_TARGET))
        self.assertEqual(seen.get(sm.ENV_NAME), sm.SHORTCUT_FILE_NAME)
        self.assertEqual(seen.get(sm.ENV_DESC), sm.SHORTCUT_DESCRIPTION)

    def test_pin_reports_already_pinned_without_invoking(self) -> None:
        def fake_run(script, env_extra, timeout_sec):
            return True, self._prepare_payload(True, ["Open", UNPIN_VERB_CN]), ""

        with mock.patch.object(sm, "_run_powershell", side_effect=fake_run) as runner:
            rep = sm.pin_launch_icon()

        self.assertTrue(rep["ok"])
        self.assertTrue(rep["pinned"])
        self.assertTrue(rep.get("already_pinned"))
        self.assertEqual(runner.call_count, 1)

    def test_pin_without_verb_still_creates_shortcut(self) -> None:
        def fake_run(script, env_extra, timeout_sec):
            with open(self.shortcut, "w", encoding="utf-8") as f:
                f.write("lnk")
            return True, self._prepare_payload(True, ["Open", "属性"]), ""

        with mock.patch.object(sm, "_run_powershell", side_effect=fake_run):
            rep = sm.pin_launch_icon()

        self.assertTrue(rep["ok"])
        self.assertFalse(rep["pinned"])
        self.assertTrue(rep["shortcut_exists"])
        self.assertIn("固定到", rep["message"])

    def test_pin_reports_manual_step_when_verb_denied(self) -> None:
        def fake_run(script, env_extra, timeout_sec):
            if env_extra.get(sm.ENV_ACTION) == "pin":
                with open(self.shortcut, "w", encoding="utf-8") as f:
                    f.write("lnk")
                return True, self._prepare_payload(True, [PIN_VERB_CN]), ""
            return False, {}, "拒绝访问 (0x80070005)"

        with mock.patch.object(sm, "_run_powershell", side_effect=fake_run):
            rep = sm.pin_launch_icon()

        self.assertTrue(rep["ok"])
        self.assertFalse(rep["pinned"])
        self.assertIn("0x80070005", rep["message"])

    def test_pin_reports_failure_when_shortcut_not_created(self) -> None:
        def fake_run(script, env_extra, timeout_sec):
            return False, self._prepare_payload(False, []), "创建失败"

        with mock.patch.object(sm, "_run_powershell", side_effect=fake_run):
            rep = sm.pin_launch_icon()

        self.assertFalse(rep["ok"])
        self.assertFalse(rep["pinned"])
        self.assertIn("创建失败", rep["message"])

    def test_unpin_keeps_shortcut_file(self) -> None:
        with open(self.shortcut, "w", encoding="utf-8") as f:
            f.write("lnk")

        def fake_run(script, env_extra, timeout_sec):
            if env_extra.get(sm.ENV_ACTION) == "status" and env_extra.get(sm.ENV_VERB) is None:
                pass
            if env_extra.get(sm.ENV_ACTION) == "invoke":
                return True, {"ok": True, "invoked": True}, ""
            verbs = [UNPIN_VERB_CN] if not getattr(fake_run, "done", False) else [PIN_VERB_CN]
            fake_run.done = True
            return True, self._prepare_payload(True, verbs), ""

        with mock.patch.object(sm, "_run_powershell", side_effect=fake_run):
            rep = sm.unpin_launch_icon()

        self.assertTrue(rep["ok"])
        self.assertFalse(rep["pinned"])
        self.assertTrue(os.path.exists(self.shortcut), "取消固定绝不能删除快捷方式")

    def test_unpin_when_not_pinned_is_noop(self) -> None:
        with open(self.shortcut, "w", encoding="utf-8") as f:
            f.write("lnk")

        def fake_run(script, env_extra, timeout_sec):
            return True, self._prepare_payload(True, ["Open", PIN_VERB_CN]), ""

        with mock.patch.object(sm, "_run_powershell", side_effect=fake_run) as runner:
            rep = sm.unpin_launch_icon()

        self.assertTrue(rep["ok"])
        self.assertFalse(rep["pinned"])
        self.assertEqual(runner.call_count, 1)

    def test_status_reports_missing_shortcut(self) -> None:
        def fake_run(script, env_extra, timeout_sec):
            return True, self._prepare_payload(False, []), ""

        with mock.patch.object(sm, "_run_powershell", side_effect=fake_run):
            rep = sm.get_pin_status()

        self.assertTrue(rep["ok"])
        self.assertFalse(rep["pinned"])
        self.assertFalse(rep["shortcut_exists"])

    def test_unsupported_platform_short_circuits(self) -> None:
        with mock.patch.object(sm, "is_supported", return_value=False):
            for fn in (sm.pin_launch_icon, sm.unpin_launch_icon, sm.get_pin_status):
                rep = fn()
                self.assertFalse(rep["ok"])
                self.assertFalse(rep["supported"])


class TestBackendAndHttpRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = AppleDesktopBackend(AppConfig())

    def test_backend_delegates_to_helper(self) -> None:
        fake = {"ok": True, "pinned": True, "shortcut_path": "x", "message": "ok"}
        with mock.patch.object(sm, "pin_launch_icon", return_value=fake):
            self.assertEqual(self.backend.pin_to_start_screen(), fake)
        with mock.patch.object(sm, "unpin_launch_icon", return_value=fake):
            self.assertEqual(self.backend.unpin_from_start_screen(), fake)
        with mock.patch.object(sm, "get_pin_status", return_value=fake):
            self.assertEqual(self.backend.get_start_pin_status(), fake)

    def test_backend_never_raises(self) -> None:
        with mock.patch.object(sm, "pin_launch_icon", side_effect=RuntimeError("boom")):
            rep = self.backend.pin_to_start_screen()
        self.assertFalse(rep["ok"])
        self.assertIn("boom", rep["message"])

    def test_http_routes_are_wired(self) -> None:
        server, port = create_apple_http_server(self.backend, "127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:%d" % port
        fake = {
            "ok": True,
            "supported": True,
            "pinned": True,
            "shortcut_path": r"C:\x\Steam AutoFlip.lnk",
            "shortcut_exists": True,
            "message": "已固定",
        }
        try:
            with mock.patch.object(sm, "get_pin_status", return_value=fake):
                with urllib.request.urlopen(base + "/api/start_pin_status", timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertTrue(data["pinned"])

            for path, helper in (
                ("/api/pin_to_start", "pin_launch_icon"),
                ("/api/unpin_from_start", "unpin_launch_icon"),
            ):
                with mock.patch.object(sm, helper, return_value=fake):
                    req = urllib.request.Request(
                        base + path,
                        data=b"{}",
                        headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf_token},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"], path)
                self.assertEqual(data["message"], "已固定")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
