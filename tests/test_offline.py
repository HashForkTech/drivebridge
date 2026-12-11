import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from drivebridge.offline import OfflineSyncError, Pin, sync_offline


class OfflineMirrorTest(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        root = Path(sandbox.name)
        self.cloud = root / "drive"
        self.cloud.mkdir()
        self.mirror = root / "Drive Offline"
        self.state = root / "state"
        self.recovery = self.state / "offline-recovery"
        self.remote = f":local:{self.cloud}"
        self.binary = os.environ.get("DRIVEBRIDGE_TEST_RCLONE")

    @staticmethod
    def write(root, name, data):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def run_rclone(self, arguments):
        if self.binary:
            result = subprocess.run([self.binary, "--config", "/dev/null", *arguments], capture_output=True, text=True)
            if result.returncode:
                raise RuntimeError(result.stderr)
            return result.stdout
        command, argument, *extra = arguments
        path = Path(argument.removeprefix(":local:"))
        if command == "lsjson":
            if not path.is_dir():
                raise RuntimeError("Drive directory unavailable")
            members = path.rglob("*") if "--recursive" in extra else path.iterdir()
            return json.dumps([
                {
                    "Path": item.relative_to(path).as_posix(),
                    "IsDir": item.is_dir(),
                    "ID": str(item.stat().st_ino),
                    "Hashes": {} if item.is_dir() else {"MD5": hashlib.md5(item.read_bytes()).hexdigest()},
                }
                for item in members
            ])
        if command == "mkdir":
            path.mkdir(parents=True, exist_ok=True)
        elif command == "copyto":
            target = Path(extra[0].removeprefix(":local:"))
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        else:
            self.fail(f"Unexpected rclone command: {command}")
        return ""

    def sync(self, *pins, run=None):
        return sync_offline(pins, self.mirror, self.state, run or self.run_rclone, self.remote)

    def test_folder_and_individual_file_fetch_then_sync_both_ways(self):
        self.write(self.cloud, "Reports/2026/january.txt", b"January")
        self.write(self.cloud, "Individual.docx", b"Individual")
        self.write(self.cloud, "Unselected.txt", b"Unselected")
        pins = (Pin("Reports", True), Pin("Individual.docx", False))

        self.assertEqual(self.sync(*pins).downloaded, 2)
        self.assertFalse((self.mirror / "Unselected.txt").exists())
        self.write(self.cloud, "Reports/2026/january.txt", b"Changed online")
        self.write(self.mirror, "Individual.docx", b"Changed locally")
        self.write(self.mirror, "Reports/2027/january.txt", b"New local file")
        (self.mirror / "Reports" / "Empty directory").mkdir()
        self.write(self.mirror, "Reports/.~lock.Report.odt#", b"office temporary file")

        result = self.sync(*pins)
        self.assertEqual((result.downloaded, result.uploaded), (1, 2))
        self.assertEqual((self.mirror / "Reports/2026/january.txt").read_bytes(), b"Changed online")
        self.assertEqual((self.cloud / "Reports/2027/january.txt").read_bytes(), b"New local file")
        self.assertEqual((self.cloud / "Individual.docx").read_bytes(), b"Changed locally")
        self.assertTrue((self.cloud / "Reports/Empty directory").is_dir())
        self.assertFalse((self.cloud / "Reports/.~lock.Report.odt#").exists())
        clean = self.sync(*pins)
        self.assertEqual((clean.downloaded, clean.uploaded), (0, 0))

    def test_conflict_recovers_local_edit_and_keeps_drive_revision(self):
        pin = Pin("Draft.txt", False)
        self.write(self.cloud, pin.path, b"Original")
        self.sync(pin)
        self.write(self.cloud, pin.path, b"Cloud edit")
        self.write(self.mirror, pin.path, b"Local edit")

        result = self.sync(pin)
        self.assertEqual((result.conflicts, result.uploaded), (1, 0))
        self.assertEqual((self.mirror / pin.path).read_bytes(), b"Cloud edit")
        self.assertEqual([item.read_bytes() for item in self.recovery.glob("*/Draft.txt")], [b"Local edit"])

    def test_local_delete_restores_and_cloud_delete_is_recoverable(self):
        pin = Pin("Reports", True)
        self.write(self.cloud, "Reports/Present.txt", b"Restore")
        self.write(self.cloud, "Reports/Sub/Removed.txt", b"Recover")
        self.sync(pin)
        (self.mirror / "Reports/Present.txt").unlink()
        (self.cloud / "Reports/Sub/Removed.txt").unlink()
        (self.cloud / "Reports/Sub").rmdir()

        result = self.sync(pin)
        self.assertEqual((result.downloaded, result.recovered), (1, 1))
        self.assertEqual((self.mirror / "Reports/Present.txt").read_bytes(), b"Restore")
        self.assertFalse((self.mirror / "Reports/Sub").exists())
        self.assertFalse((self.cloud / "Reports/Sub").exists())
        self.assertEqual(next(self.recovery.glob("*/Reports/Sub/Removed.txt")).read_bytes(), b"Recover")

    def test_pin_replaced_without_intermediate_sync_keeps_unrelated_work_private(self):
        self.write(self.cloud, "Reports/Draft.txt", b"Drive")
        self.sync(Pin("Reports", True, "first"))
        self.write(self.mirror, "Reports/Draft.txt", b"Local edit while unpinned")
        self.write(self.mirror, "Reports/Personal/Notes.txt", b"Unrelated")

        result = self.sync(Pin("Reports", True, "second"))
        self.assertEqual((result.recovered, result.conflicts, result.uploaded), (1, 1, 0))
        self.assertEqual((self.cloud / "Reports/Draft.txt").read_bytes(), b"Drive")
        self.assertFalse((self.cloud / "Reports/Personal").exists())
        self.assertEqual(next(self.recovery.glob("*/Reports/Personal/Notes.txt")).read_bytes(), b"Unrelated")
        self.assertEqual(self.sync(Pin("Reports", True, "second")).uploaded, 0)

    def test_failed_listing_and_missing_pin_leave_the_mirror_available(self):
        pin = Pin("Report.txt", False)
        self.write(self.cloud, pin.path, b"Offline contents")
        self.sync(pin)
        (self.cloud / pin.path).unlink()

        def disconnected(_):
            raise RuntimeError("Network disconnected")

        with self.assertRaisesRegex(RuntimeError, "Network disconnected"):
            self.sync(pin, run=disconnected)
        self.assertEqual((self.mirror / pin.path).read_bytes(), b"Offline contents")
        self.assertEqual(self.sync(pin).missing, 1)
        self.assertEqual((self.mirror / pin.path).read_bytes(), b"Offline contents")

    def test_changed_download_does_not_overwrite_last_offline_copy(self):
        pin = Pin("Report.txt", False)
        self.write(self.cloud, pin.path, b"Original")
        self.sync(pin)
        self.write(self.cloud, pin.path, b"Listed version")

        def superseded(arguments):
            if arguments[0] == "copyto":
                self.write(self.cloud, pin.path, b"Changed after listing")
            return self.run_rclone(arguments)

        with self.assertRaisesRegex(OfflineSyncError, "changed while downloading"):
            self.sync(pin, run=superseded)
        self.assertEqual((self.mirror / pin.path).read_bytes(), b"Original")
        self.assertEqual(self.sync(pin).downloaded, 1)

    def test_symlink_inside_a_pinned_folder_is_not_followed(self):
        pin = Pin("Reports", True)
        self.write(self.cloud, "Reports/Present.txt", b"Cloud")
        self.sync(pin)
        source = self.write(self.state, "outside.txt", b"Private outside data")
        (self.mirror / "Reports/Outside.txt").symlink_to(source)

        self.assertEqual(self.sync(pin).skipped, 1)
        self.assertFalse((self.cloud / "Reports/Outside.txt").exists())
        self.assertEqual(source.read_bytes(), b"Private outside data")

    def test_pin_path_must_stay_inside_mirror(self):
        for path in ("", "/absolute", "..", "folder/../outside", "folder//item"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                Pin(path, False)
