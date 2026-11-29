"""Publish and read the versioned, minimized directory in Blob Storage."""

import hashlib
import json
import logging
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from time import monotonic

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.storage.blob import BlobServiceClient

from azure_storage import runtime_identity, storage_endpoint

CONTAINER = "gmg-directory"
MANIFEST = "current.json"
MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024
logger = logging.getLogger(__name__)


def snapshot_container(connection: str | None = None, *, credential=None):
    """Use Azure identity in the cloud or a shared key for the local emulator."""
    options = {
        "api_version": "2023-11-03", "connection_timeout": 4, "read_timeout": 8,
        "retry_total": 0, "logger": logger,
    }
    endpoint = os.getenv("GMG_BLOB_ACCOUNT_URL")
    if endpoint and connection:
        raise ValueError("Select one directory storage authentication method.")
    if endpoint:
        service = BlobServiceClient(
            storage_endpoint(endpoint, "blob"), credential=credential or runtime_identity(), **options,
        )
    elif connection:
        service = BlobServiceClient.from_connection_string(connection, **options)
    else:
        raise ValueError("Configure Azure Blob Storage or Azurite for the directory.")
    return service.get_container_client(CONTAINER)


def snapshot_name(digest: str) -> str:
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Invalid snapshot digest.")
    return f"snapshots/{digest}.json"


def decode_snapshot(contents: bytes, digest: str) -> dict:
    if hashlib.sha256(contents).hexdigest() != digest:
        raise ValueError("Directory snapshot checksum mismatch.")
    snapshot = json.loads(contents)
    if not isinstance(snapshot, dict):
        raise ValueError("Invalid directory snapshot.")
    users, jobs = snapshot.get("users"), snapshot.get("jobs")
    if not isinstance(users, list) or not users or not isinstance(jobs, list):
        raise ValueError("Directory snapshot must have member and job lists.")
    if any(not isinstance(u, dict) or not isinstance(u.get("unique_profile_id"), str)
           or not u["unique_profile_id"].strip() for u in users):
        raise ValueError("A directory member is missing its ID.")
    if len({u["unique_profile_id"] for u in users}) != len(users):
        raise ValueError("Duplicate directory member IDs.")
    if any(not isinstance(job, dict) for job in jobs):
        raise ValueError("Invalid directory job entry.")
    return snapshot


def read_blob(container, name: str, limit: int) -> bytes:
    contents = container.download_blob(name, offset=0, length=limit + 1).readall()
    if len(contents) > limit:
        raise ValueError("Directory storage object exceeds its size limit.")
    return contents


def validate_manifest(manifest: dict) -> dict:
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise ValueError("Invalid directory manifest.")
    snapshot_name(manifest.get("sha256"))
    return manifest


def observe_manifest(container, *, missing_ok=False):
    """Read content and ETag from the same download."""
    try:
        download = container.download_blob(MANIFEST, offset=0, length=4097)
        contents = download.readall()
    except ResourceNotFoundError:
        if missing_ok:
            return None, None
        raise
    if len(contents) > 4096:
        raise ValueError("Directory manifest exceeds its size limit.")
    return validate_manifest(json.loads(contents)), download.properties.etag


def encode_json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def update_manifest(container, manifest: dict, etag: str | None) -> None:
    options = {} if etag is None else {"etag": etag, "match_condition": MatchConditions.IfNotModified}
    container.upload_blob(MANIFEST, encode_json(manifest), overwrite=etag is not None, **options)


def current_snapshot_digest(container) -> str:
    return validate_manifest(json.loads(read_blob(container, MANIFEST, 4096)))["sha256"]


_request_generation = ContextVar("directory_request_generation", default=None)


@contextmanager
def pin_generation():
    token = _request_generation.set({})
    try:
        yield
    finally:
        _request_generation.reset(token)


@lru_cache(maxsize=1)
def _cached_manifest(period: int, connection: str | None) -> dict:
    return validate_manifest(json.loads(read_blob(snapshot_container(connection), MANIFEST, 4096)))


def reader_manifest(connection: str | None = None) -> dict:
    pinned = _request_generation.get()
    if pinned is not None and connection in pinned:
        return pinned[connection]
    manifest = _cached_manifest(int(monotonic() // 30), connection)
    if pinned is not None:
        pinned[connection] = manifest
    return manifest


def require_legacy(manifest: dict | None) -> None:
    if manifest is not None and "roster_sha256" in manifest:
        raise ValueError("A paired generation requires a paired update.")


def load_snapshot_version(container, digest: str) -> dict:
    contents = read_blob(container, snapshot_name(digest), MAX_SNAPSHOT_BYTES)
    return decode_snapshot(contents, digest)


def load_snapshot(connection: str | None = None) -> dict:
    container = snapshot_container(connection)
    return load_snapshot_version(container, reader_manifest(connection)["sha256"])


def activate_snapshot(container, digest: str) -> None:
    manifest, etag = observe_manifest(container, missing_ok=True)
    require_legacy(manifest)
    load_snapshot_version(container, digest)
    update_manifest(container, {"version": 1, "sha256": digest}, etag)


def publish_snapshot(connection: str | None, snapshot: dict, *, credential=None) -> str:
    contents = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    if len(contents) > MAX_SNAPSHOT_BYTES:
        raise ValueError("Directory snapshot exceeds its size limit.")
    digest = hashlib.sha256(contents).hexdigest()
    decode_snapshot(contents, digest)
    container = snapshot_container(connection, credential=credential)
    if connection:
        try:
            container.create_container()
        except ResourceExistsError:
            pass
    try:
        container.upload_blob(snapshot_name(digest), contents, overwrite=False)
    except ResourceExistsError:
        pass
    activate_snapshot(container, digest)
    return digest
