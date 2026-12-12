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
from member_enrichment import (
    LINKEDIN_CONNECTION_SOURCE, directory_location, directory_source, directory_work,
    linkedin_path, merge_network_contacts, normalize, public_work_text,
)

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


def directory_card(member: dict) -> dict | None:
    name = public_work_text(member.get("name"))
    if not name:
        return None
    work = directory_work(member)
    link = linkedin_path(member.get("profile_url_linkedin"))
    card = {
        "name": name,
        "location": directory_location(member),
        "source": directory_source(member),
        "role": public_work_text(work.get("designation")),
        "company": public_work_text(work.get("company")),
        "summary": public_work_text(member.get("_gmg_linkedin_profile_summary")),
        "linkedin": f"https://www.linkedin.com/{link}/" if link else "",
    }
    if member.get("_gmg_possible_overlap"):
        card["possible_overlap"] = True
    return card


def _pilot_contact(contact: dict) -> dict:
    """The connections file's title column cannot be reliably joined to people.

    Project only permitted search fields *before* the URL merge, so a suspect
    title cannot become a website profile's fallback or ranking evidence.
    """
    work = contact.get("_gmg_linkedin_work") or {}
    company = public_work_text(work.get("company"))
    return {
        "name": public_work_text(contact.get("name")),
        "profile_url_linkedin": contact.get("profile_url_linkedin"),
        "unique_profile_id": contact.get("unique_profile_id"),
        "_gmg_connection_source": LINKEDIN_CONNECTION_SOURCE,
        "_gmg_linkedin_work": {"company": company} if company else {},
    }


def result_page(cards: list[dict], requested: str) -> dict:
    """Page the authorized matches only. Never accept a client-supplied result list."""
    total = len(cards)
    pages = max(1, (total + NAME_LIMIT - 1) // NAME_LIMIT)
    number = int(requested) if re.fullmatch(r"[0-9]{1,7}", requested) else 1
    number = min(max(number, 1), pages)
    start = (number - 1) * NAME_LIMIT
    return {"cards": cards[start:start + NAME_LIMIT], "total": total, "number": number,
            "pages": pages, "first": start + 1 if total else 0, "last": min(start + NAME_LIMIT, total)}


@lru_cache(maxsize=1)
def published_snapshot(version: str) -> dict:
    container = snapshot_container(os.getenv("GMG_BLOB_CONNECTION_STRING"))
    snapshot = load_snapshot_version(container, version)
    network_digest = os.getenv("GMG_FLEX_NETWORK_PILOT_SHA256")
    if not network_digest:
        return snapshot
    contacts = load_snapshot_version(container, network_digest)["users"]
    return {**snapshot, "users": merge_network_contacts(snapshot["users"], [_pilot_contact(c) for c in contacts])}


def _manifest() -> str:
    return reader_manifest(os.getenv("GMG_BLOB_CONNECTION_STRING"))["sha256"]


def published_version() -> str:
    return _manifest()


@lru_cache(maxsize=1)
def _index(version: str) -> dict[str, list[dict]]:
    by_name = {}
    for member in published_snapshot(version)["users"]:
        if card := directory_card(member):
            by_name.setdefault(normalize(card["name"]), []).append(card)
    for cards in by_name.values():
        if len(cards) > 1:
            cards.sort(key=lambda card: (card["source"], card["company"], card["role"],
                                         card["location"], card["linkedin"]))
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
    if sum(character.isalpha() for character in query) < 2:
        return exact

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
    return exact + same_name + whole_words + prefixes
