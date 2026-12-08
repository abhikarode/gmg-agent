"""Build a private, field-limited search snapshot from an approved connections CSV."""

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path

from directory_snapshot import MAX_SNAPSHOT_BYTES, decode_snapshot, encode_json
from member_enrichment import LINKEDIN_CONNECTION_SOURCE, linkedin_path, public_work_text


def prepare_connections(rows):
    profiles = {}
    ambiguous = set()
    counts = {"input_rows": 0, "duplicate_rows": 0, "unusable_rows": 0}
    for row in rows:
        if not any(field.strip() for field in row):
            continue
        counts["input_rows"] += 1
        if len(row) != 5:
            raise ValueError("Expected first name, last name, LinkedIn URL, company, and title.")
        first, last, raw_link, company, title = row
        name = public_work_text(" ".join(f"{first} {last}".split()))
        link = linkedin_path(raw_link)
        if not name or not link:
            counts["unusable_rows"] += 1
            continue
        work = {key: text for key, value in (("company", company), ("designation", title))
                if (text := public_work_text(value))}
        record = {
            "unique_profile_id": f"gmg-directory:linkedin:{link}",
            "name": name,
            "profile_url_linkedin": f"https://www.linkedin.com/{link}/",
            "_gmg_connection_source": LINKEDIN_CONNECTION_SOURCE,
        }
        if work:
            record["_gmg_linkedin_work"] = work
        previous = profiles.setdefault(link, record)
        if previous != record:
            ambiguous.add(link)
        elif previous is not record:
            counts["duplicate_rows"] += 1

    users = [profiles[link] for link in sorted(profiles.keys() - ambiguous)]
    counts.update(ambiguous_urls=len(ambiguous), usable_profiles=len(users))
    return {"users": users, "jobs": []}, counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with args.input.open(encoding="utf-8-sig", newline="") as source:
        snapshot, counts = prepare_connections(csv.reader(source, strict=True))
    content = encode_json(snapshot)
    digest = hashlib.sha256(content).hexdigest()
    if len(content) > MAX_SNAPSHOT_BYTES:
        raise ValueError("Network pilot snapshot exceeds the directory size limit.")
    decode_snapshot(content, digest)
    descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        output.write(content)
    print(json.dumps({**counts, "sha256": digest, "bytes": len(content)}))


if __name__ == "__main__":
    main()
