# Projects & Requests for the Bay Area CoE

Bay Area CoE coordinators can turn an idea into a project with a concrete deliverable and named volunteer roles. Verified GMG members can volunteer and see the project through delivery. The first cohort will choose its own project and coordinator.

## Acceptance

- A Projects steward with CoE access can publish a Bay Area CoE project with a title, brief, deliverable, application deadline, and up to five named roles with open slots. With the feature enabled, verified GMG members on the CoE access list can browse projects and volunteer.
- A member can apply for one role per project, optionally add a note, and withdraw while the application is pending. Members see their own status and confirmed slot counts. The coordinator sees applicant names and notes and can confirm or decline each application.
- The coordinator can start a project after confirming at least one volunteer. Starting closes pending applications and locks the team. Completion requires a written outcome and can include an HTTPS artifact link. Members can see the outcome and open the artifact.
- A coordinator can publish an optional work plan with task titles, owner display names, and progress only. Configured Projects stewards see the work plan and its latest update date. Member responses omit the plan, including when they open a direct project link. An empty owner appears as Unassigned. A blank status appears as Not reported and never implies progress.
- The coordinator can replace the work plan or update one task status without replacing the rest of the plan. A stale edit cannot silently overwrite a newer plan. Volunteers can view their own assignment.
- The Desk checks the current GMG roster and the configured CoE access list by stable member ID on every Projects request. The navigation link uses this same check. Direct project reads and writes from verified members outside the list return 404, including for Projects stewards. An unset or empty list denies access. Third-party form submissions, non-coordinator management, overbooking, and conflicting updates are rejected.

## Implementation and verification

Reuse the Flex Desk session, navigation, visual system, loading indicators, and same-origin form protection. Store the project and applications together in a private Azure Table entity. Use conditional writes to keep team capacity and lifecycle transitions consistent. Browse and update requests use no inference calls and require no always-ready instances.

For HackFest, publish display-safe fields from the planning worksheet. Drop comments, contacts, and unrelated tabs. The worksheet remains the planning source and the project coordinator updates the published plan in the Desk. The Desk reads the work plan in the existing project snapshot, with no additional service or live spreadsheet request.

Run the Projects unit and Flex browser suites with synthetic identities, then run the repository verification manifest. The browser workflow covers publishing, volunteering, coordinator review, and delivery in Chromium and WebKit. Validate the source ZIP before deployment. The Azure runbook describes opt-in and table-scoped permissions.
