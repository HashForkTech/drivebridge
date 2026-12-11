import json
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from drivebridge.setup import find_setup_downloads, read_desktop_credentials


class CredentialsSetupTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.downloads = Path(temporary.name)

    def credentials_file(self, name, project="test-drive-123"):
        path = self.downloads / name
        path.write_text(json.dumps({
            "installed": {
                "project_id": project,
                "client_id": "test-client.apps.googleusercontent.com",
                "client_secret": "fixture-only",
            },
        }), encoding="utf-8")
        return path

    def test_detects_new_google_download_and_opens_its_project(self):
        older = self.credentials_file("client_secret_existing.json")
        cutoff = older.stat().st_ctime_ns + 1
        self.credentials_file("oauth-from-other-app.json")
        (self.downloads / "client_secret_partial.json").write_text("{", encoding="utf-8")
        (self.downloads / "client_secret_symlink.json").symlink_to(older)
        fresh = self.credentials_file("client_secret_google.json")
        original_time = older.stat().st_mtime_ns
        # A browser can move a file into Downloads with an older modification time.
        os.utime(fresh, ns=(original_time, original_time))

        matches = find_setup_downloads(self.downloads, cutoff)
        self.assertEqual(len(matches), 1)
        self.assertEqual(
            matches[0].drive_api_url,
            "https://console.cloud.google.com/apis/library/drive.googleapis.com?project=test-drive-123",
        )
        self.assertNotIn("fixture-only", repr(matches[0]))

    def test_import_with_no_project_hint_and_ambiguous_downloads(self):
        first = self.credentials_file("client_secret_one.json", project=None)
        self.credentials_file("client_secret_two.json", project="second-drive")
        self.assertEqual(len(find_setup_downloads(self.downloads, 0)), 2)
        credentials = read_desktop_credentials(first)
        self.assertIsNone(credentials.project_id)
        self.assertNotIn("?", credentials.drive_api_url)

    def test_web_oauth_file_is_rejected(self):
        path = self.downloads / "web.json"
        path.write_text('{"web":{}}', encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "valid Desktop app credentials"):
            read_desktop_credentials(path)


class PackageSetupTest(unittest.TestCase):
    def setUp(self):
        installer = Path(__file__).resolve().parents[1] / "packaging" / "setup-drivebridge"
        self.install = runpy.run_path(str(installer))["install"]
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.package = self.home / "drivebridge_0.2.0_all.deb"

    def run_setup(self, rclone_version, *, packagekit_available):
        installed = {"drivebridge": "0.1.0", "rclone": rclone_version}
        download = Mock(return_value=self.home / "rclone.deb")

        def finish_install():
            installed["rclone"] = "1.76.1"
            installed["drivebridge"] = "0.2.0"

        def packagekit(packages):
            if packagekit_available:
                finish_install()
            return packagekit_available

        def run_command(args, **options):
            if args[0] == "sudo":
                finish_install()
            return Mock(returncode=0)

        packagekit_call = Mock(side_effect=packagekit)
        subprocess_run = Mock(side_effect=run_command)
        with patch.dict(self.install.__globals__, {
            "download_rclone": download,
            "installed_version": installed.get,
            "version_at_least": lambda version, minimum: version is not None
            and tuple(map(int, version.split("."))) >= tuple(map(int, minimum.split("."))),
            "install_with_packagekit": packagekit_call,
        }), patch("pathlib.Path.home", return_value=self.home), patch("subprocess.run", subprocess_run):
            self.install(self.package, "0.2.0")
        return download, packagekit_call, subprocess_run

    def test_old_rclone_is_installed_with_drive_bridge_then_user_daemon_reloads(self):
        download, packagekit_call, cli = self.run_setup("1.60.1", packagekit_available=True)
        download.assert_called_once()
        packagekit_call.assert_called_once_with([self.home / "rclone.deb", self.package])
        cli.assert_called_once_with(["systemctl", "--user", "daemon-reload"], check=True)

    def test_compatible_rclone_is_reused_and_apt_is_the_fallback(self):
        download, packagekit_call, cli = self.run_setup("1.76.1", packagekit_available=False)
        download.assert_not_called()
        packagekit_call.assert_called_once_with([self.package])
        self.assertEqual(cli.call_args_list[0].args, (["sudo", "apt-get", "install", str(self.package)],))
        self.assertEqual(cli.call_args_list[1].args, (["systemctl", "--user", "daemon-reload"],))
