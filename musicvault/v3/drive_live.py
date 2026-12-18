"""Read-only Drive capture and exact-ID live Drive transport for V3 (no audio downloads)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from .util import sha256_file, utc_iso, write_json

FOLDER_MIME = "application/vnd.google-apps.folder"


class DriveLiveError(RuntimeError):
    pass


def _build_drive(token_path: Path | str):
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
    except Exception as exc:
        raise DriveLiveError("Google API client libraries are not installed.") from exc
    tp = Path(token_path).expanduser()
    if not tp.exists():
        raise DriveLiveError(f"OAuth token file not found: {tp}")
    creds = Credentials.from_authorized_user_file(str(tp))
    return build("drive", "v3", credentials=creds, cache_discovery=False)


class GoogleDriveTransport:
    """Minimal exact-ID Drive transport; only used after explicit owner Cutover gate."""

    def __init__(self, token_path: Path | str, *, drive: Any = None):
        self.token_path = Path(token_path).expanduser()
        self._drive = drive

    def _svc(self):
        if self._drive is None:
            self._drive = _build_drive(self.token_path)
        return self._drive

    def _list_raw(self, parent_id: str) -> List[Dict[str, Any]]:
        svc = self._svc()
        out: List[Dict[str, Any]] = []
        token = None
        while True:
            resp = svc.files().list(
                q=f"'{parent_id}' in parents and trashed = false",
                fields="nextPageToken, files(id, name, mimeType, parents, size, md5Checksum, modifiedTime)",
                pageSize=1000, pageToken=token, supportsAllDrives=True, includeItemsFromAllDrives=True,
            ).execute()
            for f in resp.get("files", []):
                out.append({
                    "id": str(f.get("id") or ""), "name": str(f.get("name") or ""),
                    "mime_type": str(f.get("mimeType") or ""), "mimeType": str(f.get("mimeType") or ""),
                    "parent_id": (f.get("parents") or [parent_id])[0] if f.get("parents") else parent_id,
                    "parents": f.get("parents") or [parent_id],
                    "size": f.get("size"), "md5": f.get("md5Checksum") or "", "modified_time": f.get("modifiedTime") or "",
                })
            token = resp.get("nextPageToken")
            if not token:
                break
        return out

    def list_children(self, parent_id: str) -> List[Dict[str, Any]]:
        return self._list_raw(parent_id)

    def get_file(self, file_id: str) -> Optional[Dict[str, Any]]:
        try:
            f = self._svc().files().get(
                fileId=file_id, fields="id, name, mimeType, parents, size, md5Checksum, modifiedTime",
                supportsAllDrives=True,
            ).execute()
        except Exception as exc:
            name = type(exc).__name__
            if "404" in str(exc) or "NotFound" in name:
                return None
            raise DriveLiveError(f"Drive get_file failed: {name}") from exc
        parents = f.get("parents") or []
        return {
            "id": str(f.get("id") or file_id), "name": str(f.get("name") or ""),
            "mime_type": str(f.get("mimeType") or ""), "mimeType": str(f.get("mimeType") or ""),
            "parent_id": parents[0] if parents else "", "parents": parents,
            "size": f.get("size"), "md5": f.get("md5Checksum") or "", "modified_time": f.get("modifiedTime") or "",
        }

    def create_folder(self, parent_id: str, name: str) -> Dict[str, Any]:
        body = {"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]}
        f = self._svc().files().create(body=body, fields="id, name, mimeType, parents", supportsAllDrives=True).execute()
        return {"id": str(f["id"]), "name": str(f.get("name") or name), "mime_type": FOLDER_MIME, "parent_id": parent_id}

    def move_file(self, file_id: str, new_parent_id: str) -> Dict[str, Any]:
        current = self.get_file(file_id)
        if not current:
            raise DriveLiveError(f"File not found: {file_id}")
        old_parent = str(current.get("parent_id") or "")
        old_parents = current.get("parents") or ([old_parent] if old_parent else [])
        f = self._svc().files().update(
            fileId=file_id, addParents=new_parent_id, removeParents=",".join(old_parents),
            fields="id, parents", supportsAllDrives=True,
        ).execute()
        return {"id": file_id, "parent_id": (f.get("parents") or [new_parent_id])[0], "previous_parent_id": old_parent}

    def rename_file(self, file_id: str, new_name: str) -> Dict[str, Any]:
        """Rename one exact Drive file ID only; never creates/copies files or changes parents."""
        new_name = str(new_name or "").strip()
        if not file_id or not new_name:
            raise DriveLiveError("rename_file requires exact file_id and non-empty new_name")
        if "/" in new_name or "\\" in new_name:
            raise DriveLiveError("rename_file name cannot contain path separators")
        f = self._svc().files().update(
            fileId=file_id, body={"name": new_name},
            fields="id, name, mimeType, parents, size, md5Checksum, modifiedTime",
            supportsAllDrives=True,
        ).execute()
        parents = f.get("parents") or []
        return {
            "id": str(f.get("id") or file_id), "name": str(f.get("name") or new_name),
            "mime_type": str(f.get("mimeType") or ""), "parent_id": parents[0] if parents else "",
            "parents": parents, "size": f.get("size"), "md5": f.get("md5Checksum") or "",
            "modified_time": f.get("modifiedTime") or "",
        }

    def ancestry(self, folder_id: str) -> List[str]:
        out: List[str] = []
        seen = set()
        cur = folder_id
        while cur and cur not in seen:
            seen.add(cur)
            out.append(cur)
            row = self.get_file(cur)
            if not row:
                break
            parents = row.get("parents") or []
            cur = str(parents[0]) if parents else ""
        return out


def capture_drive_roots_readonly(
    token_path: Path | str,
    root_ids: Dict[str, str],
    out_path: Path | str,
    *,
    drive: Any = None,
) -> Dict[str, Any]:
    """Recursively list configured Drive roots read-only (paginated, exact IDs, no audio downloads)."""
    transport = GoogleDriveTransport(token_path, drive=drive)
    out = Path(out_path).expanduser()
    report: Dict[str, Any] = {
        "capture_version": "v3_drive_inventory_1",
        "captured_utc": utc_iso(),
        "read_only": True,
        "audio_downloads": 0,
        "roots": {},
        "errors": [],
    }
    total_files = 0
    total_folders = 0
    for role, root_id in root_ids.items():
        if not root_id:
            continue
        root_info = {"root_id": root_id, "role": role, "files": [], "folders": [], "complete": False, "errors": []}
        queue = [root_id]
        visited = set()
        while queue:
            parent_id = queue.pop(0)
            if parent_id in visited:
                continue
            visited.add(parent_id)
            try:
                children = transport.list_children(parent_id)
            except Exception as exc:
                root_info["errors"].append({"parent_id": parent_id, "error": f"{type(exc).__name__}: {exc}"[:300]})
                continue
            for item in children:
                if FOLDER_MIME in str(item.get("mime_type") or ""):
                    root_info["folders"].append({k: item.get(k) for k in ("id", "name", "parent_id")})
                    queue.append(str(item["id"]))
                    total_folders += 1
                else:
                    root_info["files"].append({
                        "file_id": item.get("id"), "name": item.get("name"), "parent_id": item.get("parent_id"),
                        "size": item.get("size"), "md5": item.get("md5"), "modified_time": item.get("modified_time"),
                    })
                    total_files += 1
        root_info["complete"] = not root_info["errors"]
        report["roots"][role] = root_info
        report["errors"].extend(root_info["errors"])
    report["total_files"] = total_files
    report["total_folders"] = total_folders
    report["complete"] = all(r["complete"] for r in report["roots"].values())
    write_json(out, report)
    return {
        "path": str(out), "sha256": sha256_file(out), "size": out.stat().st_size,
        "total_files": total_files, "total_folders": total_folders, "complete": report["complete"],
        "errors": report["errors"][:10], "captured_utc": report["captured_utc"],
    }
