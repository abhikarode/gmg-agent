# Community Desk search feedback

## Goal and boundaries
A signed-in member can reach every name and employer match, understand why a result appears, and inspect the professional information available. Use existing authorized, read-only search. Keep sign-in, roster, source records, topic updates, and the WhatsApp response limit unchanged. Use synthetic fixtures before the approved Flex Desk rollout. Verify the signed-in site read-only. Do not change the roster, source data, MCP or WhatsApp service.

## Decisions and plan
1. Keep the existing order of exact, whole-word and prefix name matches. Resolve employer questions deterministically from the recorded employer. Page both lists in tens using same-origin POSTs and the current authorized snapshot. Show totals, range and previous/next navigation without putting queries in URLs or sending them to a model.
2. Reuse card markup and safe data projections. Give expertise results a keyboard-accessible profile, show absent fields explicitly, and display only validated links. Use generic labels even for older snapshots. Listing the source does not demonstrate consent. Confirm permitted uses before widening access.
3. Retain separate records unless a stable identity links them. Flag matching names and employers as possible overlaps. Withhold the optional connections file’s unreliable titles before the URL merge. Keep website roles intact. Do not infer employment from titles, guess cities, or transplant a profile URL. State that recorded work may be outdated.
4. Keep example text outside the empty input. Enforce the eight-character minimum and make the funding example match its label. Broaden funding terms and valid Bay Area location variants while requiring supporting evidence.

5. Require a nonblank place when Other location is selected. Retain the search on error. Anywhere remains an explicit choice. Use only recorded location fields for residence queries and counts, including when the same words occur in unrelated employers.

## Verification tasks
- Traverse all 99 employer results and a multi-page partial name search. Check first, last, empty and invalid pages, order, authorization, escaping, and a fresh search.
- Exercise private legacy source strings, conflicting roles, missing data and rejected links. Confirm no conflation or contact details in rendered results.
- Test funding synonyms against unrelated terms and missing or contradictory locations. Check the form, profiles and navigation in a local browser.
- Run the repository verification manifest and inspect the local Flex package for template inclusion.
- Reject blank and whitespace custom locations in browsers and on the server before matching. Verify the Colorado and Edinburgh regressions, residence paging, counts and employer queries. Compare the active Flex package to the reviewed source and run the deployment heartbeat.
