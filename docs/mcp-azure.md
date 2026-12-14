# GMG Community Desk for member agents

## Use the pilot

Add `https://gmg-mcp-4dbcc4d1.azurewebsites.net/mcp` to an agent that supports
remote Streamable HTTP (JSON responses), OAuth discovery, PKCE S256 and dynamic
client registration. A browser GET to the tool URL returns 405. Open
[Connected apps](https://gmg-agent-auth-flex-4dbcc4d1.azurewebsites.net/api/desk/agents)
to get the URL or disconnect all agents. [Private plugin setup](../plugins/gmg-community-desk/README.md)
includes the supported package formats. Check each host's compatibility and retention
policy before allowing it to see results. Dot and Muse need individual client trials.

1. Start the connection in your own agent. The Desk prompts for LinkedIn when needed.
2. Check the account, app and **return address** on GMG. Clients can choose their own
   display names. Decline any unexpected request.
3. Select **Allow read access**. The agent receives its own limited credential.
   Never copy a Desk cookie, LinkedIn token or verification code into a chat.
4. Try “Find GMG members with AI experience in the Bay Area” or “उद्योजकांसाठी कोणते कार्यक्रम आहेत?”
   An agent should only make the targeted lookup you ask for. Avoid recurring searches.
5. Disconnect when finished. The Desk invalidates all of your existing agent grants.
   A client can retain answers it already received.

| Tools | What comes back |
| --- | --- |
| `gmg_find_member`, `gmg_find_expertise` | Use a full name or a need in English or Marathi with optional location. Ten visible profiles per page. Read total, page, page_size and next_page. Ask for another page with the same filters only on user request. Each page checks the current directory and membership again. |
| `gmg_find_programs`, `gmg_get_program` | A reviewed public catalog and official links. Check eligibility and enrollment at the source. |
| `gmg_list_events`, `gmg_get_event` | Up to three upcoming landing-page listings, with freshness and source information. An empty or stale list cannot establish that no events are planned. See [coverage](mcp-sources.md). |

The [synthetic pilot](mcp-local-pilot.md) covers separate partner entitlements, usage, introductions,
Marathi journeys and aggregate outcome tests. Those modules and test identities are outside
the hosted package. A live partner agreement, pricing, mentor opt-in and an approved data
retention policy are still needed before opening those workflows. No customer is billed.

## Runtime and access

- Dedicated West US 3 Flex Consumption app, Python 3.11, 2,048 MB, HTTP concurrency four,
  zero always-ready instances and at most two on-demand instances. The app scales down
  while clients are idle. The Desk remains a separate application.
- The MCP managed identity reads the private directory container. Each authorization
  checks the current paired roster and each lookup projects the matching snapshot.
  The same visible website profiles and LinkedIn contacts are searched in both apps.
  A LinkedIn contact cannot sign in based on that listing. Hidden rows are excluded.
  The worker reads the gmgexpertise table with Storage Table Data Reader at table scope.
  Saved expertise can take up to 30 seconds to refresh. The Desk can write to the shared consent container, separate from
  the MCP token records. A roster removal or disconnect blocks subsequent calls.
- OAuth scope `gmg:member:read`. Registration alone grants no access. A browser binding
  and a session-bound approval protect the return. Requests last ten minutes, authorization
  codes last 90 seconds, access tokens at most one hour and rotating refresh tokens
  at most seven days from approval. Registration expires at 30 days. The service
  checks expiration synchronously. Storage cleanup is asynchronous after one day for
  requests and 32 days for token records. Disconnect advances a persistent member marker.
- Each member can make up to 500 tool calls per UTC day across connected agents.
  The service shares 2,000 calls per UTC day and 10,000 per UTC calendar month.
  Use `GMG_MCP_MEMBER_DAILY`, `GMG_MCP_DAILY` and `GMG_MCP_MONTHLY` to lower these limits.
  Stop on `DAILY_LIMIT_REACHED` or `MONTHLY_LIMIT_REACHED`. The response gives the scope,
  limit and UTC reset timestamp. Concurrent counter conflicts can return `SERVICE_BUSY`.
  Reservations are sequential and failures can count against earlier counters. Daily counts
  survive the upgrade. The first month counts from activation. Keep lookups targeted.
  Separate daily limits remain at 200 registrations and 500 authorization requests.
- The app records bounded tool and outcome categories. Keep HTTP payload, header, raw
  URL, identity and OAuth logging off. Monitor Flex instance count, memory, on-demand
  execution count and units. Check HTTP status and latency from the user network.
  A green health check alone cannot prove a member lookup works.

## Search behavior

Both services merge the same immutable connections snapshot by normalized LinkedIn link.
The import supplies only names, links and companies for display. Its titles are unreliable
and it has no reliable residence data. A location filter excludes unlocated contacts.
Both services use the same recorded evidence and ordering for broad AI and supply-chain
queries. Related skills such as machine learning or procurement follow direct matches.
MCP cards include source and, when safe, matching evidence. Do not infer membership or
credentials from a match. Other conversational requests can use model ranking in the web
Desk. MCP uses the shared directory matcher without an additional model call.
Older clients with cached argument schemas can append the returned page marker to the
same name or need, for example `supply chain [page 2]`. Leave location unchanged.
When a new connections snapshot is published, update GMG_FLEX_NETWORK_PILOT_SHA256 on
both hosts together. An empty value disables the connections overlay.

## Reproduce and deploy

Use a clean Python 3.11 checkout with repository dependencies and the pinned MCP SDK.
Run the checks below before switching releases. The ZIP builders require unused paths.

```sh
python3 -m unittest discover -s tests -p 'test_mcp*.py'
python3 -m examples.mcp_pilot_cli --smoke
python3 .codex/bin/codex-verify --ci
out=$(mktemp -d)
az bicep build --file infra/azure/mcp/main.bicep --outfile "$out/mcp.json"
python3 infra/azure/mcp/package.py "$out/mcp.zip"
python3 infra/azure/flex-auth/package.py "$out/desk.zip"
unzip -Z1 "$out/mcp.zip"
```

The MCP archive must have only the allowlisted handler, shared modules, metadata and
requirements. Exclude exports, local servers, agents, partner code, secrets and the Desk UI.
Confirm the intended subscription and archive the current Desk source before making changes.
The following commands change Azure. Keep the Desk deployment conditional on a comparison
with its active code so independent releases are preserved.

```sh
group=rg-gmg-agent-pilot
desk=gmg-agent-auth-flex-4dbcc4d1
host_name=gmg-mcp-4dbcc4d1
principal=$(az functionapp identity show -g "$group" -n "$desk" --query principalId -o tsv)
network=$(az functionapp config appsettings list -g "$group" -n "$desk" \
  --query "[?name=='GMG_FLEX_NETWORK_PILOT_SHA256'].value | [0]" -o tsv)
az deployment group create -g "$group" --template-file infra/azure/mcp/main.bicep \
  --parameters deskPrincipalId="$principal" networkSnapshot="$network" warm=false --query properties.provisioningState
az functionapp deployment source config-zip -g "$group" -n "$host_name" \
  --src "$out/mcp.zip" --build-remote true --timeout 520 -o none
az functionapp config appsettings set -g "$group" -n "$desk" --settings \
  GMG_MCP_STORAGE=https://gmgmcp4dbcc4d1.blob.core.windows.net/ \
  GMG_MCP_ORIGIN="https://$host_name.azurewebsites.net" -o none
az functionapp deployment source config-zip -g "$group" -n "$desk" \
  --src "$out/desk.zip" --build-remote true --timeout 520 -o none
```

Inspect the ARM sites/deployments collection (API 2024-11-01) for one active status 4
deployment per app. The zip CLI can print null status after success. Verify the running
service separately. No extra LinkedIn callback or shared OAuth client secret is needed.

```sh
base=https://gmg-mcp-4dbcc4d1.azurewebsites.net
curl -fsS "$base/healthz"
curl -fsS "$base/.well-known/oauth-protected-resource/mcp"
curl -fsS "$base/.well-known/oauth-authorization-server"
curl -sS -o /dev/null -w '%{http_code}\n' -X POST "$base/mcp" -H 'Content-Type: application/json' -d '{}'
python3 -m examples.mcp_member_agent --runs 5
```

Expect health 200, the correct resource and issuer in discovery, unauthenticated 401,
six listed tools, successful bounded reads and 401 after revocation. The member CLI
opens a temporary loopback callback. Its one-time authorization URL must remain private.
Use `--open-chrome --profile-directory Default` on macOS for direct browser launch.
Only use `--wait-revoke` with an account whose connected apps can all be disconnected.
Five runs use seven calls. The tool timer measures initialize through first full-name
result, excluding authorization. To measure a cold run, authenticate, let Azure instance
count reach zero without a health probe, then start the timed session using the still-valid
grant. Report it separately from warm runs and include failures. Keep access tokens in
memory only. Revoke on exit. Do not automatically replay a charged tool call after timeout.

**Recovery.** Set GMG_MCP_ENABLED to 0 on the MCP app to return 503. Stop that independent
app for an emergency traffic shutdown. Remove only GMG_MCP_ORIGIN and GMG_MCP_STORAGE
from the Desk to hide the connection UI. Redeploy a verified prior source archive with
the same remote build procedure if required. Storage remains private. A pause does not
revoke unexpired grants. Confirm normal LinkedIn sign-in and search after recovery.

## Pilot evidence on December 14, 2026

- ARM reported active deployments `9c5e0c8a-104b-4a4d-8d5d-7899f16fccc3` for MCP and
  `84a1c021-54a0-43d1-b98d-794ffb1f8d8a` for the Desk. All 27 Desk files matched the deployed archive.
- The live browser consent form originally returned 403. The corrected page sends origin only,
  so the Desk can require its own Origin without disclosing the ticket URL.
  Chromium and WebKit now exercise approval and disconnection against a synthetic provider.
- The approved live SDK client called all six tools. Name and expertise queries returned matches.
  Three programs were available. The event snapshot was stale and empty, so the event detail
  check covered the missing-ID result only. No records are included in this report.
- An independent SDK OAuth discovery run with 202 response bodies consumed before connection
  reuse completed five sequential sessions. First result including manual approval took 11.103 s.
  Warm initialize through lookup took 308, 302, 325 and 291 ms, nearest-rank p95 325 ms
  for just four repeats. Revocation returned 200 and subsequent access returned 401.
- This is pilot evidence. Earlier repeat tool discovery timed out. With the final scale settings
  12 of 15 separate health connections returned 200 in six seconds. Three timed out.
  Requests on the existing Desk also stalled. Root cause and the fully cold member-call
  benchmark remain open. Do not claim an availability target or wide rollout readiness.

## Cost envelope and partner decision

[Azure retail API](https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices)
West US 3 USD rates checked December 14, 2026. [Functions pricing](https://azure.microsoft.com/en-us/pricing/details/functions/)
and [storage pricing](https://azure.microsoft.com/en-us/pricing/details/storage/blobs/) can change.
The model ignores free allocations and nonprofit credit. One 2 GB always-ready instance
would cost about $26.28 in idle baseline alone at $0.000005/GB-second for 730 hours.
Keep warm=false. The pilot uses no paid inference and adds no analytics workspace.

Assume five HTTP executions per tool call, five writes and 23 reads per call,
one GB Hot LRS, zero extra log ingestion and negligible transfer. In USD, with N monthly calls
and S billed seconds per HTTP execution, approximate incremental spend is

```text
N × (5 × S × 2 × 0.000037 + 5 × 0.0000004 + 5 × 0.05/10000 + 23 × 0.004/10000) + 0.0184
```

| Monthly calls | Billed seconds per execution | Monthly incremental estimate |
| ---: | ---: | ---: |
| 1,000 | 0.385 | $0.20 |
| 10,000 | 0.385 | $1.80 |
| 10,000 | 1 | $4.08 |
| 10,000 | 2 | $7.78 |

The 0.385-second scenario uses the December 14 pilot average across 233 HTTP executions
(179.5 GB-seconds at 2 GB, including onboarding). This is a small sample. Five days at
the 2,000-call peak exhaust the monthly pool. These estimates exclude the existing Desk,
extraordinary traffic, abuse, transfer and retries. No partner organization is enrolled. Confirm invoicing,
pricing, privacy terms and [nonprofit eligibility](https://www.microsoft.com/en-us/nonprofits/faq)
with the owner before charging or relying on grants. The resource group's $10 budget alerts
are delayed. Tool caps do not bound all HTTP costs.
