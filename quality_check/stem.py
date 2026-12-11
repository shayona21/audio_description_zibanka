"""The original episode's vocal stem: an optional extra lane, to check where the AD or the dub
overlaps the original dialogue.

The stem is made by the separate vocal-separation tool (Mel Band Roformer). It is either uploaded
here or picked from the shared Google Drive folder that tool writes to. Either way it is converted
to 24 kHz mono 16-bit WAV, like every other lane, with a waveform for drawing.

Google Drive is read with a service account (read-only). Set in ``quality_check/.env``:

* ``GOOGLE_SERVICE_ACCOUNT_FILE``: path to the service account's JSON key;
* ``STEM_DRIVE_FOLDER_ID``: the folder to list (the part of its link after ``/folders/``).

Share that folder with the service account's e-mail address (Viewer is enough).
"""

import json
from pathlib import Path
import re

from .uploaded_audio import AUDIO_TYPES, convert_track, stream_peaks

DRIVE_API = "https://www.googleapis.com/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"
FILE_ID = re.compile(r"[A-Za-z0-9_-]{10,200}")
MAX_LISTED = 40
MAX_SUBFOLDERS = 60


def convert_stem(source, folder, name):
    """Source audio -> ``folder/stem.wav`` and ``folder/stem_peaks.json``; returns its length in ms."""
    folder = Path(folder)
    target = folder / "stem.wav"
    convert_track(source, target, name)
    peaks = stream_peaks(target)
    temp = folder / "stem_peaks.partial"
    temp.write_text(json.dumps({"per_second": 100, "peaks": peaks}), encoding="utf-8")
    temp.replace(folder / "stem_peaks.json")
    return len(peaks) * 10


def is_audio(name, mime=""):
    return Path(name).suffix.lower() in AUDIO_TYPES or (mime or "").startswith("audio/")


class DriveError(RuntimeError):
    """Google Drive could not be read. The message says why, for the reviewer."""


class DriveClient:
    """Lists and downloads audio files in one shared folder (and the folders directly inside it)."""

    def __init__(self, key_file, folder_id):
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account
        credentials = service_account.Credentials.from_service_account_file(
            str(key_file), scopes=["https://www.googleapis.com/auth/drive.readonly"])
        self.session = AuthorizedSession(credentials)
        self.folder_id = folder_id
        self.account = credentials.service_account_email

    def _get(self, url, **params):
        params.update(supportsAllDrives="true")
        try:
            response = self.session.get(url, params=params, timeout=60)
        except Exception as exc:  # network, DNS, token refresh
            raise DriveError(f"Google Drive is not reachable ({exc}).") from None
        if response.status_code == 404:
            raise DriveError(f"The stems folder was not found, or is not shared with {self.account}.")
        if response.status_code in (401, 403):
            raise DriveError(f"Google Drive refused access. Share the stems folder with {self.account}.")
        if not response.ok:
            raise DriveError(f"Google Drive answered HTTP {response.status_code}.")
        return response.json()

    def _children(self, query):
        files, token = [], None
        while True:
            params = dict(q=f"({query}) and trashed = false", pageSize=1000, includeItemsFromAllDrives="true",
                          corpora="allDrives", fields="nextPageToken, files(id, name, mimeType, size, modifiedTime)")
            if token:
                params["pageToken"] = token
            body = self._get(DRIVE_API, **params)
            files += body.get("files", [])
            token = body.get("nextPageToken")
            if not token or len(files) > 5000:
                return files

    def list_audio(self):
        """Audio files in the folder and its direct subfolders, newest first."""
        top = self._children(f"'{self.folder_id}' in parents")
        folders = {f["id"]: f["name"] for f in top if f.get("mimeType") == FOLDER}
        found = [f for f in top if f.get("mimeType") != FOLDER]
        ids = list(folders)[:MAX_SUBFOLDERS]
        for start in range(0, len(ids), 20):               # a query can name only so many parents
            parents = " or ".join(f"'{i}' in parents" for i in ids[start:start + 20])
            found += self._children(f"({parents}) and mimeType != '{FOLDER}'")
        audio = [f for f in found if is_audio(f.get("name", ""), f.get("mimeType"))]
        audio.sort(key=lambda f: f.get("modifiedTime", ""), reverse=True)
        return [{"id": f["id"], "name": f["name"], "size": int(f.get("size") or 0),
                 "modified": f.get("modifiedTime", "")} for f in audio[:MAX_LISTED]]

    def describe(self, file_id):
        return self._get(f"{DRIVE_API}/{file_id}", fields="id, name, mimeType, size")

    def download(self, file_id, target, progress=lambda done, total: None):
        """Stream one file to ``target``, 8 MB at a time."""
        info = self.describe(file_id)
        total = int(info.get("size") or 0)
        try:
            response = self.session.get(f"{DRIVE_API}/{file_id}", params={"alt": "media", "supportsAllDrives": "true"},
                                        stream=True, timeout=120)
        except Exception as exc:
            raise DriveError(f"Google Drive is not reachable ({exc}).") from None
        if not response.ok:
            raise DriveError(f"Google Drive refused the download (HTTP {response.status_code}).")
        done = 0
        with open(target, "wb") as out:
            for chunk in response.iter_content(8 * 1024 * 1024):
                out.write(chunk)
                done += len(chunk)
                progress(done, total)
        return info["name"]


def drive_from_env(environ):
    """A DriveClient when ``.env`` names a key file and a folder, else None (the page hides Drive)."""
    key, folder = environ.get("GOOGLE_SERVICE_ACCOUNT_FILE"), environ.get("STEM_DRIVE_FOLDER_ID")
    if not key or not folder or not Path(key).is_file() or not FILE_ID.fullmatch(folder):
        return None
    try:
        return DriveClient(key, folder)
    except Exception:  # an unreadable key, google-auth missing: Drive stays off, uploads still work
        return None
