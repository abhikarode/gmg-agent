# Projects & Requests for the Bay Area CoE

Bay Area CoE coordinators can turn an idea into a project with a concrete deliverable and named volunteer roles. Verified GMG members can volunteer and see the project through delivery. The first cohort will choose its own project and coordinator.

## Acceptance

- A configured GMG member can publish a Bay Area CoE project with a title, brief, deliverable, application deadline, and up to five named roles with open slots. Other members can browse projects when the feature is enabled.
- A member can apply for one role per project, optionally add a note, and withdraw while the application is pending. Members see their own status and confirmed slot counts. The coordinator sees applicant names and notes and can confirm or decline each application.
- The coordinator can start a project after confirming at least one volunteer. Starting closes pending applications and locks the team. Completion requires a written outcome and can include an HTTPS artifact link. Members can see the outcome and open the artifact.
- The Desk checks the current GMG roster on every request. The feature flag defaults off. Third-party form submissions, non-coordinator management, overbooking, and conflicting updates are rejected. The pilot is visible to verified members and scoped to Bay Area CoE projects.

## Implementation and verification

Reuse the Flex Desk session, navigation, visual system, loading indicators, and same-origin form protection. Store the project and applications together in a private Azure Table entity. Use conditional writes to keep team capacity and lifecycle transitions consistent. Browse and update requests use no inference calls and require no always-ready instances.

Run the Projects unit and Flex browser suites with synthetic identities, then run the repository verification manifest. The browser workflow covers publishing, volunteering, coordinator review, and delivery in Chromium and WebKit. Validate the source ZIP before deployment. The Azure runbook describes opt-in and table-scoped permissions.
