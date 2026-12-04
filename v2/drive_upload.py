# drive_upload.py
# Copies a finished output ZIP to Google Drive, so it can still be downloaded
# after the server's cleanup has removed it.
#
# Drive layout (folders are created on first use):
#     <GDRIVE_ROOT_FOLDER_ID>/<tool>/<YYYY-MM-DD>/<file name>
#
# Off until configured. Set both in the app's .env to turn it on:
#     GDRIVE_SA_JSON=/home/webserver/secrets/gdrive-sa.json   (service-account key, chmod 600)
#     GDRIVE_ROOT_FOLDER_ID=<id of the output folder>
# The folder must be in a Shared Drive, with the service account added as a
# Content manager: a service account has no Drive storage of its own, so an
# upload into a normal "My Drive" folder fails with storageQuotaExceeded.
#
# A copy of this file lives in the repo root for the AD Tool; keep the two the same.

import datetime
import mimetypes
import os

SCOPES = ["https://www.googleapis.com/auth/drive"]
FOLDER_MIME = "application/vnd.google-apps.folder"
CHUNK_BYTES = 16 * 1024 * 1024   # resumable upload in 16 MB pieces


def drive_enabled():
    key = os.environ.get("GDRIVE_SA_JSON", "")
    return bool(os.environ.get("GDRIVE_ROOT_FOLDER_ID")) and bool(key) and os.path.isfile(key)


def _service():
    # Built per upload: googleapiclient service objects are not thread-safe,
    # and two jobs can finish at the same time.
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    creds = service_account.Credentials.from_service_account_file(
        os.environ["GDRIVE_SA_JSON"], scopes=SCOPES)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _folder(service, name, parent_id):
    """Id of folder `name` inside `parent_id`, created if it doesn't exist yet."""
    safe_name = name.replace("\\", "\\\\").replace("'", "\\'")
    query = (f"name = '{safe_name}' and mimeType = '{FOLDER_MIME}' "
             f"and '{parent_id}' in parents and trashed = false")
    found = service.files().list(
        q=query, fields="files(id)", pageSize=1,
        supportsAllDrives=True, includeItemsFromAllDrives=True,
    ).execute().get("files", [])
    if found:
        return found[0]["id"]
    body = {"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]}
    return service.files().create(body=body, fields="id", supportsAllDrives=True).execute()["id"]


def upload_to_drive(path, tool, file_name=None, log=print):
    """Upload `path` to <root>/<tool>/<today>/ and return its Drive link.

    Returns None when Drive is not configured or the upload fails. It never
    raises: a Drive problem must not fail a job whose audio is already built.
    """
    if not drive_enabled():
        return None
    file_name = file_name or os.path.basename(path)
    try:
        from googleapiclient.http import MediaFileUpload

        log("Uploading the ZIP to Google Drive...")
        service = _service()
        tool_folder = _folder(service, tool, os.environ["GDRIVE_ROOT_FOLDER_ID"])
        day_folder = _folder(service, datetime.date.today().isoformat(), tool_folder)
        media = MediaFileUpload(str(path), resumable=True, chunksize=CHUNK_BYTES,
                                mimetype=mimetypes.guess_type(file_name)[0] or "application/zip")
        request = service.files().create(
            body={"name": file_name, "parents": [day_folder]},
            media_body=media, fields="id, webViewLink", supportsAllDrives=True,
        )
        response = None
        while response is None:
            _, response = request.next_chunk()
        log("Uploaded to Google Drive.")
        return response.get("webViewLink")
    except Exception as exc:
        log(f"Google Drive upload failed ({exc}). The ZIP can still be downloaded here.")
        return None
