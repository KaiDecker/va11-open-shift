from __future__ import annotations

import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from open_shift.launcher import LaunchConfig, LauncherError, RuntimeSession, check_runtime_available
from open_shift.paired_saves import WorldSessionCheckpoint
from open_shift.store import WorldStore


class LauncherRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.ini = root / "runtime.ini"
        self.db = root / "world.sqlite3"
        self.config = LaunchConfig(self.db, self.ini, ("fake-game",), root)
        self.session = RuntimeSession(self.config)
        self.addCleanup(self.session.cleanup)

    def test_lock_protects_startup_even_before_bridge_is_listening(self) -> None:
        self.session.write_runtime_file()
        original = self.ini.read_bytes()
        other = RuntimeSession(self.config)
        with self.assertRaisesRegex(LauncherError, "another launcher"):
            other.write_runtime_file()
        with self.assertRaisesRegex(LauncherError, "another launcher"):
            check_runtime_available(self.ini)
        other.cleanup()
        self.assertEqual(self.ini.read_bytes(), original)
        self.ini.write_text("[bridge]\nsession_id=another\n", encoding="utf-8")
        self.session.cleanup()
        self.assertTrue(self.ini.exists())

    def test_preserves_unknown_files_and_running_legacy_sessions(self) -> None:
        self.ini.write_text("keep this", encoding="utf-8")
        with self.assertRaisesRegex(LauncherError, "unrecognized"):
            self.session.write_runtime_file()
        self.assertEqual(self.ini.read_text(), "keep this")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            legacy = f"[bridge]\nport={listener.getsockname()[1]}\nsession_id=old\ntoken={'x'*32}\n"
            self.ini.write_text(legacy, encoding="utf-8")
            with self.assertRaisesRegex(LauncherError, "still running"):
                self.session.write_runtime_file()
            self.assertEqual(self.ini.read_text(), legacy)

    def test_failure_to_restore_keeps_recovery_point_and_releases_lock(self) -> None:
        with WorldStore(self.db) as store:
            store.set_meta("current_story_day", 3)
        point = WorldSessionCheckpoint(self.db, self.db.with_name("checkpoint.sqlite3"))
        point.begin()
        self.session._world_checkpoint = point
        with patch.object(RuntimeSession, "start_bridge", side_effect=LauncherError("failed")), \
                patch.object(point, "rollback", side_effect=OSError("write failed")):
            with self.assertRaisesRegex(OSError, "write failed"):
                self.session.run()
        self.assertTrue(point.checkpoint_path.is_file())
        self.assertTrue(point.state_path.is_file())
        self.assertFalse(self.ini.exists())
        self.assertTrue(point.recover_abandoned_session())
        self.session.write_runtime_file()

    def test_abrupt_exit_stops_bridge_and_next_launch_recovers_saved_day(self) -> None:
        with WorldStore(self.db) as store:
            store.set_meta("current_story_day", 3)
        script = """
import os, sys
from pathlib import Path
from open_shift.launcher import LaunchConfig, RuntimeSession
from open_shift.store import WorldStore
db, ini = map(Path, sys.argv[1:])
session = RuntimeSession(LaunchConfig(db, ini, ("fake-game",), ini.parent))
session.write_runtime_file()
session.start_bridge()
session.wait_for_bridge()
with WorldStore(db) as store:
    store.set_meta("current_story_day", 4)
os._exit(0)
"""
        subprocess.run([sys.executable, "-c", script, str(self.db), str(self.ini)],
                       check=True, timeout=25)
        self.assertTrue(self.ini.exists())
        with WorldStore(self.db) as store:
            self.assertEqual(store.get_meta("current_story_day"), "4")
        deadline = time.monotonic() + 8
        while True:
            try:
                self.session.write_runtime_file()
                break
            except LauncherError as exc:
                if "still running" not in str(exc) or time.monotonic() > deadline:
                    raise
                time.sleep(0.1)
        try:
            self.session.start_bridge()
            self.session.wait_for_bridge()
            with WorldStore(self.db) as store:
                self.assertEqual(store.get_meta("current_story_day"), "3")
        finally:
            self.session.stop_bridge()
            self.session.rollback_unsaved_world()
