"""Stage, validate, and conditionally activate a paired directory generation."""

import hashlib
import json

from azure.core.exceptions import ResourceExistsError

from directory_snapshot import (
    MAX_SNAPSHOT_BYTES, encode_json, load_snapshot_version, observe_manifest,
    read_blob, snapshot_name, update_manifest, validate_manifest,
)
from membership import MAX_ROSTER_BYTES, ROSTER, decode_roster, load_paired_roster, roster_name


def digest(contents: bytes) -> str:
    return hashlib.sha256(contents).hexdigest()


def generation_id(manifest: dict | None) -> str | None:
    return digest(encode_json(manifest)) if manifest else None


def generation_name(identifier: str) -> str:
    return snapshot_name(identifier).replace("snapshots/", "generations/", 1)


def stage(container, name: str, contents: bytes) -> None:
    try:
        container.upload_blob(name, contents, overwrite=False)
    except ResourceExistsError:
        pass


def verify_pair(container, manifest: dict, secret: str) -> None:
    load_snapshot_version(container, manifest["sha256"])
    load_paired_roster(container, manifest["roster_sha256"], secret)


def stage_generation(container, manifest: dict) -> None:
    contents = encode_json(manifest)
    path = generation_name(generation_id(manifest))
    stage(container, path, contents)
    if read_blob(container, path, 4096) != contents:
        raise ValueError("Generation descriptor checksum mismatch.")


def publish_pair(container, observed, directory: bytes, roster: bytes, source_count: int, secret: str):
    previous, etag = observed
    if len(directory) > MAX_SNAPSHOT_BYTES or len(roster) > MAX_ROSTER_BYTES:
        raise ValueError("Paired artifact exceeds its size limit.")
    manifest = {"version": 1, "sha256": digest(directory), "roster_sha256": digest(roster),
                "source_count": source_count}
    legacy_roster = None
    if previous is not None:
        if "roster_sha256" in previous:
            load_paired_roster(container, previous["roster_sha256"], secret)
        else:
            legacy_roster = read_blob(container, ROSTER, MAX_ROSTER_BYTES)
            decode_roster(legacy_roster, secret)
        if manifest == previous:
            load_snapshot_version(container, manifest["sha256"])
            return "unchanged", manifest
    stage(container, snapshot_name(manifest["sha256"]), directory)
    stage(container, roster_name(manifest["roster_sha256"]), roster)
    verify_pair(container, manifest, secret)
    if legacy_roster is not None:
        legacy_pair = {"version": 1, "sha256": previous["sha256"], "roster_sha256": digest(legacy_roster)}
        stage(container, roster_name(legacy_pair["roster_sha256"]), legacy_roster)
        verify_pair(container, legacy_pair, secret)
        stage_generation(container, legacy_pair)
    stage_generation(container, manifest)
    update_manifest(container, manifest, etag)
    return "success", manifest


def rollback_pair(container, target: str, expected_current: str, secret: str) -> None:
    previous, etag = observe_manifest(container)
    if generation_id(previous) != expected_current or "roster_sha256" not in previous:
        raise ValueError("The active generation changed or is not paired.")
    contents = read_blob(container, generation_name(target), 4096)
    if digest(contents) != target:
        raise ValueError("Generation descriptor checksum mismatch.")
    manifest = validate_manifest(json.loads(contents))
    verify_pair(container, manifest, secret)
    update_manifest(container, manifest, etag)
