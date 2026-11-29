# AlmaShines directory sync

This opt-in Flex Consumption worker has no public sync endpoint and no new paid always-on service. It has zero always-ready instances. The timer monitors scheduled occurrences, leaves run-on-startup off, and defaults to `0 0 13 * * *` (13:00 UTC daily). Set `GMG_ALMASHINES_SYNC_SCHEDULE` to override it. See the [Azure timer trigger](https://learn.microsoft.com/en-us/azure/azure-functions/functions-bindings-timer), [Azure function disable settings](https://learn.microsoft.com/en-us/azure/azure-functions/disable-function), and [managed identity for Function storage](https://learn.microsoft.com/en-us/azure/azure-functions/manage-connections).

## Private settings and permissions

Use a dedicated private Function host storage account and an existing private deployment container in that account. The worker's dedicated managed identity has Blob Data Owner on that account for host coordination and package access, Blob Data Contributor only on the private `gmg-directory` container in the directory account, and Key Vault Secrets User on the named secrets in an RBAC-enabled vault. The Desk keeps its existing read-only directory access. Keep the worker and directory storage accounts separate.

Use private Key Vault references for `GMG_ALMASHINES_API_KEY` and `GMG_ALMASHINES_API_SECRET` (read-only `listUsers` credentials), `GMG_FLEX_ROSTER_SECRET` (the existing Desk roster key), and these reviewed JSON settings:

- `GMG_ALMASHINES_ADDITIONS` has version 1 and a `members` list in the existing directory additions format.
- `GMG_ALMASHINES_ENRICHMENT` has version 1 and a `members` object keyed by stable ID in the existing enrichment format.
- `GMG_ALMASHINES_ALIASES` maps verified email addresses to stable IDs.

Supply explicit empty collections where reviewed overlays have no entries. Missing or invalid configuration stops publication. Build the worker ZIP with `python3 infra/azure/almashines-sync/package.py /tmp/worker.zip`. The template is standalone and excluded from the existing deployment workflows.

## First activation

1. Release and verify paired Desk readers against legacy and paired layouts before enabling production. No production rollout is included here.
2. Review the export count and overlays. Set `GMG_ALMASHINES_BASELINE_COUNT` to the reviewed positive baseline count before the first publish. Later runs use the active generation's source count. A drop greater than 10% fails validation by default. Set `GMG_ALMASHINES_MAX_DROP_PERCENT` only after reviewing the changed threshold.
3. Verify a synthetic dry run and the local Azurite integration. The dry run requires `GMG_ALMASHINES_SYNC_ENABLED=true`, a synthetic roster secret, and the three synthetic overlay JSON settings. From the repo root, run `PYTHONPATH=. python3 infra/azure/almashines-sync/sync_worker.py --dry-run /path/to/synthetic-pages.json`. The file is a JSON array of `listUsers` responses with 200 rows per nonterminal page. The dry run reads only the local fixture and writes no blobs.
4. Connect the Function to an existing monitoring destination for invocation logs. After approval, explicitly set `GMG_ALMASHINES_SYNC_ENABLED=true` and `AzureWebJobs.AlmaShinesDirectorySync.Disabled=false`. The template defaults leave both gates off.

## Inspect, turn off, and roll back

Inspect the single result in the Function logs for UTC time, duration, outcome, counts, generation IDs, and error category. Record the result and current ETag and digests without copying source data. A validation or dependency failure keeps the published pair available. Inspect the current pointer before retrying a conflict or a dependency error reported during the pointer update. Check `current.json` and the referenced private artifacts using an authorized read-only account.

To turn the worker off, restore `AzureWebJobs.AlmaShinesDirectorySync.Disabled=true` and `GMG_ALMASHINES_SYNC_ENABLED=false`. Wait for any in-flight invocation to finish before intervening. Retain the immutable directory, roster, and generation descriptor blobs.

Before restoring an older generation, review membership revocations against its roster, including removed and newly inactive members and revoked aliases. An older roster can restore access. After review, use an authorized publisher identity and the current roster key in `GMG_INTERNAL_TOKEN`:

```sh
python3 seed_local_directory.py activate-pair PREVIOUS_GENERATION \
  --expected-current CURRENT_GENERATION --revocations-reviewed
```

Verify both digests and the affected access decisions after the reader cache refreshes. The command checks the artifacts and atomically switches both references. Legacy single-artifact commands are blocked once a pair is active.

Pause manual directory and roster publishing during the first switch from legacy storage. The worker verifies the configured key against the active roster before staging any changes. On the first switch it saves a paired rollback descriptor in `generations/` with the pre-switch directory digest and the SHA-256 of the pre-switch `membership.json`. Use the descriptor's filename without `.json` as `PREVIOUS_GENERATION`. Keep the reviewed baseline available after restoring that checkpoint because the legacy export has no recorded source count.

## Local emulator verification

Run `bash infra/azure/almashines-sync/test-azurite.sh` with the pinned Azurite image from `compose.local.yml` already available locally. The factory can supply `NIGHTSHIFT_AZURITE_CONNECTION_STRING` for its fresh emulator. The runner accepts an HTTP Blob endpoint on `127.0.0.1`, uses an isolated synthetic container, and prints the before and after digests and the publish, conflict, and rollback result.
