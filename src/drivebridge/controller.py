"""Manage the user's Drive credentials, background services, and offline selections."""

import configparser
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4

from .offline import Pin, sync_offline
from .setup import DesktopCredentials, read_desktop_credentials


REMOTE = "gdrive:"
MOUNT_UNIT = "drivebridge-mount.service"
SYNC_UNIT = "drivebridge-offline.service"
SYNC_TIMER = "drivebridge-offline.timer"
MIN_RCLONE = (1, 68, 0)
AUTH_URL = "https://www.googleapis.com/drive/v3/about?fields=user(permissionId)"


class RcloneError(RuntimeError):
    def __init__(self, message: str, returncode: int):
        super().__init__(message)
        self.returncode = returncode


@dataclass(frozen=True)
class Entry:
    name: str
    path: str
    is_dir: bool


@dataclass(frozen=True)
class Status:
    authorized: bool
    connected: bool
    autostart: bool
    pending_uploads: int | None
    message: str | None
    offline_message: str | None


def _app_dir(variable: str, default: Path) -> Path:
    candidate = Path(os.environ.get(variable) or default)
    return (candidate if candidate.is_absolute() else default) / "drivebridge"


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if path.is_symlink() or not path.is_dir() or info.st_uid != os.getuid():
        raise RuntimeError(f"Expected a directory owned by you at {path}.")
    path.chmod(0o700)


def _atomic_write(path: Path, contents: str) -> None:
    output = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(output.name)
    try:
        with output:
            output.write(contents)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _read_ini(path: Path) -> configparser.ConfigParser:
    config = configparser.ConfigParser(interpolation=None)
    config.read(path, encoding="utf-8")
    return config


def _valid_path(path: str) -> bool:
    return bool(path) and "\x00" not in path and all(
        part not in ("", ".", "..") for part in path.split("/")
    )


def _systemd(*args: str, check: bool = True, timeout: int = 100) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["systemctl", "--user", *args], capture_output=True, text=True, timeout=timeout, check=False
    )
    if check and result.returncode:
        message = result.stderr.strip()
        if "bus" in message and ("connect" in message or "transport" in message):
            raise RuntimeError("Start Drive Bridge from your signed-in Ubuntu desktop session.")
        if "not found" in message or "does not exist" in message:
            raise RuntimeError("Install the Drive Bridge package to add its background services.")
        raise RuntimeError(message or "Ubuntu could not start the Drive Bridge service.")
    return result


def _mount_entry(path: Path) -> tuple[str, str] | None:
    def unescape(value: str) -> str:
        return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)

    found = None
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape").splitlines():
        mount, separator, filesystem = line.partition(" - ")
        if separator and unescape(mount.split()[4]) == str(path):
            kind, source, _options = filesystem.split(maxsplit=2)
            found = (kind, unescape(source))
    return found


class Controller:
    def __init__(self, home: Path | None = None, rclone: str | None = None):
        home = home if home is not None else Path.home()
        self.mount_path = home / "GoogleDrive"
        self.offline_path = home / "GoogleDrive Offline"
        self.config_dir = _app_dir("XDG_CONFIG_HOME", home / ".config")
        self.state_dir = _app_dir("XDG_STATE_HOME", home / ".local" / "state")
        self.cache_dir = _app_dir("XDG_CACHE_HOME", home / ".cache") / "mount"
        self.runtime_dir = _app_dir("XDG_RUNTIME_DIR", Path(f"/run/user/{os.getuid()}"))
        self.config_path = self.config_dir / "rclone.conf"
        self.pins_path = self.config_dir / "offline-pins.json"
        self.offline_status_path = self.state_dir / "offline-status.json"
        self.rc_socket = self.runtime_dir / "rclone.sock"
        self.rclone = rclone or "rclone"

    @contextmanager
    def _lock(self, name: str, *, wait: bool = True):
        _private_dir(self.config_dir)
        with (self.config_dir / name).open("a", encoding="utf-8") as lock:
            mode = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(lock, mode)
            yield

    def _rclone(
        self, args: list[str], *, config: Path | None = None,
        input_text: str | None = None, timeout: int | None = None,
    ) -> str:
        try:
            result = subprocess.run(
                [self.rclone, "--config", str(config or self.config_path), *args],
                input=input_text, stdin=subprocess.DEVNULL if input_text is None else None,
                timeout=timeout, capture_output=True, text=True, check=False,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("Install rclone 1.68 or newer to connect to Google Drive.") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("The Drive request timed out. Check your connection and try again.") from exc
        if result.returncode:
            lines = result.stderr.strip().splitlines()
            message = lines[-1] if lines else "rclone could not complete the Drive request."
            raise RcloneError(message, result.returncode)
        return result.stdout

    def _check_rclone(self) -> None:
        version = self._rclone(["version"], timeout=10)
        match = re.search(r"^rclone v(\d+)\.(\d+)\.(\d+)", version)
        if not match or tuple(map(int, match.groups())) < MIN_RCLONE:
            raise RuntimeError("Install rclone 1.68 or newer to connect to Google Drive.")

    def _authorized(self) -> bool:
        return bool(_read_ini(self.config_path).get("gdrive", "token", fallback=""))

    def status(self) -> Status:
        authorized = self._authorized()
        services = _systemd(
            "show", MOUNT_UNIT, SYNC_UNIT, SYNC_TIMER,
            "--property=Id,ActiveState,UnitFileState,Result", check=False, timeout=8,
        )
        units = {}
        for block in services.stdout.strip().split("\n\n"):
            values = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            units[values.get("Id")] = values
        mount = units.get(MOUNT_UNIT, {})
        timer = units.get(SYNC_TIMER, {})
        job = units.get(SYNC_UNIT, {})
        autostart = mount.get("UnitFileState") == timer.get("UnitFileState") == "enabled"
        connected = mount.get("ActiveState") in ("active", "deactivating") and self._is_our_mount()
        pending = None
        message = None
        if connected:
            try:
                stats = json.loads(self._rclone(
                    ["rc", "--unix-socket", str(self.rc_socket), "vfs/stats"], timeout=3
                ))["diskCache"]
                pending = stats["uploadsQueued"] + stats["uploadsInProgress"]
                if stats.get("outOfSpace"):
                    message = "The local cache is out of space. Free disk space to resume uploads."
                elif stats.get("erroredFiles"):
                    message = "Some uploads are waiting to retry. Check your connection and Drive space."
            except (RuntimeError, ValueError, KeyError, TypeError):
                message = "Upload status is temporarily unavailable."
        elif mount.get("ActiveState") == "failed" or mount.get("Result") not in (None, "success"):
            message = "The drive could not mount. Try connecting again or sign in again."
        elif mount.get("ActiveState") == "activating":
            message = "Connecting to Google Drive…"
        elif authorized and not mount and services.returncode:
            message = "Drive Bridge background services are unavailable in this session."
        return Status(authorized, connected, autostart, pending, message, self._offline_message(job))

    def _offline_message(self, job: dict) -> str | None:
        pins = self.get_pins()
        if not pins:
            return None
        if job.get("ActiveState") in ("active", "activating"):
            return "Syncing offline files…"
        report = _read_json(self.offline_status_path, {})
        if report.get("pins") != [asdict(pin) for pin in pins]:
            return "Waiting for the selected files to sync."
        if "error" in report:
            return f"Offline sync paused. {report['error']}"
        if report.get("syncing"):
            return "The last offline sync was interrupted. Sync again to finish."
        return report.get("summary") or "Waiting for the first offline sync."

    def connect(self, credentials: Path | DesktopCredentials | None = None) -> None:
        self._check_rclone()
        _systemd("daemon-reload")
        with self._lock("session.lock"):
            first_connection = not self._authorized()
            if first_connection or credentials is not None:
                self._authorize(credentials)
            if first_connection:
                _systemd("enable", MOUNT_UNIT, SYNC_TIMER)
            _systemd("start", MOUNT_UNIT, SYNC_TIMER)
            self._bookmark(self.mount_path, "Google Drive")
            if self.get_pins():
                self.sync_offline()

    def reauthorize(self, credentials: Path | None = None) -> None:
        self._check_rclone()
        _systemd("daemon-reload")
        with self._lock("session.lock"):
            self._authorize(credentials)
            _systemd("start", MOUNT_UNIT, SYNC_TIMER)
            if self.get_pins():
                self.sync_offline()

    def disconnect(self) -> None:
        with self._lock("session.lock"):
            _systemd("stop", SYNC_TIMER)
            _systemd("stop", SYNC_UNIT, MOUNT_UNIT)

    def set_autostart(self, enabled: bool) -> None:
        with self._lock("session.lock"):
            _systemd("daemon-reload")
            _systemd("enable" if enabled else "disable", MOUNT_UNIT, SYNC_TIMER)

    def _authorize(self, credentials: Path | DesktopCredentials | None) -> None:
        existing = _read_ini(self.config_path)
        if credentials is None:
            try:
                client_id = existing["gdrive"]["client_id"]
                client_secret = existing["gdrive"]["client_secret"]
            except KeyError as exc:
                raise RuntimeError("Choose the Desktop app credentials JSON from Google Cloud.") from exc
        else:
            if isinstance(credentials, Path):
                credentials = read_desktop_credentials(credentials)
            client_id, client_secret = credentials.client_id, credentials.client_secret
        account_file = self.config_dir / "account"
        auth_config = configparser.ConfigParser(interpolation=None)
        auth_config["gdrive"] = {
            "type": "drive",
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": "drive",
            "export_formats": "link.html",
            "use_trash": "true",
        }
        with tempfile.TemporaryDirectory(prefix="oauth-", dir=self.config_dir) as temp_dir:
            staged = Path(temp_dir) / "rclone.conf"
            with staged.open("w", encoding="utf-8") as config:
                auth_config.write(config)
            staged.chmod(0o600)
            try:
                self._rclone(
                    ["config", "reconnect", REMOTE], config=staged, input_text="y\nn\n", timeout=300
                )
            except RcloneError:
                raise RuntimeError(
                    "Google sign-in did not finish. Check that your Desktop client is in Personal mode, "
                    "then try again."
                ) from None
            account = self._account(staged)
            saved_account = account_file.read_text(encoding="utf-8").strip() if account_file.exists() else None
            if saved_account is not None and saved_account != account:
                raise RuntimeError("Sign in with the same Google account to keep your existing files connected.")
            self._prepare_refresh_token(staged, existing, saved_account is not None)
            was_running = self._is_our_mount()
            if was_running or self._authorized():
                _systemd("stop", SYNC_TIMER)
                _systemd("stop", SYNC_UNIT, MOUNT_UNIT)
            try:
                with self._lock("offline.lock"):
                    _atomic_write(account_file, account + "\n")
                    staged.replace(self.config_path)
            except OSError:
                if was_running:
                    _systemd("start", MOUNT_UNIT, SYNC_TIMER, check=False)
                raise

    @staticmethod
    def _account(config: Path) -> str:
        try:
            token = json.loads(_read_ini(config)["gdrive"]["token"])
            request = Request(AUTH_URL, headers={"Authorization": f"Bearer {token['access_token']}"})
            with urlopen(request, timeout=20) as response:
                identity = json.load(response)["user"]["permissionId"]
            return hashlib.sha256(identity.encode("utf-8")).hexdigest()
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise RuntimeError(
                "Drive could not verify this account. Check your connection and enable the Google Drive API "
                "in your Google Cloud project."
            ) from exc

    @staticmethod
    def _prepare_refresh_token(
        path: Path, existing: configparser.ConfigParser, same_account: bool
    ) -> None:
        staged = _read_ini(path)
        token = json.loads(staged["gdrive"]["token"])
        if token.get("refresh_token"):
            return
        if same_account and staged["gdrive"]["client_id"] == existing.get("gdrive", "client_id", fallback=""):
            previous = json.loads(existing.get("gdrive", "token", fallback="{}"))
            if previous.get("refresh_token"):
                token["refresh_token"] = previous["refresh_token"]
                staged["gdrive"]["token"] = json.dumps(token)
                with path.open("w", encoding="utf-8") as stream:
                    staged.write(stream)
                return
        raise RuntimeError(
            "Google did not grant background access. Remove the app's access from your Google Account "
            "and sign in again."
        )

    def _is_our_mount(self) -> bool:
        entry = _mount_entry(self.mount_path)
        return entry is not None and entry[0].startswith("fuse.") and entry[1] == "drivebridge"

    def _bookmark(self, path: Path, label: str) -> None:
        bookmark_path = self.config_dir.parent / "gtk-3.0" / "bookmarks"
        try:
            bookmark_path.parent.mkdir(parents=True, exist_ok=True)
            lines = bookmark_path.read_text(encoding="utf-8").splitlines() if bookmark_path.exists() else []
            uri = path.as_uri()
            if not any(line.split(" ", 1)[0] == uri for line in lines):
                _atomic_write(bookmark_path, "\n".join([*lines, f"{uri} {label}"]) + "\n")
        except OSError:
            pass  # A file manager bookmark is optional; the filesystem path is still available.

    def mount(self) -> None:
        self._check_rclone()
        if not self._authorized():
            raise RuntimeError("Connect a Google account in Drive Bridge first.")
        current = _mount_entry(self.mount_path)
        if current is not None:
            if not self._is_our_mount():
                raise RuntimeError(f"Another filesystem is mounted at {self.mount_path}.")
            try:
                self.mount_path.stat()
            except OSError as exc:
                if exc.errno != errno.ENOTCONN:
                    raise
                subprocess.run(["fusermount3", "-u", str(self.mount_path)], check=True)
            else:
                raise RuntimeError("Google Drive is already mounted.")
        if self.mount_path.is_symlink():
            raise RuntimeError(f"The mount folder must be a regular directory at {self.mount_path}.")
        self.mount_path.mkdir(mode=0o700, exist_ok=True)
        if any(self.mount_path.iterdir()):
            raise RuntimeError(f"Move the existing files out of {self.mount_path} before mounting Drive.")
        _private_dir(self.cache_dir)
        _private_dir(self.runtime_dir)
        if self.rc_socket.is_socket():
            self.rc_socket.unlink()
        executable = shutil.which(self.rclone)
        if executable is None:
            raise RuntimeError("Install rclone 1.68 or newer to connect to Google Drive.")
        args = [
            executable, "--config", str(self.config_path), "mount", REMOTE, str(self.mount_path),
            "--devname", "drivebridge", "--cache-dir", str(self.cache_dir), "--vfs-cache-mode", "full",
            "--vfs-cache-max-size", "10G", "--vfs-cache-min-free-space", "1G",
            "--vfs-cache-max-age", "24h", "--vfs-write-back", "5s",
            "--dir-cache-time", "5m", "--poll-interval", "1m", "--umask", "077",
            "--rc", "--rc-addr", f"unix://{self.rc_socket}",
        ]
        os.execv(executable, args)

    def browse(self, folder: str) -> list[Entry]:
        if folder and not _valid_path(folder):
            raise ValueError("Choose a folder inside My Drive.")
        rows = json.loads(self._rclone(
            ["lsjson", REMOTE + folder, "--drive-skip-shortcuts", "--drive-skip-gdocs", "--no-mimetype"],
            timeout=40,
        ))
        names = Counter(row["Name"] for row in rows)
        entries = []
        for row in rows:
            name = row["Name"]
            if names[name] != 1 or "/" in name or not _valid_path(name):
                continue
            path = f"{folder}/{name}" if folder else name
            entries.append(Entry(name, path, row["IsDir"]))
        return sorted(entries, key=lambda entry: (not entry.is_dir, entry.name.casefold(), entry.name))

    def get_pins(self) -> list[Pin]:
        return [Pin(**record) for record in _read_json(self.pins_path, [])]

    def set_pin(self, path: str, is_dir: bool, enabled: bool) -> None:
        if not _valid_path(path):
            raise ValueError("Choose a file or folder inside My Drive.")
        with self._lock("pins.lock"):
            pins = {pin.path: pin for pin in self.get_pins()}
            if enabled:
                self._prepare_offline_dir()
                if path not in pins or pins[path].is_dir != is_dir:
                    pins[path] = Pin(path, is_dir, uuid4().hex)
            else:
                pins.pop(path, None)
            values = [asdict(pin) for pin in sorted(pins.values(), key=lambda pin: pin.path)]
            _atomic_write(self.pins_path, json.dumps(values, ensure_ascii=False) + "\n")
        if enabled:
            self._bookmark(self.offline_path, "Google Drive Offline")
            if self._authorized() and _systemd("is-active", SYNC_TIMER, check=False).returncode == 0:
                _systemd("start", "--no-block", SYNC_UNIT, check=False)

    def _prepare_offline_dir(self) -> None:
        marker = self.config_dir / "offline-folder"
        _private_dir(self.offline_path)
        if not marker.exists():
            if any(self.offline_path.iterdir()):
                raise RuntimeError(f"Move the existing files out of {self.offline_path} before keeping files offline.")
            _atomic_write(marker, str(self.offline_path) + "\n")

    def sync_offline(self) -> None:
        if not self._authorized():
            raise RuntimeError("Connect your Google account before syncing offline files.")
        _systemd("start", "--no-block", SYNC_UNIT)

    def run_offline(self) -> None:
        if not self._authorized():
            return
        try:
            with self._lock("offline.lock", wait=False):
                self._run_offline()
        except BlockingIOError:
            return  # The systemd service or another invocation already owns the sync.

    def _run_offline(self) -> None:
        pins = self.get_pins()
        if not pins:
            return
        _private_dir(self.state_dir)
        self._prepare_offline_dir()
        report = {"pins": [asdict(pin) for pin in pins]}
        _atomic_write(self.offline_status_path, json.dumps({**report, "syncing": True}) + "\n")
        try:
            result = sync_offline(pins, self.offline_path, self.state_dir, self._rclone, REMOTE)
        except (OSError, RuntimeError, ValueError) as exc:
            _atomic_write(self.offline_status_path, json.dumps({**report, "error": str(exc)}) + "\n")
            raise
        summary = f"Last sync {datetime.now().strftime('%x %H:%M')} · {result.downloaded} downloaded, {result.uploaded} uploaded"
        if result.conflicts or result.recovered:
            summary += f" · Recovery copies in {self.state_dir / 'offline-recovery'}"
        if result.skipped:
            summary += f" · {result.skipped} skipped"
        if result.missing:
            summary += f" · {result.missing} missing from Drive"
        _atomic_write(self.offline_status_path, json.dumps({**report, "summary": summary}) + "\n")
