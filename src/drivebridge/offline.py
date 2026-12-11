"""Reconcile explicitly selected Drive paths with a persistent local mirror."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import uuid4


_STAGING = ".drivebridge-tmp-"
_STATE_FILE = "offline-index.json"
_SKIP_SHORTCUTS = "--drive-skip-shortcuts"


class OfflineSyncError(RuntimeError):
    """The mirror could not be reconciled safely."""


def _temporary_name(name: str) -> bool:
    return (
        name.startswith((_STAGING, ".goutputstream-", "~$"))
        or (name.startswith(".~lock.") and name.endswith("#"))
    )


def _relative_path(value: str) -> PurePosixPath:
    parts = value.split("/")
    if any(part in {"", ".", ".."} or "\x00" in part or part.startswith(_STAGING) for part in parts):
        raise ValueError(f"Invalid Drive path: {value!r}")
    return PurePosixPath(value)


@dataclass(frozen=True)
class Pin:
    path: str
    is_dir: bool
    generation: str = ""

    def __post_init__(self) -> None:
        _relative_path(self.path)


@dataclass
class SyncResult:
    downloaded: int = 0
    uploaded: int = 0
    conflicts: int = 0
    recovered: int = 0
    skipped: int = 0
    missing: int = 0


@dataclass(frozen=True)
class _RemoteEntry:
    is_dir: bool
    digest: str
    object_id: str

    @property
    def supported(self) -> bool:
        return "\t" not in self.object_id and (self.is_dir or bool(self.digest))


@dataclass(frozen=True)
class _LocalEntry:
    kind: str
    stamp: tuple[int, ...]


@dataclass(frozen=True)
class _SyncedFile:
    digest: str
    object_id: str
    stamp: tuple[int, ...]


def _covered(path: str, roots: set[str]) -> bool:
    while path:
        if path in roots:
            return True
        path = path.rpartition("/")[0]
    return False


class _Remote:
    def __init__(self, run: Callable[[list[str]], str], root: str) -> None:
        self.run = run
        self.root = root

    def spec(self, path: str) -> str:
        prefix = self.root if self.root.endswith((":", "/")) else self.root + "/"
        return prefix + path if path else self.root

    def listing(self, directory: str, *, recursive: bool = False) -> dict[str, _RemoteEntry | None]:
        args = ["lsjson", self.spec(directory), "--hash-type", "MD5"]
        if recursive:
            args.extend(["--recursive", _SKIP_SHORTCUTS])
        # In Drive, two objects can have the same name. None marks an ambiguous path.
        result: dict[str, _RemoteEntry | None] = {}
        try:
            entries = json.loads(self.run(args))
            if not isinstance(entries, list):
                raise ValueError("expected a list")
            for item in entries:
                try:
                    relative = _relative_path(item["Path"])
                except ValueError:
                    continue
                if any(_temporary_name(part) for part in relative.parts):
                    continue
                path = f"{directory}/{relative}" if directory else str(relative)
                hashes = item.get("Hashes") or {}
                digest = hashes.get("md5", hashes.get("MD5", "")).lower()
                entry = _RemoteEntry(item["IsDir"], digest, item.get("ID", ""))
                result[path] = entry if path not in result else None
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise OfflineSyncError(f"Could not read the Drive listing for {directory or '/'}") from error
        return result

    def locate(
        self, path: str, cache: dict[str, dict[str, _RemoteEntry | None]] | None = None,
    ) -> tuple[bool, _RemoteEntry | None]:
        """Check every ancestor to catch duplicate paths and folder shortcuts."""
        directory = ""
        parts = _relative_path(path).parts
        if cache is None:
            cache = {}
        for index, part in enumerate(parts):
            if directory not in cache:
                cache[directory] = self.listing(directory)
            child = f"{directory}/{part}" if directory else part
            listing = cache[directory]
            if child not in listing:
                return False, None
            entry = listing[child]
            if entry is None or not entry.supported:
                return True, None
            if index == len(parts) - 1:
                return True, entry
            if not entry.is_dir:
                return True, None
            directory = child
        raise AssertionError("empty Drive path")


def _local_entry(path: Path) -> _LocalEntry | None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    kind = "file" if stat.S_ISREG(metadata.st_mode) else "other"
    if stat.S_ISDIR(metadata.st_mode):
        kind = "dir"
    return _LocalEntry(kind, _stamp(metadata))


def _stamp(metadata: os.stat_result) -> tuple[int, ...]:
    return metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns


def _measure(path: Path, expected: _LocalEntry, copy_to: Path | None = None) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode) or _stamp(metadata) != expected.stamp:
            raise OfflineSyncError(f"File changed while checking it: {path.name}")
        if copy_to is not None:
            with copy_to.open("xb") as target:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    target.write(chunk)
                    digest.update(chunk)
                target.flush()
                os.fsync(target.fileno())
            os.utime(copy_to, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
        else:
            digest = hashlib.file_digest(source, lambda: digest)
        if _stamp(os.fstat(source.fileno())) != expected.stamp:
            raise OfflineSyncError(f"File changed while checking it: {path.name}")
    return digest.hexdigest()


class _Mirror:
    def __init__(self, root: Path, state_dir: Path) -> None:
        self.root = root
        self.recovery = state_dir / "offline-recovery"
        self.recovery_session: Path | None = None
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink() or not self.root.is_dir():
            raise OfflineSyncError("The offline folder must be a local directory")

    def path(self, relative: str, *, create_parents: bool = False) -> Path:
        base = self.root
        parts = _relative_path(relative).parts
        if self.root.is_symlink():
            raise OfflineSyncError("The offline folder has changed")
        for part in parts[:-1]:
            base = base / part
            entry = _local_entry(base)
            if entry is None and create_parents:
                base.mkdir(mode=0o700, exist_ok=True)
                entry = _local_entry(base)
            if entry is not None and entry.kind != "dir":
                raise OfflineSyncError(f"An offline path has an obstructed folder: {relative}")
        return base / parts[-1]

    def scan(self, pin: Pin) -> dict[str, _LocalEntry]:
        entries: dict[str, _LocalEntry] = {}
        target = self.path(pin.path)
        stack = [(pin.path, target)]
        while stack:
            relative, local_path = stack.pop()
            entry = _local_entry(local_path)
            if entry is None:
                continue
            entries[relative] = entry
            if pin.is_dir and entry.kind == "dir":
                with os.scandir(local_path) as children:
                    for child in children:
                        if not _temporary_name(child.name):
                            stack.append((f"{relative}/{child.name}", Path(child.path)))
        return entries

    def verify(self, relative: str, expected: _LocalEntry | None) -> Path:
        path = self.path(relative)
        if _local_entry(path) != expected:
            raise OfflineSyncError(f"Offline item changed during sync: {relative}")
        return path

    def preserve(self, relative: str, expected: _LocalEntry, digest: str) -> None:
        source = self.verify(relative, expected)
        if self.recovery_session is None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            self.recovery_session = self.recovery / f"{stamp}-{uuid4().hex[:12]}"
        destination = self.recovery_session / relative
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=_STAGING, dir=destination.parent) as staging:
            copy = Path(staging) / "copy"
            if _measure(source, expected, copy) != digest:
                raise OfflineSyncError(f"Offline item changed during sync: {relative}")
            os.replace(copy, destination)
        # Commit the recovery path before any caller removes the original.
        parent = destination.parent
        while True:
            descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            if parent == self.recovery.parent:
                break
            parent = parent.parent


def _load_index(path: Path) -> tuple[dict[str, _SyncedFile], set[str], set[Pin]]:
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.load(stream)
        if data["version"] != 1:
            raise ValueError("unrecognized index version")
        files = {
            str(_relative_path(name)): _SyncedFile(item["digest"], item["object_id"], tuple(item["stamp"]))
            for name, item in data["files"].items()
        }
        directories = {str(_relative_path(name)) for name in data["directories"]}
        return files, directories, {Pin(**item) for item in data.get("pins", [])}
    except FileNotFoundError:
        return {}, set(), set()
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise OfflineSyncError("The offline sync index could not be read") from error


def _save_index(path: Path, files: dict[str, _SyncedFile], directories: set[str], pins: list[Pin]) -> None:
    data = {
        "version": 1,
        "files": {name: vars(item) for name, item in files.items()},
        "directories": sorted(directories),
        "pins": [vars(pin) for pin in pins],
    }
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=True)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _download(
    remote: _Remote, mirror: _Mirror, path: str, entry: _RemoteEntry, local: _LocalEntry | None,
) -> _SyncedFile:
    target = mirror.path(path, create_parents=True)
    # Stage on the target filesystem so publishing the verified download is atomic.
    with tempfile.TemporaryDirectory(prefix=_STAGING, dir=target.parent) as staging:
        downloaded = Path(staging) / "download"
        remote.run(["copyto", remote.spec(path), str(downloaded), "--checksum", _SKIP_SHORTCUTS])
        content = _local_entry(downloaded)
        if content is None or content.kind != "file" or _measure(downloaded, content) != entry.digest:
            raise OfflineSyncError(f"Drive item changed while downloading: {path}")
        mirror.verify(path, local)
        os.replace(downloaded, target)
    installed = _local_entry(target)
    if installed is None or installed.stamp[:4] != content.stamp[:4]:
        raise OfflineSyncError(f"Offline item moved while downloading: {path}")
    return _SyncedFile(entry.digest, entry.object_id, installed.stamp)


def _upload(
    remote: _Remote,
    mirror: _Mirror,
    path: str,
    entry: _RemoteEntry | None,
    local: _LocalEntry,
    digest: str,
    state_dir: Path,
) -> _SyncedFile:
    source = mirror.verify(path, local)
    with tempfile.TemporaryDirectory(prefix=_STAGING, dir=state_dir) as staging:
        staged = Path(staging) / source.name
        if _measure(source, local, staged) != digest:
            raise OfflineSyncError(f"Offline item changed during sync: {path}")
        found, current = remote.locate(path)
        if found != (entry is not None) or current != entry:
            raise OfflineSyncError(f"Drive item changed before upload: {path}")
        options = ["--checksum"] if found else ["--checksum", "--immutable"]
        remote.run(["copyto", str(staged), remote.spec(path), *options, _SKIP_SHORTCUTS])
    found, uploaded = remote.locate(path)
    if not found or uploaded is None or uploaded.digest != digest:
        raise OfflineSyncError(f"Could not verify an upload to Drive: {path}")
    return _SyncedFile(digest, uploaded.object_id, local.stamp)


def sync_offline(
    pins: Iterable[Pin],
    mirror: Path,
    state_dir: Path,
    run_rclone: Callable[[list[str]], str],
    remote: str,
) -> SyncResult:
    """Sync regular files, keeping both versions when changes conflict.

    The caller serializes sync cycles. Removing a pin leaves any local copy in
    place. Local deletions never delete from Drive and are restored on sync.
    """
    configured_pins = sorted(set(pins), key=lambda pin: (pin.path.count("/"), pin.path))
    if len({pin.path for pin in configured_pins}) != len(configured_pins):
        raise OfflineSyncError("An offline path is selected as both a file and a folder")
    folder_pins = {pin.path for pin in configured_pins if pin.is_dir}
    pins = [pin for pin in configured_pins if not _covered(pin.path.rpartition("/")[0], folder_pins)]
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    index = state_dir / _STATE_FILE
    old_files, old_dirs, old_pins = _load_index(index)
    result = SyncResult()
    if not pins:
        if index.exists():
            _save_index(index, {}, set(), [])
        return result

    continued_pins = old_pins.intersection(configured_pins)
    continued_folders = {pin.path for pin in continued_pins if pin.is_dir}
    continued_files = {pin.path for pin in continued_pins if not pin.is_dir}
    old_files = {
        path: entry for path, entry in old_files.items()
        if path in continued_files or _covered(path, continued_folders)
    }
    old_dirs = {path for path in old_dirs if _covered(path, continued_folders)}
    initialized_folders = continued_folders.intersection(old_dirs)

    backend = _Remote(run_rclone, remote)
    local = _Mirror(mirror, state_dir)
    drive_entries: dict[str, _RemoteEntry | None] = {}
    local_entries: dict[str, _LocalEntry] = {}
    blocked: set[str] = set()
    listings: dict[str, dict[str, _RemoteEntry | None]] = {}
    for pin in pins:
        found, entry = backend.locate(pin.path, listings)
        if not found:
            result.missing += 1
            blocked.add(pin.path)
        elif entry is None or entry.is_dir != pin.is_dir:
            blocked.add(pin.path)
        else:
            drive_entries[pin.path] = entry
            if pin.is_dir:
                drive_entries.update(backend.listing(pin.path, recursive=True))
            local_entries.update(local.scan(pin))

    for path, entry in drive_entries.items():
        on_disk = local_entries.get(path)
        if entry is None or not entry.supported:
            blocked.add(path)
        elif on_disk is not None and (entry.is_dir != (on_disk.kind == "dir") or on_disk.kind == "other"):
            blocked.add(path)
    blocked.update(path for path, entry in local_entries.items() if entry.kind == "other")
    result.skipped = len(blocked) - result.missing
    selected = {pin.path for pin in pins}
    new_files = {
        path: entry for path, entry in old_files.items() if _covered(path, selected) and _covered(path, blocked)
    }
    new_dirs = {path for path in old_dirs if _covered(path, selected) and _covered(path, blocked)}
    vanished_dirs = {path for path in old_dirs if path not in drive_entries and _covered(path, selected)}
    new_pins = {pin.path for pin in pins if pin.is_dir and pin.path not in old_dirs}
    # First-time mirrors may contain old or unrelated copies. Archive local-only
    # content rather than uploading it into a newly selected Drive folder.
    preexisting_local = {
        path for path in local_entries.keys() - drive_entries.keys()
        if _covered(path, new_pins) and not _covered(path, initialized_folders)
    }
    archived_dirs = vanished_dirs | {path for path in preexisting_local if local_entries[path].kind == "dir"}

    paths = sorted(drive_entries.keys() | local_entries.keys(), key=lambda path: (path.count("/"), path))
    for path in paths:
        if _covered(path, blocked):
            continue
        drive = drive_entries.get(path)
        on_disk = local_entries.get(path)
        if drive is not None and drive.is_dir:
            target = local.path(path, create_parents=True)
            target.mkdir(mode=0o700, exist_ok=True)
            if target.is_symlink() or not target.is_dir():
                raise OfflineSyncError(f"Offline folder changed during sync: {path}")
            new_dirs.add(path)
        elif on_disk is not None and on_disk.kind == "dir" and not _covered(path, archived_dirs):
            found, current = backend.locate(path)
            if found or current is not None:
                raise OfflineSyncError(f"Drive item changed before creating a folder: {path}")
            local.verify(path, on_disk)
            backend.run(["mkdir", backend.spec(path), _SKIP_SHORTCUTS])
            new_dirs.add(path)

    for path in paths:
        if _covered(path, blocked):
            continue
        drive = drive_entries.get(path)
        on_disk = local_entries.get(path)
        if (drive is not None and drive.is_dir) or (on_disk is not None and on_disk.kind == "dir"):
            continue
        previous = old_files.get(path)
        if on_disk is None:
            if drive is not None:
                new_files[path] = _download(backend, local, path, drive, None)
                result.downloaded += 1
            continue

        source = local.verify(path, on_disk)
        if previous is not None and previous.stamp == on_disk.stamp:
            digest = previous.digest
        else:
            digest = _measure(source, on_disk)
        if drive is None:
            if previous is not None or path in preexisting_local or _covered(path, vanished_dirs):
                found, current = backend.locate(path)
                if found and current is None:
                    if previous is not None:
                        new_files[path] = previous
                    result.skipped += 1
                    continue
                if found:
                    raise OfflineSyncError(f"Drive item changed before archiving its offline copy: {path}")
                local.preserve(path, on_disk, digest)
                local.verify(path, on_disk).unlink()
                result.recovered += 1
                if previous is not None and previous.digest != digest:
                    result.conflicts += 1
            else:
                new_files[path] = _upload(backend, local, path, None, on_disk, digest, state_dir)
                result.uploaded += 1
        elif drive.digest == digest:
            new_files[path] = _SyncedFile(digest, drive.object_id, on_disk.stamp)
        elif previous is not None and previous.digest == drive.digest and previous.object_id == drive.object_id:
            new_files[path] = _upload(backend, local, path, drive, on_disk, digest, state_dir)
            result.uploaded += 1
        else:
            if previous is None or previous.digest != digest:
                local.preserve(path, on_disk, digest)
                result.conflicts += 1
            new_files[path] = _download(backend, local, path, drive, on_disk)
            result.downloaded += 1

    for path in reversed(paths):
        on_disk = local_entries.get(path)
        if on_disk is None or on_disk.kind != "dir" or _covered(path, blocked) or not _covered(path, archived_dirs):
            continue
        directory = local.path(path)
        if directory.is_symlink() or not directory.is_dir():
            raise OfflineSyncError(f"Offline folder changed during sync: {path}")
        if any(directory.iterdir()):
            new_dirs.add(path)
        else:
            directory.rmdir()

    _save_index(index, new_files, new_dirs, configured_pins)
    return result
