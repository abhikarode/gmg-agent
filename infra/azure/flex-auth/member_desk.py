"""Session and read-only directory for the same-origin Flex Desk."""

import base64
import json
import os
import re
import unicodedata
from functools import lru_cache
from hmac import digest

from cryptography.fernet import Fernet, InvalidToken

from directory_snapshot import reader_manifest, load_snapshot_version, snapshot_container
from member_enrichment import linkedin_path, merge_network_contacts, normalize, public_work_text

PREVIOUS_DESK_COOKIE = "__Host-gmg-flex-desk"
DESK_COOKIE = "__Host-gmg-flex-desk-v2"
DESK_SESSION_AGE = 8 * 60 * 60
NAME_LIMIT = 10
_DESK_COOKIE_PATTERN = re.compile(r"[A-Za-z0-9_-]+={0,2}")
_LATIN_ACCENT = re.compile(r"([a-z])[\u0300-\u036f]+")
_NAME_SEPARATORS = str.maketrans({character: " " for character in "-'’.,/"})


def desk_cipher(secret: str) -> Fernet:
    key = digest(secret.encode(), b"gmg-flex-desk-session-v1", "sha256")
    return Fernet(base64.urlsafe_b64encode(key))


def desk_cookie_token(cookie: str | None) -> str | None:
    if not cookie or len(cookie) > 4096:
        return None
    # Azure's HTTP host escapes the '=' padding in older cookies as %3D.
    token = cookie.replace("%3D", "=").replace("%3d", "=")
    if not _DESK_COOKIE_PATTERN.fullmatch(token):
        return None
    unpadded = token.rstrip("=")
    expected_padding = -len(unpadded) % 4
    if expected_padding == 3 or len(token) - len(unpadded) not in (0, expected_padding):
        return None
    return unpadded + "=" * expected_padding


def desk_identity(cipher: Fernet, cookie: str | None) -> dict | None:
    token = desk_cookie_token(cookie)
    if token is None:
        return None
    try:
        identity = json.loads(cipher.decrypt(token, ttl=DESK_SESSION_AGE))
    except (InvalidToken, ValueError):
        return None
    if not isinstance(identity, dict) or not isinstance(identity.get("rosterKey"), str):
        return None
    sub = identity.get("sub")
    return identity if isinstance(sub, str) and 1 <= len(sub) <= 200 else None


def _profile(member: dict) -> dict | None:
    name = public_work_text(member.get("name"))
    if not name:
        return None
    experiences = member.get("work_experiences")
    work = experiences[0] if isinstance(experiences, list) and experiences and isinstance(experiences[0], dict) else {}
    if not public_work_text(work.get("company")):
        work = member.get("_gmg_linkedin_work") or work
    link = linkedin_path(member.get("profile_url_linkedin"))
    card = {
        "name": name,
        "location": ", ".join(filter(None, (public_work_text(member.get(field)) for field in ("current-city", "current-state", "current-country")))),
        "role": public_work_text(work.get("designation")),
        "company": public_work_text(work.get("company")),
        "summary": public_work_text(member.get("_gmg_linkedin_profile_summary")),
        "linkedin": f"https://www.linkedin.com/{link}/" if link else "",
    }
    if source := public_work_text(member.get("_gmg_connection_source")):
        card["source"] = source
    return card


@lru_cache(maxsize=1)
def published_snapshot(version: str) -> dict:
    container = snapshot_container(os.getenv("GMG_BLOB_CONNECTION_STRING"))
    snapshot = load_snapshot_version(container, version)
    network_digest = os.getenv("GMG_FLEX_NETWORK_PILOT_SHA256")
    if not network_digest:
        return snapshot
    contacts = load_snapshot_version(container, network_digest)["users"]
    return {**snapshot, "users": merge_network_contacts(snapshot["users"], contacts)}


def _manifest() -> str:
    return reader_manifest(os.getenv("GMG_BLOB_CONNECTION_STRING"))["sha256"]


def published_version() -> str:
    return _manifest()


@lru_cache(maxsize=1)
def _index(version: str) -> dict[str, list[dict]]:
    by_name = {}
    for member in published_snapshot(version)["users"]:
        if card := _profile(member):
            by_name.setdefault(normalize(card["name"]), []).append(card)
    return by_name


def exact_members(name: str) -> list[dict]:
    """Load the published version before rendering a Desk capable of searching it."""
    return _index(published_version()).get(normalize(name), [])[:NAME_LIMIT]


def _name_terms(name: str) -> tuple[str, ...]:
    # Fold Latin accents while preserving combining marks used in other scripts.
    decomposed = unicodedata.normalize("NFD", name)
    folded = _LATIN_ACCENT.sub(r"\1", decomposed)
    return tuple(unicodedata.normalize("NFC", folded).translate(_NAME_SEPARATORS).split())


@lru_cache(maxsize=1)
def _search_names(version: str) -> list[tuple[str, tuple[str, ...]]]:
    return [(name, _name_terms(name)) for name in sorted(_index(version))]


def find_members(name: str) -> list[dict]:
    query = normalize(name)
    if not query:
        return []
    version = published_version()
    index = _index(version)
    exact = index.get(query, [])
    if len(exact) >= NAME_LIMIT or sum(character.isalpha() for character in query) < 2:
        return exact[:NAME_LIMIT]

    terms = _name_terms(query)
    same_name, whole_words, prefixes = [], [], []
    for candidate, words in _search_names(version):
        if candidate == query:
            continue
        # Each query term must consume its own name word, in order.
        remaining = iter(words)
        if not all(any(word.startswith(term) for word in remaining) for term in terms):
            continue
        if words == terms:
            same_name.extend(index[candidate])
        elif all(term in words for term in terms):
            whole_words.extend(index[candidate])
        else:
            prefixes.extend(index[candidate])
    return (exact + same_name + whole_words + prefixes)[:NAME_LIMIT]
