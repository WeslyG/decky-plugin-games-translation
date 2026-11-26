import errno
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from zipfile import ZipFile

from src.backend.voiceovers import (
    Installer,
    allocated_size,
    bounded_copy,
    get_archive,
    sha256,
    steam_games,
)


class VoiceoverTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.game = self.root / "game"
        self.game.mkdir()
        self.original = self.game / "voice.dat"
        self.original.write_bytes(b"original sound")
        self.local = self.root / "archives"
        self.local.mkdir()
        self.archive = self.local / "voice.zip"
        self.installer = Installer(self.root / "state", self.local)

    def package(self, payload):
        with ZipFile(self.archive, "w") as archive:
            for name, content in payload.items():
                archive.writestr(name, content)
        return {
            "vendor": "test", "version": "1.1", "file": "voice.zip",
            "bytes": self.archive.stat().st_size, "sha256": sha256(self.archive), "builds": ["42"],
        }

    def install(self, package):
        self.installer.toggle("123", self.game, "42", package, None)

    def uninstall(self):
        self.installer.toggle("123", self.game, "42", None, "1.1")

    def test_restore_original_and_remove_added_files(self):
        self.install(self.package({"voice.dat": b"dub", "addon/track.dat": b"extra"}))
        self.assertEqual(self.original.read_bytes(), b"dub")
        self.assertTrue((self.game / "addon/track.dat").exists())
        self.uninstall()
        self.assertEqual(self.original.read_bytes(), b"original sound")
        self.assertFalse((self.game / "addon").exists())
        self.assertIsNone(self.installer.read("123"))

    def test_rollback_accepts_equivalent_legacy_game_path(self):
        self.install(self.package({"voice.dat": b"dub", "extra.dat": b"new"}))
        marker = self.installer.root / "123/state.json"
        state = self.installer.read("123")
        state["game"] = str(self.game / ".." / self.game.name)
        marker.write_text(json.dumps(state), encoding="utf-8")
        self.assertIsNotNone(self.installer.storage("123", self.game, state))
        other = self.root / "other"
        other.mkdir()
        with self.assertRaisesRegex(ValueError, "Папка игры перемещена"):
            self.installer.toggle("123", other, "42", None, "1.1")
        self.uninstall()
        self.assertEqual(self.original.read_bytes(), b"original sound")
        self.assertFalse((self.game / "extra.dat").exists())
        self.assertIsNone(self.installer.read("123"))

    def test_steam_uninstall_leaves_added_file_and_backup_for_explicit_cleanup(self):
        steamapps = self.root / "steamapps"
        common = steamapps / "common"
        common.mkdir(parents=True)
        self.game.rename(common / self.game.name)
        self.game = common / self.game.name
        manifest = steamapps / "appmanifest_123.acf"
        manifest.touch()
        self.install(self.package({"voice.dat": b"dub", "addon/track.dat": b"extra"}))
        state = self.installer.read("123")
        self.assertIsNone(self.installer.leftover_storage("123", state))
        (self.game / "voice.dat").unlink()
        manifest.unlink()
        backup = self.installer.root / "123/backup/voice.dat"
        self.assertEqual(backup.read_bytes(), b"original sound")
        self.assertTrue(self.installer.leftover_storage("123", state)["hasFiles"])
        with self.assertRaises(ValueError):
            self.installer.remove_leftovers("123", state, empty_only=True)
        (self.game / "save.dat").write_bytes(b"save")
        addon = self.game / "addon/track.dat"
        addon.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "изменился"):
            self.installer.remove_leftovers("123", state)
        self.assertTrue(backup.exists())
        addon.write_bytes(b"extra")
        self.installer.remove_leftovers("123", state)
        self.assertFalse(addon.exists())
        self.assertFalse((self.game / "voice.dat").exists())
        self.assertEqual((self.game / "save.dat").read_bytes(), b"save")
        self.assertIsNone(self.installer.read("123"))

    def test_steam_uninstall_clears_journal_if_steam_removed_all_voiceover_files(self):
        common = self.root / "steamapps/common"
        common.mkdir(parents=True)
        self.game = common / "fixture"
        self.game.mkdir()
        self.install(self.package({"voice.dat": b"added only"}))
        state = self.installer.read("123")
        (self.game / "voice.dat").unlink()
        self.game.rmdir()
        self.assertEqual(self.installer.leftover_storage("123", state), {"hasFiles": False, "bytes": 0})
        self.installer.remove_leftovers("123", state, empty_only=True)
        self.assertIsNone(self.installer.read("123"))

    def test_storage_report_exposes_partial_download_and_protected_backup_without_journal(self):
        downloads = self.root / "downloads"
        downloads.mkdir()
        digest = "a" * 64
        partial = downloads / f"{digest}.part"
        partial.write_bytes(b"partial")
        self.installer.record_download(digest, "123", "test/1.1", 100)
        backup = self.installer.root / "456/backup/original.dat"
        backup.parent.mkdir(parents=True)
        backup.write_bytes(b"original")
        rows = {row["kind"]: row for row in self.installer.storage_report({})}
        self.assertEqual(rows["download"]["received"], 7)
        self.assertEqual(rows["download"]["target"], "test/1.1")
        self.assertEqual(rows["protected"]["action"], "review")
        self.assertEqual(rows["protected"]["bytes"], allocated_size(backup.stat()))
        self.assertTrue(rows["protected"]["disk"])
        self.installer.clear_storage_item(rows["download"]["id"], {})
        self.assertFalse(partial.exists())
        self.assertFalse(partial.with_suffix(".json").exists())
        with self.assertRaises(ValueError):
            self.installer.clear_storage_item(rows["protected"]["id"], {})
        self.assertEqual(backup.read_bytes(), b"original")

    def test_storage_report_retains_failed_cleanup_after_restart(self):
        trash = self.installer.root / (".discard-" + "1" * 32)
        trash.mkdir(parents=True)
        (trash / "left.dat").write_bytes(b"leftover")
        with patch("src.backend.voiceovers.shutil.rmtree", side_effect=PermissionError(errno.EACCES, "busy")):
            self.installer.cleanup()
            restarted = Installer(self.installer.root, self.local)
            entry, = restarted.storage_report({})
            self.assertEqual(entry["kind"], "temporary")
            self.assertEqual(entry["action"], "retry")
            self.assertGreater(entry["bytes"], 0)
        restarted.clear_storage_item(entry["id"], {})
        self.assertEqual(restarted.storage_report({}), [])

    def test_storage_report_keeps_interrupted_recovery_visible_when_drive_disappears(self):
        transaction = self.installer.root / ".switches/123"
        transaction.mkdir(parents=True)
        (transaction / "state.json").write_text('{"game": "%s"}' % self.game.as_posix(), encoding="utf-8")
        (transaction / "old.dat").write_bytes(b"old")
        entry, = self.installer.storage_report({"123": (self.game, "42")})
        self.assertEqual(entry["action"], "recover")
        entry, = self.installer.storage_report({})
        self.assertEqual(entry["action"], "review")
        self.assertGreater(entry["bytes"], 0)

    def test_interrupted_cross_device_copy_is_reported_after_process_exit(self):
        script = """
import errno
import os
import sys
from pathlib import Path
from unittest.mock import patch
from src.backend.voiceovers import Installer

root = Path(sys.argv[1])
source = root / "game/voice.dat"
target = root / "game/copied.dat"
replace = os.replace
def crossing(src, dst):
    if src == source:
        raise OSError(errno.EXDEV, "cross device")
    return replace(src, dst)
def crash(stream, output, size):
    output.write(stream.read())
    output.flush()
    os._exit(91)
with patch("src.backend.voiceovers.os.replace", side_effect=crossing), patch("src.backend.voiceovers.shutil.copyfileobj", side_effect=crash):
    Installer(root / "state", root / "archives").move(source, target, 0o644)
"""
        subprocess_result = subprocess.run(
            [sys.executable, "-c", script, str(self.root)], check=False, capture_output=True, timeout=10,
        )
        self.assertEqual(subprocess_result.returncode, 91, subprocess_result.stderr.decode(errors="replace"))
        entry, = self.installer.storage_report({})
        self.assertEqual(entry["action"], "retry")
        temp = Path(entry["path"])
        self.assertEqual(temp.read_bytes(), b"original sound")
        self.assertEqual(self.original.read_bytes(), b"original sound")
        self.installer.clear_storage_item(entry["id"], {})
        self.assertFalse(temp.exists())
        self.assertEqual(self.installer.storage_report({}), [])
        self.assertEqual(self.original.read_bytes(), b"original sound")

    def test_enospc_during_copy_leaves_no_scratch_and_keeps_original(self):
        from src.backend.voiceovers import copy_atomic
        with patch("src.backend.voiceovers.move_atomic", side_effect=copy_atomic), patch(
            "src.backend.voiceovers.shutil.copyfileobj", side_effect=OSError(errno.ENOSPC, "disk full"),
        ):
            with self.assertRaises(OSError) as failure:
                self.installer.move(self.original, self.game / "new.dat", 0o644)
        self.assertEqual(failure.exception.errno, errno.ENOSPC)
        self.assertEqual(self.installer.storage_report({}), [])
        self.assertEqual(list(self.game.iterdir()), [self.original])

    def test_storage_report_does_not_hide_backup_when_game_disk_is_offline(self):
        self.install(self.package({"voice.dat": b"dub"}))
        state = self.installer.read("123")
        state["game"] = (self.root / "offline/steamapps/common/fixture").as_posix()
        (self.installer.root / "123/state.json").write_text(json.dumps(state), encoding="utf-8")
        rows = {row["title"]: row for row in self.installer.storage_report({})}
        self.assertGreater(rows["Резервная копия"]["bytes"], 0)
        self.assertIsNone(rows["Папка игры недоступна"]["bytes"])

    def test_numbered_patch_uses_game_directory_and_rolls_back_exact_paths(self):
        prefix = "re_chunk_000.pak.patch_"
        existing = self.game / f"{prefix}009.PAK"
        existing.write_bytes(b"other patch")
        (self.game / f"{prefix}999.pak").mkdir()
        package = self.package({"main.pak": b"dub", "song.pak": b"song"})
        package["numberedPatches"] = {"prefix": prefix, "members": ["main.pak", "song.pak"]}
        self.install(package)
        main, song = (self.game / f"{prefix}{number}.pak" for number in ("010", "011"))
        self.assertEqual(main.read_bytes(), b"dub")
        self.assertEqual(song.read_bytes(), b"song")
        later = self.game / f"{prefix}020.pak"
        later.write_bytes(b"later patch")
        self.uninstall()
        self.assertFalse(main.exists())
        self.assertFalse(song.exists())
        self.assertEqual(existing.read_bytes(), b"other patch")
        self.assertEqual(later.read_bytes(), b"later patch")

    def test_missing_numbered_member_does_not_change_game(self):
        package = self.package({"main.pak": b"dub"})
        package["numberedPatches"] = {"prefix": "patch_", "members": ["main.pak", "song.pak"]}
        with self.assertRaises(ValueError):
            self.install(package)
        self.assertEqual(list(self.game.iterdir()), [self.original])
        self.assertIsNone(self.installer.read("123"))

    def test_append_rmdp_and_restore_without_backing_up_the_prefix(self):
        original = self.game / "voice.rmdp"
        original.write_bytes(b"original")
        package = self.package({"voice.rmdp.gvraw": b"dub", "voice.dat": b"replacement"})
        package["appendSizes"] = {"voice.rmdp.gvraw": 8}
        self.install(package)
        self.assertEqual(original.read_bytes(), b"originaldub")
        self.assertFalse((self.root / "state/123/backup/voice.rmdp").exists())
        self.uninstall()
        self.assertEqual(original.read_bytes(), b"original")
        self.assertEqual(self.original.read_bytes(), b"original sound")

    def test_append_size_mismatch_leaves_game_and_journal_unchanged(self):
        original = self.game / "voice.rmdp"
        original.write_bytes(b"original")
        package = self.package({"voice.dat": b"replacement", "voice.rmdp.gvraw": b"dub"})
        package["appendSizes"] = {"voice.rmdp.gvraw": 9}
        with self.assertRaisesRegex(ValueError, "Неподходящий оригинал"):
            self.install(package)
        self.assertEqual(original.read_bytes(), b"original")
        self.assertEqual(self.original.read_bytes(), b"original sound")
        self.assertIsNone(self.installer.read("123"))

    def test_append_rollback_preserves_external_changes(self):
        original = self.game / "voice.rmdp"
        original.write_bytes(b"original")
        package = self.package({"voice.rmdp.gvraw": b"dub", "voice.dat": b"replacement"})
        package["appendSizes"] = {"voice.rmdp.gvraw": 8}
        self.install(package)
        original.write_bytes(b"originalnew")
        with self.assertRaisesRegex(ValueError, "Дописанные данные изменились"):
            self.uninstall()
        self.assertEqual(original.read_bytes(), b"originalnew")
        self.assertEqual(self.original.read_bytes(), b"replacement")
        self.assertEqual(self.installer.read("123")["phase"], "removing")

    def test_interrupted_append_recovers_only_matching_tail(self):
        original = self.game / "voice.rmdp"
        original.write_bytes(b"original")
        package = self.package({"voice.rmdp.gvraw": b"dub"})
        package["appendSizes"] = {"voice.rmdp.gvraw": 8}

        def copy_or_interrupt(source, output, limit):
            if Path(output.name) == original:
                output.write(source.read(1))
                raise KeyboardInterrupt
            return bounded_copy(source, output, limit)

        with patch("src.backend.voiceovers.bounded_copy", side_effect=copy_or_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.install(package)
        self.assertEqual(original.read_bytes(), b"originald")
        self.uninstall()
        self.assertEqual(original.read_bytes(), b"original")

    def test_external_change_keeps_file_and_backup(self):
        self.install(self.package({"voice.dat": b"dub"}))
        self.original.write_bytes(b"Steam update")
        with self.assertRaises(ValueError):
            self.uninstall()
        self.assertEqual(self.original.read_bytes(), b"Steam update")
        self.assertEqual((self.root / "state/123/backup/voice.dat").read_bytes(), b"original sound")

    def test_storage_estimate_accounts_for_replacing_originals_and_removing_added_files(self):
        self.install(self.package({"voice.dat": b"dub" * 30_000, "addon.dat": b"extra" * 1000}))
        added = self.game / "addon.dat"
        backup = self.root / "state/123/backup/voice.dat"
        installed_bytes = allocated_size(self.original.stat()) + allocated_size(added.stat())
        backup_bytes = allocated_size(backup.stat())
        state = self.installer.read("123")
        self.assertEqual(self.installer.storage("123", self.game, state), {
            "installedBytes": installed_bytes,
            "gameDelta": installed_bytes - backup_bytes,
            "backupBytes": backup_bytes,
            "sameDisk": True,
        })
        self.original.unlink()
        self.assertIsNone(self.installer.storage("123", self.game, state))

    def test_same_volume_reuses_original_inode_and_borrows_local_archive(self):
        original_inode = self.original.stat().st_ino
        package = self.package({"voice.dat": b"dub"})
        local_zip = self.archive.read_bytes()
        with patch("src.backend.voiceovers.copy_atomic") as copy:
            self.install(package)
            backup = self.root / "state/123/backup/voice.dat"
            self.assertEqual(backup.stat().st_ino, original_inode)
            self.assertFalse((self.root / "state/123/package.zip").exists())
            self.uninstall()
            copy.assert_not_called()
        self.assertEqual(self.original.stat().st_ino, original_inode)
        self.assertEqual(self.archive.read_bytes(), local_zip)
        self.assertFalse((self.root / "state/123").exists())

    def test_cross_volume_move_copies_once_then_removes_source(self):
        from src.backend.voiceovers import move_atomic

        target = self.root / "elsewhere/voice.dat"
        replace = os.replace

        def fail_cross_volume(source, destination):
            if source == self.original:
                raise OSError(errno.EXDEV, "Different volumes")
            replace(source, destination)

        with patch("src.backend.voiceovers.os.replace", side_effect=fail_cross_volume):
            move_atomic(self.original, target, 0o644)
        self.assertEqual(target.read_bytes(), b"original sound")
        self.assertFalse(self.original.exists())
        self.assertEqual(list(target.parent.iterdir()), [target])

    def test_interruption_after_moving_original_recovers_without_extra_backup(self):
        from src.backend.voiceovers import move_atomic

        package = self.package({"voice.dat": b"dub"})

        def interrupt(source, destination, mode):
            if destination == self.original:
                raise KeyboardInterrupt()
            move_atomic(source, destination, mode)

        with patch("src.backend.voiceovers.move_atomic", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.install(package)
        self.assertFalse(self.original.exists())
        self.installer.cleanup()
        self.uninstall()
        self.assertEqual(self.original.read_bytes(), b"original sound")
        self.assertFalse((self.root / "state/123").exists())

    def test_cleanup_removes_known_tails_and_preserves_unjournaled_originals(self):
        from src.backend.voiceovers import PARTIAL_TTL

        state = self.root / "state"
        state.mkdir()
        preparation = state / "124/staged"
        preparation.mkdir(parents=True)
        completed = state / (".discard-" + "b" * 32)
        completed.mkdir()
        unknown = state / "125/backup"
        unknown.mkdir(parents=True)
        (unknown / "voice.dat").write_bytes(b"possible original")
        (state / "foreign").mkdir()
        spool = self.root / "downloads"
        spool.mkdir()
        stale = spool / ("1" * 64 + ".part")
        stale.touch()
        os.utime(stale, (0, 0))
        recent = spool / ("2" * 64 + ".part")
        recent.touch()
        with patch("src.backend.voiceovers.time.time", return_value=recent.stat().st_mtime + PARTIAL_TTL - 1):
            notes = "\n".join(self.installer.cleanup())
        self.assertFalse(preparation.parent.exists())
        self.assertFalse(completed.exists())
        self.assertFalse(stale.exists())
        self.assertTrue(recent.exists())
        self.assertTrue((state / "foreign").exists())
        self.assertEqual((unknown / "voice.dat").read_bytes(), b"possible original")
        self.assertIn("Сохранены файлы без журнала", notes)

    def test_only_existing_dlc_files_are_replaced(self):
        installed_dlc = self.game / "dlc1/voice.dat"
        installed_dlc.parent.mkdir()
        installed_dlc.write_bytes(b"original DLC")
        package = self.package({"voice.dat": b"dub", "dlc1/voice.dat": b"dub DLC",
                                "dlc2/voice.dat": b"dub DLC"})
        package["optionalPaths"] = ["dlc1/voice.dat", "dlc2/voice.dat"]
        self.install(package)
        self.assertEqual(installed_dlc.read_bytes(), b"dub DLC")
        self.assertFalse((self.game / "dlc2").exists())
        self.uninstall()
        self.assertEqual(installed_dlc.read_bytes(), b"original DLC")

    def test_switch_replaces_variant_and_uninstall_restores_baseline(self):
        original_inode = self.original.stat().st_ino
        self.install(self.package({"voice.dat": b"first", "first.dat": b"only in first"}))
        second = self.package({"voice.dat": b"second", "second.dat": b"only in second"})
        second["version"] = "1.2"
        with patch("src.backend.voiceovers.copy_atomic") as copy:
            self.installer.switch("123", self.game, "42", second, "1.1")
            copy.assert_not_called()
        self.assertEqual((self.root / "state/123/backup/voice.dat").stat().st_ino, original_inode)
        self.assertEqual(self.original.read_bytes(), b"second")
        self.assertFalse((self.game / "first.dat").exists())
        self.assertFalse(self.installer.pending_switch("123"))
        self.installer.toggle("123", self.game, "42", None, "1.2")
        self.assertEqual(self.original.read_bytes(), b"original sound")
        self.assertFalse((self.game / "second.dat").exists())

    def test_bad_switch_download_keeps_previous_variant(self):
        self.install(self.package({"voice.dat": b"first"}))
        second = self.package({"voice.dat": b"second"})
        second.update(version="1.2", sha256="0" * 64)
        with self.assertRaises(ValueError):
            self.installer.switch("123", self.game, "42", second, "1.1")
        self.assertEqual(self.original.read_bytes(), b"first")
        self.assertEqual(self.installer.read("123")["version"], "1.1")

    def test_download_retries_transient_errors_and_uses_next_mirror(self):
        package = self.package({"voice.dat": b"first"})
        payload = self.archive.read_bytes()
        self.archive.unlink()
        package["urls"] = ["https://old.example/archive.zip", "https://new.example/archive.zip"]
        response = io.BytesIO(payload)
        response.status = 200
        response.headers = Message()
        response.headers["Content-Type"] = "application/zip"
        retry = Message()
        retry["Retry-After"] = "0"
        destination = self.root / "download.zip"
        from src.backend.downloads import DownloadJob
        job = DownloadJob("123", "test/1.1", Mock())
        with patch("src.backend.downloads.build_opener") as opener:
            opener.return_value.open.side_effect = [
                HTTPError(package["urls"][0], 429, "limit", retry, None),
                HTTPError(package["urls"][0], 404, "gone", Message(), None),
                response,
            ]
            get_archive(package, self.local, destination, job)
            self.assertEqual(opener.return_value.open.call_count, 3)
        self.assertTrue(any("повтор через 0" in event["message"] for event in job.status()["events"]))
        self.assertEqual(destination.read_bytes(), payload)

    def test_failed_switch_retains_previous_variant_and_backup(self):
        self.install(self.package({"voice.dat": b"first"}))
        second = self.package({"voice.dat": b"second", "../outside": b"bad path"})
        second["version"] = "1.2"
        with self.assertRaises(ValueError):
            self.installer.switch("123", self.game, "42", second, "1.1")
        self.assertEqual(self.original.read_bytes(), b"first")
        self.uninstall()
        self.assertEqual(self.original.read_bytes(), b"original sound")

    def test_interrupted_switch_restores_previous_variant(self):
        self.install(self.package({"voice.dat": b"first"}))
        second = self.package({"voice.dat": b"second"})
        second["version"] = "1.2"
        with patch.object(self.installer, "toggle", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.installer.switch("123", self.game, "42", second, "1.1")
        self.assertTrue(self.installer.pending_switch("123"))
        self.installer.recover_switch("123", self.game, "42")
        self.assertEqual(self.original.read_bytes(), b"first")
        self.assertEqual(self.installer.read("123")["version"], "1.1")
        self.uninstall()
        self.assertEqual(self.original.read_bytes(), b"original sound")

    def test_interrupted_switch_between_file_moves_recovers_previous_variant(self):
        from src.backend.voiceovers import move_atomic

        self.install(self.package({"voice.dat": b"first"}))
        second = self.package({"voice.dat": b"second"})
        second["version"] = "1.2"

        def interrupt(source, destination, mode):
            if destination == self.original and source.parent.name == "backup":
                raise KeyboardInterrupt()
            move_atomic(source, destination, mode)

        with patch("src.backend.voiceovers.move_atomic", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.installer.switch("123", self.game, "42", second, "1.1")
        self.assertFalse(self.original.exists())
        self.assertTrue(self.installer.pending_switch("123"))
        self.installer.recover_switch("123", self.game, "42")
        self.assertEqual(self.original.read_bytes(), b"first")
        self.uninstall()
        self.assertEqual(self.original.read_bytes(), b"original sound")

    def test_failure_rolls_back_changes(self):
        package = self.package({"voice.dat": b"dub", "addon/track.dat": b"extra"})
        from src.backend.voiceovers import move_atomic

        def fail_second_file(source, destination, mode):
            if destination == self.game / "addon/track.dat":
                raise OSError("simulated write failure")
            move_atomic(source, destination, mode)

        with patch("src.backend.voiceovers.move_atomic", side_effect=fail_second_file):
            with self.assertRaises(OSError):
                self.install(package)
        self.assertEqual(self.original.read_bytes(), b"original sound")
        self.assertIsNone(self.installer.read("123"))

    def test_startup_interruption_is_recoverable(self):
        package = self.package({"voice.dat": b"dub", "addon/track.dat": b"extra"})
        from src.backend.voiceovers import move_atomic

        def interrupt(source, destination, mode):
            if destination == self.game / "addon/track.dat":
                raise KeyboardInterrupt
            move_atomic(source, destination, mode)

        with patch("src.backend.voiceovers.move_atomic", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.install(package)
        self.assertEqual(self.installer.read("123")["phase"], "installing")
        self.uninstall()
        self.assertEqual(self.original.read_bytes(), b"original sound")

    def test_zip_paths_and_hash_are_validated_before_mutation(self):
        with self.assertRaises(ValueError):
            self.install(self.package({"voice.dat": b"dub", "../outside": b"bad path"}))
        package = self.package({"voice.dat": b"dub"})
        package["sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            self.install(package)
        self.assertEqual(self.original.read_bytes(), b"original sound")
        self.assertFalse((self.root / "outside").exists())

    def test_executables_are_rejected_before_game_changes(self):
        package = self.package({"voice.dat": b"dub", "tools/SETUP.EXE": b"executable"})
        with self.assertRaisesRegex(ValueError, "готовые игровые данные"):
            self.install(package)
        self.assertEqual(self.original.read_bytes(), b"original sound")
        self.assertFalse((self.game / "tools").exists())

    def test_steam_finds_game_on_secondary_library(self):
        steamapps = self.root / ".local/share/Steam/steamapps"
        steamapps.mkdir(parents=True)
        external = self.root / "secondary"
        game = external / "steamapps/common/Test Game"
        game.mkdir(parents=True)
        (steamapps / "libraryfolders.vdf").write_text(
            f'"libraryfolders" {{ "1" {{ "path" "{external.as_posix()}" }} }}',
            encoding="utf-8",
        )
        (external / "steamapps/appmanifest_123.acf").write_text(
            '"AppState" { "appid" "123" "installdir" "Test Game" "buildid" "42" }',
            encoding="utf-8",
        )
        self.assertEqual(steam_games(self.root), {"123": (game.resolve(), "42")})
