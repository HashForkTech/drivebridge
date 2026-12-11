"""Google's browser setup links and local Desktop OAuth credential import."""

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode


PERSONAL_SETUP_URL = "https://console.cloud.google.com/auth/overview/personal?clientType=desktop"
DRIVE_API_URL = "https://console.cloud.google.com/apis/library/drive.googleapis.com"
MAX_CREDENTIAL_BYTES = 64 * 1024


@dataclass(frozen=True)
class DesktopCredentials:
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    project_id: str | None = None

    @property
    def drive_api_url(self) -> str:
        if self.project_id is None:
            return DRIVE_API_URL
        return f"{DRIVE_API_URL}?{urlencode({'project': self.project_id})}"


def read_desktop_credentials(path: Path, *, follow_symlinks: bool = True) -> DesktopCredentials:
    flags = os.O_RDONLY | os.O_NONBLOCK
    if not follow_symlinks:
        flags |= os.O_NOFOLLOW
    try:
        with os.fdopen(os.open(path, flags), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise ValueError
            contents = file.read(MAX_CREDENTIAL_BYTES + 1)
        if len(contents) > MAX_CREDENTIAL_BYTES:
            raise ValueError
        credential = json.loads(contents)["installed"]
        client_id = credential["client_id"]
        client_secret = credential["client_secret"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+\.apps\.googleusercontent\.com", client_id):
            raise ValueError
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", client_secret):
            raise ValueError
        project_id = credential.get("project_id")
        if not isinstance(project_id, str) or not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project_id):
            project_id = None
        return DesktopCredentials(client_id, client_secret, project_id)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise RuntimeError("Choose a valid Desktop app credentials JSON from Google Cloud.") from exc


def find_setup_downloads(directory: Path, started_ns: int) -> list[DesktopCredentials]:
    """Find new Google-named downloads so unrelated JSON files stay untouched."""
    matches = []
    for path in directory.glob("client_secret*.json"):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_ctime_ns < started_ns:
                continue
            matches.append(read_desktop_credentials(path, follow_symlinks=False))
        except (OSError, RuntimeError):
            continue
        if len(matches) == 2:
            break
    return matches
