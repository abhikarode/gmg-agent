"""Apply local directory records and field-limited enrichment to AlmaShines data."""

import json
import logging
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit


BAY_AREA_CITIES = frozenset("""
Alameda|Albany|Antioch|Atherton|Belmont|Belvedere|Benicia|Berkeley|
Brentwood|Brisbane|Burlingame|Campbell|Castro Valley|Clayton|Colma|Concord|
Corte Madera|Cupertino|Daly City|Danville|Dublin|East Palo Alto|El Cerrito|
Emeryville|Fairfax|Fairfield|Foster City|Fremont|Gilroy|Half Moon Bay|Hayward|
Hercules|Hillsborough|Lafayette|Larkspur|Livermore|Los Altos|Los Altos Hills|
Los Gatos|Martinez|Menlo Park|Mill Valley|Millbrae|Milpitas|Moraga|Morgan Hill|
Mountain View|Napa|Newark|Novato|Oakland|Oakley|Orinda|Pacifica|Palo Alto|
Petaluma|Piedmont|Pinole|Pittsburg|Pleasant Hill|Pleasanton|Portola Valley|
Redwood City|Richmond|Rohnert Park|Ross|San Anselmo|San Bruno|San Carlos|
San Francisco|San Jose|San Leandro|San Lorenzo|San Mateo|
San Pablo|San Rafael|San Ramon|Santa Clara|Santa Rosa|Saratoga|Sausalito|
Sebastopol|Sonoma|South San Francisco|Suisun City|Sunnyvale|Tiburon|
Union City|Vacaville|Vallejo|Walnut Creek|Woodside
""".replace("\n", "").casefold().split("|"))

BAY_AREA_PLACES = BAY_AREA_CITIES | {
    "san josé", "bay area", "sf bay area", "san francisco bay area", "greater san francisco bay area",
}
CALIFORNIA_SUFFIX = re.compile(r"\s*,\s*(?:ca|california)(?:\s*,\s*(?:usa?|united states(?: of america)?))?$")
LOCATION_ALIASES = {
    "ca": "california", "co": "colorado", "ny": "new york", "nj": "new jersey",
    "tx": "texas", "wa": "washington", "il": "illinois", "ma": "massachusetts",
    "va": "virginia", "us": "united states", "usa": "united states",
    "united states of america": "united states", "uk": "united kingdom",
}

DEFAULT_OVERLAY = "bay_area_enrichment.json"
LINKEDIN_CONNECTION_SOURCE = "LinkedIn export"
logger = logging.getLogger(__name__)


def normalize(value: object) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def missing(value: object) -> bool:
    return normalize(value) in {"", "n/a", "na", "unknown", "none", "-", "not available"}


def compatible_bay_area_location(member: dict) -> bool:
    state, country = member.get("current-state"), member.get("current-country")
    return (missing(state) or normalize(state) in {"ca", "california"}) and (
        missing(country) or normalize(country).replace(".", "") in {
            "us", "usa", "united states", "united states of america"
        }
    )


def linkedin_path(value: object) -> str:
    candidate = str(value or "").strip()
    if not candidate:
        return ""
    try:
        parts = urlsplit(candidate if "://" in candidate else f"https://{candidate}")
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if (parts.scheme not in {"http", "https"} or parts.username or parts.password
            or (host != "linkedin.com" and not host.endswith(".linkedin.com"))):
        return ""
    clean = parts.path.strip("/").lower()
    return clean if re.fullmatch(r"(?:in|pub)/[a-z0-9_%.-]+(?:/[a-z0-9_%.-]+)*", clean) else ""


def public_work_text(value: object) -> str:
    if not isinstance(value, str) or missing(value):
        return ""
    value = value.strip()
    if (len(value) > 120 or not value.isprintable() or re.search(r"[@<>]|https?://|www\.", value, re.I)
            or sum(c.isdigit() for c in value) >= 7):
        return ""
    return value


def directory_work(member: dict) -> dict:
    """Keep role and employer from one record, even when a field is missing."""
    for work in member.get("work_experiences") or ():
        if isinstance(work, dict) and (public_work_text(work.get("company")) or public_work_text(work.get("designation"))):
            return work
    exported = member.get("_gmg_linkedin_work")
    return exported if isinstance(exported, dict) else {}


def directory_location(member: dict) -> str:
    return ", ".join(filter(None, (public_work_text(member.get(key))
                                    for key in ("current-city", "current-state", "current-country"))))


def _place_key(value: str) -> str:
    key = normalize(value).replace(".", "")
    return LOCATION_ALIASES.get(key, key)


def location_filter(place: str) -> Callable[[dict], bool]:
    """Use only recorded location components for both Desk search modes."""
    if normalize(place) in {"bay area", "sf bay area", "san francisco bay area"}:
        def in_bay_area(member: dict) -> bool:
            city = CALIFORNIA_SUFFIX.sub("", normalize(public_work_text(member.get("current-city"))))
            return city in BAY_AREA_PLACES and compatible_bay_area_location(member)
        return in_bay_area

    keys = {_place_key(part) for part in place.split(",")}

    def matches(member: dict) -> bool:
        location = directory_location(member)
        return bool(location) and "" not in keys and keys.issubset({_place_key(part) for part in location.split(",")})

    return matches


def directory_enrichment_sources(member: dict) -> dict[str, str]:
    """Never repeat contributor-provided labels, including ones in older snapshots."""
    fields = member.get("_gmg_enrichment_sources") or {}
    labels = {"work": LINKEDIN_CONNECTION_SOURCE, "city": "Directory enrichment",
              "linkedin": "Directory enrichment"}
    return {key: label for key, label in labels.items() if fields.get(key)}


def directory_source(member: dict) -> str:
    if (member.get("_gmg_connection_source") or (member.get("_gmg_enrichment_sources") or {}).get("work")
            or directory_work(member) is member.get("_gmg_linkedin_work")):
        return LINKEDIN_CONNECTION_SOURCE
    return "GMG website"


def official_evidence_url(value: object) -> str:
    if not isinstance(value, str) or len(value) > 300:
        return ""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    hosts = {"www.garjemarathi.com", "garjemarathi.com", "www.maai-foundation.org", "maai-foundation.org", "luma.com"}
    if (parts.scheme == "https" and parts.netloc in hosts and value.isprintable()
            and not any(character.isspace() or character in "<>\")'(" for character in value)):
        return value
    return ""


def _directory_text(value: object) -> str:
    text = public_work_text(value)
    return "" if re.search(r"[\\\x60*_\[\]#]", text) else " ".join(text.split())


def _pilot_contact(contact: dict) -> dict:
    """Keep only fields safe for search before matching contacts to website profiles.

    Titles in the connections file cannot be reliably joined to people. They
    must not become a website profile's fallback or ranking evidence.
    """
    work = contact.get("_gmg_linkedin_work")
    company = public_work_text(work.get("company")) if isinstance(work, dict) else ""
    return {
        "name": public_work_text(contact.get("name")),
        "profile_url_linkedin": contact.get("profile_url_linkedin"),
        "unique_profile_id": contact.get("unique_profile_id"),
        "_gmg_connection_source": LINKEDIN_CONNECTION_SOURCE,
        "_gmg_linkedin_work": {"company": company} if company else {},
    }


def visible_directory(users: list[dict], contacts: list[dict]) -> list[dict]:
    """Build the shared search view from trusted snapshots, independent of sign-in."""
    members = [user for user in users if user.get("visible_to_members", True) is True]
    if not contacts:
        return members
    # A hidden profile may also be present in the independently published network.
    # Suppress that contact even if names or profile URL formatting differ.
    hidden_links = {
        linkedin_path(user.get("profile_url_linkedin"))
        for user in users if user.get("visible_to_members", True) is not True
    }
    projected = [
        _pilot_contact(contact) for contact in contacts
        if contact.get("visible_to_members", True) is True
        and (not hidden_links or linkedin_path(contact.get("profile_url_linkedin")) not in hidden_links)
    ]
    return merge_network_contacts(members, projected)


def merge_network_contacts(members: list[dict], contacts: list[dict]) -> list[dict]:
    """Merge search records by LinkedIn URL and preserve every roster entry."""
    links = defaultdict(list)
    result = []
    seen = set()
    for member in members:
        link = linkedin_path(member.get("profile_url_linkedin"))
        key = (link, normalize(member.get("name")))
        if link and key[1] and key in seen:
            continue
        seen.add(key)
        if link:
            links[link].append(len(result))
        result.append(member)

    for contact in contacts:
        link = linkedin_path(contact.get("profile_url_linkedin"))
        if not link:
            continue
        matches = links[link]
        if not matches:
            matches.append(len(result))
            result.append(contact)
        elif len(matches) == 1:
            index = matches[0]
            member = result[index]
            if (not directory_work(member)
                    and normalize(member.get("name")) == normalize(contact.get("name"))
                    and contact.get("_gmg_linkedin_work")):
                result[index] = {**member, "_gmg_linkedin_work": contact["_gmg_linkedin_work"]}
    # Names and employers are not identity keys. Retain both records and both
    # sets of links, but surface a possible overlap even across result pages.
    employers = defaultdict(list)
    for i, person in enumerate(result):
        name = normalize(person.get("name"))
        employer = normalize(public_work_text(directory_work(person).get("company")))
        if name and employer:
            employers[name, employer].append(i)
    for indexes in employers.values():
        if len(indexes) > 1:
            for i in indexes:
                result[i] = {**result[i], "_gmg_possible_overlap": True}
    return result


def load_directory_additions(users: list[dict], path: Path) -> None:
    """Load operator-approved profiles without changing the source snapshot."""
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        logger.warning("Could not load local directory additions.")
        return
    if not isinstance(content, dict) or content.get("version") != 1 or not isinstance(content.get("members"), list):
        logger.warning("Invalid local directory additions schema.")
        return

    apply_directory_additions(users, content["members"])


def apply_directory_additions(users: list[dict], entries: list[dict]) -> None:
    known_links: dict[str, list[dict]] = defaultdict(list)
    for member in users:
        if link := linkedin_path(member.get("profile_url_linkedin")):
            known_links[link].append(member)
    loaded_links = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = _directory_text(entry.get("name"))
        link = linkedin_path(entry.get("linkedin"))
        if not name or not link or link in loaded_links:
            continue
        loaded_links.add(link)
        matches = known_links[link]
        if len(matches) > 1:
            continue
        if matches:
            member = matches[0]
        else:
            member = {
                "unique_profile_id": f"gmg-directory:linkedin:{link}",
                "name": name,
                "profile_url_linkedin": f"https://www.linkedin.com/{link}/",
                "current-city": "",
                "current-state": "",
                "current-country": "",
                "_gmg_enrichment_sources": {"linkedin": "GMG app directory"},
            }
            users.append(member)
        if summary := _directory_text(entry.get("linkedin_profile_summary")):
            member["_gmg_linkedin_profile_summary"] = summary


def load_enrichment(users: list[dict], path: Path) -> None:
    """Merge an allowlisted overlay at startup without importing contact fields."""
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        logger.warning("Could not load Bay Area enrichment. Using the base member directory.")
        return
    if not isinstance(content, dict) or content.get("version") != 1 or not isinstance(content.get("members"), dict):
        logger.warning("Invalid Bay Area enrichment schema. Using the base member directory.")
        return

    apply_enrichment(users, content["members"])


def apply_enrichment(users: list[dict], entries: dict[str, dict]) -> None:
    ids = Counter(str(member.get("unique_profile_id") or "") for member in users)
    for member in users:
        member_id = str(member.get("unique_profile_id") or "")
        if not member_id or ids[member_id] != 1:
            continue
        fields = entries.get(member_id)
        if not isinstance(fields, dict):
            continue
        sources = {}
        company = public_work_text(fields.get("company"))
        title = public_work_text(fields.get("title"))
        linkedin_work = fields.get("linkedin_work")
        if isinstance(linkedin_work, dict):
            export_company = public_work_text(linkedin_work.get("company"))
            export_title = public_work_text(linkedin_work.get("designation"))
            if export_company and export_title:
                member["_gmg_linkedin_work"] = {"company": export_company, "designation": export_title}
        experience = fields.get("professional_evidence")
        if isinstance(experience, dict):
            description = public_work_text(experience.get("text"))
            source = public_work_text(experience.get("source"))
            url = official_evidence_url(experience.get("url"))
            if description and source and url:
                member["_gmg_professional_evidence"] = {"text": description, "source": source, "url": url}
        if not member.get("work_experiences") and company and title:
            member["work_experiences"] = [{"company": company, "designation": title}]
            sources["work"] = "LinkedIn export"
        link = linkedin_path(fields.get("linkedin"))
        if missing(member.get("profile_url_linkedin")) and link:
            member["profile_url_linkedin"] = f"https://www.linkedin.com/{link}"
            verified_source = (member.get("_gmg_professional_evidence") or {}).get("source")
            sources["linkedin"] = verified_source if verified_source and fields.get("linkedin_source") == verified_source else "LinkedIn export"
        city = fields.get("city")
        if (isinstance(city, str) and normalize(city) in BAY_AREA_CITIES
                and missing(member.get("current-city")) and compatible_bay_area_location(member)):
            member["current-city"] = city.strip()
            sources["city"] = "Bay Area contact list"
        if sources:
            member["_gmg_enrichment_sources"] = sources
