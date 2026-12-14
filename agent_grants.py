"""Shared consent exchange. The Desk owns user approval, not client credentials."""

import hashlib
import json
import re
import secrets
import time
from functools import lru_cache
from urllib.parse import urlsplit

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.storage.blob import BlobServiceClient

from azure_storage import runtime_identity, storage_endpoint

RANDOM = re.compile(r"[a-zA-Z0-9_-]{43}")
SCOPE = "gmg:member:read"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def safe_return(value):
    try:
        url = urlsplit(value)
        if (not url.hostname or url.username is not None or url.password is not None or url.fragment
                or not value.isascii() or not value.isprintable() or "\\" in value
                or len(value) > 1024 or not re.fullmatch(r"[a-zA-Z0-9.:-]+|\[::1\]:[0-9]+", url.netloc)):
            return False
        return (url.scheme == "https" or (url.scheme == "http" and url.port
                and url.hostname in ("127.0.0.1", "::1", "localhost")))
    except (ValueError, TypeError):
        return False


class BlobRecords:
    """Only opaque keys appear in storage paths. ETags protect single-use transitions."""

    def __init__(self, container):
        self.container = container

    def get(self, name):
        try:
            stream = self.container.download_blob(name, offset=0, length=32769)
            data = stream.readall()
            if len(data) > 32768:
                raise ValueError("Record exceeds size limit")
            return json.loads(data), stream.properties.etag
        except ResourceNotFoundError:
            return None, None

    def put(self, name, data, version=None):
        options = ({"etag": version, "match_condition": MatchConditions.IfNotModified}
                   if version else {})
        try:
            self.container.upload_blob(name, json.dumps(data).encode(), overwrite=bool(version), **options)
            return True
        except (ResourceExistsError, ResourceModifiedError, ResourceNotFoundError):
            return False

    def consume(self, name, version):
        try:
            self.container.delete_blob(name, etag=version, match_condition=MatchConditions.IfNotModified)
            return True
        except (ResourceNotFoundError, ResourceModifiedError):
            return False


@lru_cache(maxsize=3)
def records(endpoint, container="consent"):
    client = BlobServiceClient(storage_endpoint(endpoint, "blob"), credential=runtime_identity(),
                               api_version="2023-11-03", retry_total=0, connection_timeout=3, read_timeout=6)
    return BlobRecords(client.get_container_client(container))


def generation(store, owner, *, revoke=False):
    key = "members/" + owner
    for _ in range(4):
        row, etag = store.get(key)
        if row and not revoke:
            return row["generation"]
        marker = secrets.token_hex(16)
        if store.put(key, {"generation": marker}, etag):
            return marker
    raise ValueError("Access change conflicted")


def pending_request(store, ticket, origin):
    if not RANDOM.fullmatch(ticket):
        return None, None
    row, etag = store.get("requests/" + digest(ticket))
    if (not row or row.get("expires", 0) <= time.time() or row.get("aud") != origin + "/mcp"
            or not safe_return(row.get("return", "")) or "decision" in row):
        return None, None
    return row, etag


def decide(store, ticket, origin, identity, member, allow):
    row, etag = pending_request(store, ticket, origin)
    if not row:
        return False
    row.update(decision="allow" if allow else "deny", expires=int(time.time()) + 90)
    if allow:
        owner = digest(member)
        row.update(key=identity["rosterKey"], owner=owner, generation=generation(store, owner))
    return store.put("requests/" + digest(ticket), row, etag)
