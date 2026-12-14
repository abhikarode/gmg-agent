# Member agent access

The [search revision](search-parity.md) supersedes the original website-only result rule.
The roster restriction for callers remains in force.

## Constitution and scope
Keep the Desk and the independent HTTPS service on Flex. Preserve the existing LinkedIn sign-in, current GMG roster check and existing Desk directory. No partner billing, private exports, inference calls or unsolicited messages. Treat every client and every tool argument as untrusted. Provide an independent stop switch and keep the $10 pilot target.

## Specification and decisions
A member adds the remote /mcp endpoint to a compatible client, signs in with LinkedIn on the Desk, sees the requesting app and return host, and explicitly permits bounded read access. Client names are self-asserted. Refusal returns no access. Registration alone grants nothing. Treat the linked roster key and member id together as identity and check the current matched generation on each request. The Desk can invalidate all grants. Show only active website members and minimize professional fields. No imported network-only records, direct contacts or roster identifiers.

## Plan and tasks
1. Finish #17, #18, #24, #26, #27, #30, #33 and #34 in local fixtures on the reviewed Desk search release. Do not surface synthetic tools to members.
2. Verify events and program sources (#20). Publish only attributable results with unavailable or stale states.
3. Add isolated managed identity host (#11), scoped Blob access, lifecycle, bounded logging, PKCE, one-time grants, short access and rotating refresh, immediate revocation, per-user and aggregate quota.
4. Verify with synthetic clients, denial/replay/revocation tests and both repo verifiers. Check the live Desk archive before deploying. Exercise HTTPS with the SDK, measure the pilot and document restore and cost (#31).
5. Keep paid enrollment, unconsented introductions, private reporting and any unverified third-party client claims out of the hosted pilot. No new LinkedIn callback.

## Convergence
A successful hosted test requires protected discovery, first tool success and revoked-session denial. Capture only statuses, counts, timings and deployment ids. Keep the prior Desk ZIP and stop the independent host on rollback. A local synthetic success is never member sign-in evidence.
