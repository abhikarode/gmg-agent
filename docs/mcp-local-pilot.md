# Local GMG MCP pilot

These exercises start a short-lived synthetic server on an ephemeral IPv4 loopback port. The only accounts are a test member, a consenting test mentor and a campus integration. The credential lookup, plan, roster, quota counters and consent decisions disappear when the process exits. No real sign-in, billing, registration or message delivery occurs.

## Run the two clients

From the repository root in the prepared Python 3.11 environment with MCP 2.3.0, run the interactive check and select `member`, `partner` or `both`.

```sh
python3 -m examples.mcp_pilot_cli
```

For an unattended smoke check, independent SDK verification and regression coverage, run the following commands.

```sh
python3 -m examples.mcp_pilot_cli --smoke
python3 -m unittest discover -s tests -p 'test_mcp_pilot.py' -v
python3 -m unittest discover -s tests -p 'test_mcp*.py' -v
python3 .codex/bin/codex-verify --ci
```

The CLI uses direct JSON-RPC. The SDK client uses a separate server process and MCP session. Both initialize, discover tools, exercise successful calls and verify denied calls. Each startup has a ten-second deadline. The harness terminates and reaps the child even after startup or assertion failures.

Expect the CLI to print these outcome labels in order, with elapsed time in milliseconds for the full run including startup and shutdown.

- `member_discovery`, `partner_tool_denied`, `pending`, `accepted`
- `partner_discovery`, `member_tool_denied`, `quota_enforced`, `disabled`, `revoked`

## Operate the test account

The `serve` fixture in `examples/mcp_pilot_cli.py` creates the campus grant and both partner tools. Only the partner subject with the read and partner scopes can use the integration plan. A member needs current roster membership and member scopes independently.

1. **Inspect quota.** Run the partner path. One successful fixture call consumes its one-call UTC-day allowance. The next returns `QUOTA_EXCEEDED`. Calling `gmg_partner_usage` with no arguments still returns `used=1` and `limit=1`. Reads consume no quota. The fixed clock keeps this run reproducible. The entitlement tests also check midnight rollover, a higher limit, plan lapse, tool removal and cross-tenant denial.
2. **Disable a tool.** In a local `pilot()` context, call `command("disable")` on the private parent channel. This sets `usage.enabled = False`, removes the fixture from discovery and makes direct calls return `TOOL_DISABLED`. Reading usage remains available. The command channel is absent from HTTP.
3. **Revoke.** The same context's `command("revoke")` removes the synthetic partner token. The next authenticated request returns HTTP 401. To test entitlement revocation while keeping the credential valid, use `Entitlements.revoke(subject)` in the trusted fixture. The partner tools disappear and calls return `ACCESS_DENIED`.
4. **Restore.** Exit the context and rerun the CLI for a fresh fixture. To compare against the prior app without any plan, pass a `PartnerUsage` without an entitlement register. Verify the original two-success quota with the usage test. Discard the synthetic process after testing.

```sh
python3 -m unittest discover -s tests -p 'test_mcp_entitlements.py' -v
python3 -m unittest discover -s tests -p 'test_mcp_usage.py' -v
python3 -m unittest discover -s tests -p 'test_mcp_outcomes.py' -v
```

## Evidence and failures

A nonzero exit or unexpected outcome is a failed pilot. Stop the local process, retain only the failed stage, elapsed time, test count and revision, and alert the maintainer. Investigate unexpected access before running any further integration tests. Never attach authorization headers, identities, prompts, request IDs, payloads or connection logs. This local test does not send alerts itself.

For synthetic reporting, `OutcomeReport` takes a trusted tenant resolver and one fixed, timezone-aware window. The start is inclusive and the end exclusive. Each trusted event ID counts once per tenant and kind. Track service successes and errors separately. Count an introduction only when accepted, a registration link click as an attempted handoff, and enrollment only on an independent program confirmation. Private categories below three events disappear along with any reconstructing totals. The report exposes no event IDs or person records.
