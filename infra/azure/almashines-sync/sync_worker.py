"""Build both artifacts from one validated read-only export."""

import argparse
import json
import logging
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic

from azure.core.exceptions import AzureError, ResourceExistsError, ResourceModifiedError
from requests import RequestException
from requests.exceptions import JSONDecodeError as SourceJSONError

from almashines_extractor import AlmaShinesExtractor
from directory_snapshot import encode_json, load_snapshot_version, observe_manifest, snapshot_container
from member_enrichment import (
    _directory_text, apply_directory_additions, apply_enrichment, linkedin_path,
    official_evidence_url, public_work_text,
)
from membership import active_member, build_roster, decode_roster, normalize_email
from paired_directory import generation_id, publish_pair
from seed_local_directory import member_record

logger = logging.getLogger("AlmaShinesDirectorySync")
PRIVATE_SETTINGS = ("GMG_ALMASHINES_ADDITIONS", "GMG_ALMASHINES_ENRICHMENT", "GMG_ALMASHINES_ALIASES")
EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", re.I)


def unique_object(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("Duplicate configuration key.")
    return result


def overlay(value, kind, expected_type):
    if (not isinstance(value, dict) or value.get("version") != 1
            or not isinstance(value.get(kind), expected_type)):
        raise ValueError("Invalid overlay schema.")
    return value[kind]


def aliases_for(aliases, users, result):
    if not isinstance(aliases, dict):
        raise ValueError("Invalid alias configuration.")
    active = {user["unique_profile_id"] for user in users if active_member(user)}
    normalized = {}
    for raw, member_id in aliases.items():
        email = normalize_email(raw)
        if (not email or email in normalized or not isinstance(member_id, str)
                or not 1 <= len(member_id) <= 200 or member_id != member_id.strip()):
            raise ValueError("Invalid verified alias.")
        normalized[email] = member_id
    retained = {email: member_id for email, member_id in normalized.items() if member_id in active}
    result["inactive_alias_exclusions"] = len(normalized) - len(retained)
    return retained


def apply_overlays(users, additions, enrichment):
    additions = overlay(additions, "members", list)
    enrichment = overlay(enrichment, "members", dict)
    links = set()
    for entry in additions:
        if not isinstance(entry, dict) or not _directory_text(entry.get("name")):
            raise ValueError("Invalid directory addition.")
        link = linkedin_path(entry.get("linkedin"))
        if (not link or link in links or
                ("linkedin_profile_summary" in entry and not _directory_text(entry["linkedin_profile_summary"]))):
            raise ValueError("Invalid directory addition.")
        links.add(link)
    validators = {
        "company": public_work_text, "title": public_work_text, "city": public_work_text,
        "linkedin": linkedin_path, "linkedin_source": public_work_text,
    }
    nested = {
        "linkedin_work": {"company": public_work_text, "designation": public_work_text},
        "professional_evidence": {"text": public_work_text, "source": public_work_text, "url": official_evidence_url},
    }
    for member_id, fields in enrichment.items():
        if not member_id.strip() or not isinstance(fields, dict):
            raise ValueError("Invalid enrichment member.")
        for name, value in fields.items():
            if name in nested:
                rules = nested[name]
                valid = isinstance(value, dict) and all(check(value.get(key)) for key, check in rules.items())
            else:
                valid = name in validators and validators[name](value)
            if not valid:
                raise ValueError("Invalid enrichment field.")
    apply_enrichment(users, enrichment)
    apply_directory_additions(users, additions)


def live_source():
    key, secret = (os.getenv(name) for name in ("GMG_ALMASHINES_API_KEY", "GMG_ALMASHINES_API_SECRET"))
    if not key or not secret:
        raise ValueError("Missing AlmaShines credentials.")
    return AlmaShinesExtractor(key, secret, quiet=True)


def private_overlays():
    return [json.loads(os.environ.get(name, ""), object_pairs_hook=unique_object) for name in PRIVATE_SETTINGS]


def guard_count(count, previous):
    baseline = previous.get("source_count") if previous else None
    if baseline is None:
        baseline = int(os.getenv("GMG_ALMASHINES_BASELINE_COUNT", "0"))
    limit = float(os.getenv("GMG_ALMASHINES_MAX_DROP_PERCENT", "10"))
    if (type(baseline) is not int or baseline <= 0 or not math.isfinite(limit)
            or not 0 <= limit <= 100 or (baseline - count) * 100 > baseline * limit):
        raise ValueError("Source count guard failed.")


def build_artifacts(users, jobs, overlays, secret, result):
    for user in users:
        member_id = user["unique_profile_id"].strip()
        if len(member_id) > 200 or member_id.startswith("gmg-directory:"):
            raise ValueError("Invalid source member ID.")
        user["unique_profile_id"] = member_id
        if (not isinstance(user.get("aunthentication_status"), str)
                or type(user.get("year-of-leaving")) not in (str, int)
                or ("secondary_emails" in user and user["secondary_emails"] is not None and
                    (not isinstance(user["secondary_emails"], list)
                     or any(not isinstance(email, str) for email in user["secondary_emails"])))
                or (user.get("primary_email") is not None and not isinstance(user["primary_email"], str))):
            raise ValueError("Invalid roster source fields.")
    additions, enrichment, aliases = overlays
    roster = build_roster(users, secret, aliases_for(aliases, users, result), stats=result)
    roster_bytes = encode_json(roster)
    result["roster_count"] = len(decode_roster(roster_bytes, secret, allow_empty=True))
    apply_overlays(users, additions, enrichment)
    result["directory_count"] = len(users)
    directory = encode_json({"users": sorted(map(member_record, users), key=lambda user: user["unique_profile_id"]),
                             "jobs": jobs})
    if EMAIL.search(directory.decode()) or EMAIL.search(roster_bytes.decode()):
        raise ValueError("Unexpected contact data in artifact.")
    return directory, roster_bytes


def run(*, source_factory=live_source, container_factory=snapshot_container,
        overlays_factory=private_overlays, dry_run=False):
    started = monotonic()
    result = {
        "outcome": "disabled", "utc_time": datetime.now(timezone.utc).isoformat(),
        "source_count": 0, "directory_count": 0, "roster_count": 0,
        "duplicate_alias_exclusions": 0, "inactive_alias_exclusions": 0,
        "previous_generation": None, "generation": None, "error_category": "none",
    }
    try:
        if os.getenv("GMG_ALMASHINES_SYNC_ENABLED") != "true":
            return result
        secret = os.getenv("GMG_FLEX_ROSTER_SECRET", "")
        if not secret:
            raise ValueError("Missing roster key.")
        if dry_run:
            previous, jobs = None, []
        else:
            container = container_factory()
            observed = observe_manifest(container, missing_ok=True)
            previous, _ = observed
            result["previous_generation"] = result["generation"] = generation_id(previous)
            jobs = load_snapshot_version(container, previous["sha256"])["jobs"] if previous else []
        source = source_factory()
        with source.session:
            users = source.extract_all_users()
        result["source_count"] = len(users)
        if not dry_run:
            guard_count(len(users), previous)
        try:
            overlays = overlays_factory()
        except (AzureError, OSError) as error:
            raise ValueError("Required reviewed configuration is unavailable.") from error
        directory, roster = build_artifacts(users, jobs, overlays, secret, result)
        if dry_run:
            result["outcome"] = "dry_run"
        else:
            authenticated = [user for user in users if user.get("aunthentication_status") == "authenticated"]
            if authenticated and all(not str(user["year-of-leaving"]).strip() for user in authenticated):
                raise ValueError("AlmaShines omitted leaving status for every authenticated member.")
            outcome, manifest = publish_pair(container, observed, directory, roster, len(users), secret)
            result.update(outcome=outcome, generation=generation_id(manifest))
    except (ResourceExistsError, ResourceModifiedError):
        result.update(outcome="conflict", error_category="conflict")
    except SourceJSONError:
        result.update(outcome="validation_failure", error_category="validation")
    except (AzureError, RequestException, OSError):
        result.update(outcome="transient_failure", error_category="dependency")
    except (ValueError, TypeError):
        result.update(outcome="validation_failure", error_category="validation")
    except Exception:
        result.update(outcome="failure", error_category="unexpected")
    finally:
        result["duration_ms"] = round((monotonic() - started) * 1000)
        logger.info("%s", encode_json(result).decode("utf-8"))
    return result


class FixtureSource(AlmaShinesExtractor):
    """The CLI uses the real pagination validator without sending HTTP requests."""

    def __init__(self, path):
        super().__init__("", "", quiet=True)
        self.path = path

    def _make_request(self, endpoint, params):
        if params["stream"] == 1:
            self.pages = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(self.pages, list):
                raise ValueError("Expected fixture pages.")
        index = params["stream"] - 1
        if index >= len(self.pages):
            raise ValueError("Missing fixture page.")
        page = self.pages[index]
        if (isinstance(page, dict) and isinstance(page.get("data"), list)
                and len(page["data"]) < params["limit"] and index + 1 != len(self.pages)):
            raise ValueError("Unexpected pages after terminal fixture page.")
        return page


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", required=True, type=Path, metavar="SYNTHETIC_PAGES_JSON")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    result = run(source_factory=lambda: FixtureSource(args.dry_run), dry_run=True)
    return int(result["outcome"] != "dry_run")


if __name__ == "__main__":
    raise SystemExit(main())
