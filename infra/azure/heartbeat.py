"""Read the live GMG endpoints and Azure snapshots without logging directory data."""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urljoin, urlsplit

GROUP = "rg-gmg-agent-pilot"
DESK = "gmg-agent-auth-flex-4dbcc4d1"
SYNC = "gmg-almashines-sync-4dbcc4d1"
LANDING_APP = "gmg-community-landing"
LANDING = "https://green-river-01309971e.5.azurestaticapps.net/"
ORIGIN = f"https://{DESK}.azurewebsites.net"
STORAGE = "gmgujy3crg6ebuus"
CONTAINER = "gmg-directory"
FRESHNESS = timedelta(hours=48)
MEMBER_FRESHNESS = timedelta(hours=28)
SNAPSHOT = re.compile(r"snapshots/([a-f0-9]{64})\.json")


def az(*args):
    result = subprocess.run(
        ["az", *args, "--only-show-errors", "-o", "json"],
        capture_output=True, text=True, timeout=35, check=True,
    )
    if args[0] == "rest":
        # Flex deployments can append an HTML backend error after a complete ARM JSON response.
        return json.JSONDecoder().raw_decode(result.stdout.lstrip())[0]
    return json.loads(result.stdout)


def azure_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def recent_deployments():
    subscription = az("account", "show", "--query", "id")
    arm = f"https://management.azure.com/subscriptions/{subscription}/resourceGroups/{GROUP}/providers/Microsoft.Web/sites"
    deployments = {}
    for app in (DESK, SYNC):
        result = az("rest", "--method", "get", "--url", f"{arm}/{app}/deployments?api-version=2024-11-01")
        active = [
            item["properties"]["id"] for item in result["value"]
            if item["properties"].get("active") and item["properties"].get("status") == 4
        ]
        if len(active) != 1:
            raise ValueError("Could not identify one active Function deployment.")
        deployments[app] = active[0]
    deployments[LANDING_APP] = az(
        "staticwebapp", "environment", "list", "-g", GROUP, "-n", LANDING_APP,
        "--query", "[?name=='default'].lastUpdatedOn | [0]",
    )
    if not deployments[LANDING_APP]:
        raise ValueError("Could not identify the production landing revision.")
    return deployments


def http(url):
    response = subprocess.run(
        ["curl", "--silent", "--show-error", "--proto", "=https", "--retry", "1",
         "--max-time", "20", "--max-filesize", "96000", "--user-agent", "GMG heartbeat",
         "--write-out", "\n%{response_code}\n%{redirect_url}", url],
        capture_output=True, timeout=45, check=True,
    )
    body, status, location = response.stdout.rsplit(b"\n", 2)
    return int(status), location.decode(), body


def web_checks():
    status, _, page = http(LANDING)
    yield "Landing page", status == 200 and b"Continue with LinkedIn" in page, f"HTTP {status}"

    status, _, body = http(f"{ORIGIN}/api/ready")
    yield "Desk readiness", status == 200 and body.strip() == b"Ready", f"HTTP {status}"

    status, redirect, _ = http(f"{ORIGIN}/api/start?desk=flex")
    target = urlsplit(urljoin(ORIGIN, redirect))
    valid = (target.scheme, target.netloc, target.path) == (
        "https", "www.linkedin.com", "/oauth/v2/authorization",
    )
    yield "LinkedIn sign-in entry", status == 302 and valid, f"HTTP {status}, redirect verified: {valid}"

    status, _, body = http(f"{ORIGIN}/api/desk/opportunities")
    yield "Opportunities sign-in gate", status == 401 and b"Continue with LinkedIn" in body, f"HTTP {status}"


def blob_args():
    return ["--account-name", STORAGE, "--container-name", CONTAINER, "--auth-mode", "login"]


def read_blob(name, directory, expected=None):
    path = Path(directory) / "download.json"
    subprocess.run(
        ["az", "storage", "blob", "download", *blob_args(), "--name", name, "--file", str(path),
         "--overwrite", "true", "--no-progress", "--only-show-errors", "-o", "none"],
        capture_output=True, timeout=45, check=True,
    )
    raw = path.read_bytes()
    if expected and hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("Directory snapshot digest mismatch.")
    return json.loads(raw)


def jobs_state(snapshot, earlier, earlier_date, now):
    jobs = snapshot["jobs"]
    if not isinstance(jobs, list) or not jobs:
        return False, "No listings in the active snapshot."
    refreshed_at = snapshot.get("jobs_refreshed_at")
    if refreshed_at:
        refreshed = azure_time(refreshed_at)
        age = now - refreshed
        verified_fresh = timedelta(0) <= age < FRESHNESS
        return verified_fresh, (
            f"{len(jobs)} listings. Last verified source refresh {refreshed:%Y-%m-%d %H:%M UTC}."
        )
    if earlier is not None and jobs == earlier["jobs"]:
        return False, (
            f"Stale: all {len(jobs)} listings match the {earlier_date:%Y-%m-%d} Azure snapshot. "
            "The daily member sync carries the previous jobs forward."
        )
    return False, f"Unverified: {len(jobs)} listings, with no recorded successful jobs refresh."


def directory_checks(now):
    metadata = az(
        "storage", "blob", "show", *blob_args(), "--name", "current.json",
        "--query", "properties.lastModified",
    )
    published = azure_time(metadata)
    with TemporaryDirectory(prefix="gmg-heartbeat-") as directory:
        pointer = read_blob("current.json", directory)
        name = f"snapshots/{pointer['sha256']}.json"
        active = SNAPSHOT.fullmatch(name)
        if not active:
            raise ValueError("Invalid active directory snapshot digest.")
        snapshot = read_blob(name, directory, active[1])
        members = snapshot["users"]
        yield "Member snapshot", bool(members) and now - published < MEMBER_FRESHNESS, (
            f"{len(members):,} website directory records. "
            f"Current pointer published {published:%Y-%m-%d %H:%M UTC}."
        )

        earlier = None
        earlier_date = None
        if not snapshot.get("jobs_refreshed_at"):
            versions = az(
                "storage", "blob", "list", *blob_args(), "--prefix", "snapshots/",
                "--num-results", "1000", "--query", "[].{name:name,date:properties.lastModified}",
            )
            candidates = sorted(
                (azure_time(item["date"]), item["name"])
                for item in versions
                if SNAPSHOT.fullmatch(item["name"]) and azure_time(item["date"]) <= now - FRESHNESS
            )
            if candidates:
                # Show the earliest retained evidence of identical listings and tolerate older formats.
                earlier_date, prior_name = candidates[0]
                earlier = read_blob(prior_name, directory, SNAPSHOT.fullmatch(prior_name)[1])
        healthy, detail = jobs_state(snapshot, earlier, earlier_date, now)
        yield "Opportunities freshness", healthy, detail


def report(label, healthy, detail):
    print(f"{'PASS' if healthy else 'FAIL'} | {label} | {detail}", flush=True)
    note = Path(path) if (path := os.environ.get("GITHUB_STEP_SUMMARY")) else None
    if note:
        with note.open("a", encoding="utf-8") as stream:
            stream.write(f"- **{'PASS' if healthy else 'FAIL'} · {label}** — {detail}\n")
        if not healthy:
            print(f"::error title={label}::{detail}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--mode", choices=("daily", "deployment", "poll"), required=True)
    args = parser.parse_args()
    try:
        deployments = recent_deployments()
    except (subprocess.SubprocessError, ValueError, KeyError, TypeError):
        report("Deployment discovery", False, "Could not read the deployed revisions from Azure.")
        return 1

    previous = json.loads(args.state.read_text()) if args.state.exists() else {}
    changed = [app for app, revision in deployments.items() if previous.get(app) != revision]
    if args.mode == "poll" and not changed:
        print("Production revisions unchanged. The daily check will run after the morning sync.")
        return 0
    print(f"GMG heartbeat ({args.mode}), changed deployment targets: {len(changed)}.", flush=True)
    healthy = True
    observed = True
    for checks in (web_checks, lambda: directory_checks(datetime.now(timezone.utc))):
        try:
            for label, passed, detail in checks():
                report(label, passed, detail)
                healthy = healthy and passed
        except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError):
            observed = healthy = False
            report("Probe execution", False, "A dependency could not be read. See the preceding steps.")
    if observed:
        args.state.write_text(json.dumps(deployments, sort_keys=True) + "\n")
    return 0 if healthy else 1


if __name__ == "__main__":
    raise SystemExit(main())
