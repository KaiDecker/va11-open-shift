from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from open_shift import portable
from open_shift.data_delta import DataDeltaError, create_delta
from test_game_data import game_data


class PortableTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.library = self.root / "其他 Steam"
        self.source = self.library / "steamapps/common/VA-11 HALL-A"
        self.source.mkdir(parents=True)
        for name in portable.FILES:
            (self.source / name).write_bytes(b"dummy")
        for name in portable.FOLDERS:
            (self.source / name).mkdir()
            (self.source / name / "test").write_bytes(b"asset")
        self.home = self.root / "home"
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        (self.runtime / "version.txt").write_text("preview", encoding="ascii")
        (self.runtime / "manifest.json").write_text(json.dumps({
            "mod_id": "open_shift", "protocol_version": 1,
            "supported_originals": [{"platform": "steam-windows"}],
            "required_resources": ["existing"], "new_resources": ["extra"],
            "allowed_portraits": {"jill": None}, "return_target": "bar",
        }), encoding="utf-8")
        self.original = self.source / "data.win"
        self.original.write_bytes(game_data(names=("existing",)))
        self.target = self.root / "patched"
        self.target.write_bytes(game_data(names=("existing", "extra")))
        self.delta = self.runtime / "data-win.delta"
        create_delta(self.original, self.target, self.delta, max_ratio=10)

    def test_steam_library_and_manual_selection(self) -> None:
        vdf = self.root / "steamapps/libraryfolders.vdf"
        vdf.parent.mkdir()
        vdf.write_text(json.dumps({"path": str(self.library)}, ensure_ascii=False).replace('":', '"'),
                       encoding="utf-8")
        self.assertEqual(portable.find_game([self.root]), self.source)
        for path in (self.source, self.original):
            self.assertEqual(portable.find_game([], path), self.source)
        with self.assertRaisesRegex(ValueError, "Start.cmd"):
            portable.find_game([])

    def test_reuse_and_failed_refresh_preserve_both_original_and_private_copy(self) -> None:
        before = self.original.read_bytes()
        def prepare():
            return portable.prepare_game(self.source, self.runtime, self.home)

        game = prepare()
        self.assertEqual((game / "data.win").read_bytes(), self.target.read_bytes())
        self.assertEqual(game, prepare())
        (game / "answer/test").write_bytes(b"changed")
        self.assertEqual((self.source / "answer/test").read_bytes(), b"asset")
        receipt = (self.home / "instance.json").read_bytes()
        self.delta.write_bytes(b"broken")
        with self.assertRaises(DataDeltaError):
            prepare()
        self.assertEqual((self.home / "instance.json").read_bytes(), receipt)
        self.assertEqual((game / "data.win").read_bytes(), self.target.read_bytes())
        self.assertEqual(self.original.read_bytes(), before)
        self.assertFalse(list(self.home.glob("prepare-*")))

    def test_refresh_tracks_nested_assets_and_preserves_previous_instances(self) -> None:
        nested = Path("sounds/sub/song")
        (self.source / nested.parent).mkdir()
        (self.source / nested).write_bytes(b"old")
        (self.source / "options.ini").write_bytes(b"default")

        def prepare():
            return portable.prepare_game(self.source, self.runtime, self.home)

        first = prepare()
        (first / "options.ini").write_bytes(b"user settings")
        self.assertEqual(prepare(), first)
        (self.source / nested).write_bytes(b"new music")
        second = prepare()
        self.assertNotEqual(first, second)
        self.assertEqual((second / nested).read_bytes(), b"new music")
        self.assertEqual((first / nested).read_bytes(), b"old")
        self.assertEqual((first / "options.ini").read_bytes(), b"user settings")
        (second / nested).unlink()
        third = prepare()
        self.assertNotEqual(second, third)
        self.assertEqual((third / nested).read_bytes(), b"new music")
        (third / "GMFile.dll").write_bytes(b"truncated copy")
        fourth = prepare()
        self.assertEqual((fourth / "GMFile.dll").read_bytes(), b"dummy")
        self.assertEqual(prepare(), fourth)

    def test_preflight_keeps_steam_read_only(self) -> None:
        with self.assertRaises(ValueError):
            portable.prepare_game(self.source, self.runtime, self.source / "instance")
        (self.source / "GMFile.dll").unlink()
        with self.assertRaisesRegex(ValueError, "GMFile"):
            portable.prepare_game(self.source, self.runtime, self.home)
        self.assertFalse(self.home.exists())

    def test_agent_launch_forwards_profile_but_not_secret(self) -> None:
        (self.runtime / "agent.toml").write_text(
            '[provider]\nbase_url="https://api.deepseek.com"\nmodel="deepseek-v4-flash"'
        )
        with (patch.dict(os.environ, LOCALAPPDATA=str(self.root), OPEN_SHIFT_API_KEY="original"),
              patch.object(sys, "argv", [str(self.runtime / "open-shift.pyz")]),
              patch.object(portable, "steam_roots", return_value=[]),
              patch("builtins.input", side_effect=["5", "https://gateway.test/v1", "2", "relay", "", ""]),
              patch("getpass.getpass", return_value="private-key"),
              patch.object(portable.cli, "RuntimeSession") as session):
            session.return_value.run.return_value = 0
            self.assertEqual(portable.run(["--agent", str(self.source)]), 0)
            args = session.call_args.args[0].bridge_extra_args
            self.assertNotIn("private-key", str(args))
            self.assertEqual(args[args.index("--provider-protocol") + 1], "responses")
            self.assertEqual(args[args.index("--experience-mode") + 1], "agent")
            self.assertEqual(os.environ["OPEN_SHIFT_API_KEY"], "original")

    def test_check_uses_disposable_database_and_runtime_file(self) -> None:
        with patch.dict(os.environ, LOCALAPPDATA=str(self.root)), \
                patch.object(sys, "argv", [str(self.runtime / "open-shift.pyz")]), \
                patch.object(portable, "steam_roots", return_value=[]), \
                patch.object(portable.cli, "main", return_value=0) as launch:
            self.assertEqual(portable.run(["--check", str(self.source)]), 0)
            args = launch.call_args.args[0]
            db = Path(args[args.index("--db") + 1])
            ini = Path(args[args.index("--runtime-file") + 1])
            self.assertEqual(db.parent, ini.parent)
            self.assertFalse(db.parent.exists())
            self.assertIn("check-ready", args)

    def test_lite_zip_has_no_executable_game_files_or_player_state(self) -> None:
        script = Path(__file__).resolve().parents[1] / "packaging/build-portable.py"
        subprocess.run([sys.executable, str(script), "--output", str(self.root),
                        "--delta", str(self.delta), "--version", "test"], check=True)
        with zipfile.ZipFile(self.root / "open-shift-test-lite.zip") as archive:
            self.assertEqual(set(archive.namelist()), {
                "Start.cmd", "快速开始.txt", "extras/Agent.cmd", "extras/Check.cmd",
                "runtime/open-shift.pyz", "runtime/version.txt", "runtime/manifest.json",
                "runtime/data-win.delta", "runtime/agent.toml",
            })
            self.assertIn(b'experience_mode = "agent"', archive.read("runtime/agent.toml"))
            self.assertIn(b"\r\n", archive.read("Start.cmd"))
