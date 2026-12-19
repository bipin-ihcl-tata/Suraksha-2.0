import base64
import time

import httpx

from .cache import TTLCache
from .config import get_settings

COMPLIANCE_FILE_PREFIX = "compliancestatus"
VALID_EXTENSIONS = (".xls", ".xlsx")

_token_cache: dict[str, tuple[str, float]] = {}
_site_drive_cache = TTLCache(ttl_seconds=3600)
_file_list_cache = TTLCache(ttl_seconds=60)


async def _get_app_token() -> str:
    settings = get_settings()
    cached = _token_cache.get("token")
    if cached and cached[1] > time.time() + 30:
        return cached[0]

    token_url = f"https://login.microsoftonline.com/{settings.tenant_id}/oauth2/v2.0/token"
    data = {
        "client_id": settings.client_id,
        "client_secret": settings.client_secret,
        "scope": "https://graph.microsoft.com/.default",
        "grant_type": "client_credentials",
    }
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(token_url, data=data)
        resp.raise_for_status()
        payload = resp.json()

    token = payload["access_token"]
    expires_at = time.time() + payload.get("expires_in", 3600)
    _token_cache["token"] = (token, expires_at)
    return token


async def _graph_get(path: str, params: dict | None = None) -> dict:
    settings = get_settings()
    token = await _get_app_token()
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.get(
            f"{settings.graph_base}{path}",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
        )
        resp.raise_for_status()
        return resp.json()


def _encode_share_url(url: str) -> str:
    b64 = base64.urlsafe_b64encode(url.strip().encode("utf-8")).decode("utf-8").rstrip("=")
    return f"u!{b64}"


async def _get_target_drive_id() -> str:
    """Resolve SITE_HOSTNAME/SITE_PATH + TARGET_LIBRARY to a drive id, cached for an hour."""
    settings = get_settings()
    cached = _site_drive_cache.get("drive_id")
    if cached:
        return cached

    site = await _graph_get(f"/sites/{settings.site_hostname}:{settings.site_path}")
    site_id = site["id"]

    drives = await _graph_get(f"/sites/{site_id}/drives")
    drive_id = None
    for drive in drives.get("value", []):
        if drive.get("name", "").strip().lower() == settings.target_library.strip().lower():
            drive_id = drive["id"]
            break
    if not drive_id:
        available = [d.get("name") for d in drives.get("value", [])]
        raise RuntimeError(
            f"Document library '{settings.target_library}' not found on site. "
            f"Available libraries: {available}"
        )

    _site_drive_cache.set("drive_id", drive_id)
    return drive_id


def _is_compliance_file(name: str) -> bool:
    lower = name.lower()
    return lower.startswith(COMPLIANCE_FILE_PREFIX) and lower.endswith(VALID_EXTENSIONS)


async def list_compliance_files(force_refresh: bool = False) -> list[dict]:
    """List ComplianceStatus-*.xls files in the configured TARGET_FOLDER."""
    if not force_refresh:
        cached = _file_list_cache.get("files")
        if cached is not None:
            return cached

    settings = get_settings()
    drive_id = await _get_target_drive_id()
    folder_path = settings.target_folder.strip("/")
    children = await _graph_get(f"/drives/{drive_id}/root:/{folder_path}:/children")

    files = []
    for child in children.get("value", []):
        name = child.get("name", "")
        if "file" in child and _is_compliance_file(name):
            files.append(
                {
                    "id": child["id"],
                    "drive_id": drive_id,
                    "name": name,
                    "last_modified": child.get("lastModifiedDateTime"),
                    "download_url": child.get("@microsoft.graph.downloadUrl"),
                }
            )
    files.sort(key=lambda f: f["last_modified"] or "", reverse=True)
    _file_list_cache.set("files", files)
    return files


async def get_file_meta(file_id: str) -> dict:
    files = await list_compliance_files()
    for f in files:
        if f["id"] == file_id:
            return f
    # fall back to a forced refresh in case the folder listing cache is stale
    files = await list_compliance_files(force_refresh=True)
    for f in files:
        if f["id"] == file_id:
            return f
    raise LookupError(f"No compliance file found in the configured folder with id '{file_id}'.")


async def resolve_share_url(url: str) -> dict:
    """Resolve an arbitrary SharePoint sharing URL (e.g. passed by Copilot Studio) to a driveItem."""
    encoded = _encode_share_url(url)
    return await _graph_get(f"/shares/{encoded}/driveItem")


async def download_bytes(drive_id: str, item_id: str, download_url: str | None = None) -> bytes:
    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
        if download_url:
            resp = await client.get(download_url)
        else:
            settings = get_settings()
            token = await _get_app_token()
            resp = await client.get(
                f"{settings.graph_base}/drives/{drive_id}/items/{item_id}/content",
                headers={"Authorization": f"Bearer {token}"},
            )
        resp.raise_for_status()
        return resp.content
