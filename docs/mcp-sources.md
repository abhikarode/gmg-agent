# GMG MCP public event and program sources

## Source decision on December 14, 2026

Use the [public Community Desk landing page](https://green-river-01309971e.5.azurestaticapps.net/) as a **limited, weekly snapshot** of upcoming events. Send members to [GMG Events](https://www.garjemarathi.com/events?cat=all) to confirm the current schedule. A separate curated program list links to official pages. The MCP server never calls the vendor's internal endpoint, follows caller-supplied URLs, collects attendee or RSVP fields, or registers a person.

A signed-out Chromium session on December 14 selected **Upcoming events** on GMG Events. The site's event response returned HTTP 200 with one record dated August 1, 2026. Its time and offset were 2 PM and +05:30. Applying the same future cutoff as the landing build leaves zero items. The deployed landing page also showed the explicit empty-calendar message. Its HTTP Last-Modified was December 3 at 01:24:22 UTC. That snapshot is stale. An empty snapshot does **not** establish that GMG has no upcoming activities. In particular the separately promoted [Each Woman Champion pilot](https://ewc.garjemarathi.com/#pilot) gives a December 20 launch date. A launch date alone cannot establish a public calendar event or enrollment window.

## Coverage and freshness

| Field | Signed-out GMG Events | Landing and MCP |
| --- | --- | --- |
| ID and title | Observed event_id and title | Up to three events. Numeric ID from the official event URL. Plain title only. |
| Dates and timezone | sdate, stime, fdate, ftime and numeric timezone offset appeared in the sample | Published local date and UTC display cutoff. The landing build uses the start instant, or local 23:59:59 if time is absent. No reliable start, end or IANA timezone survives the projection. |
| Status and venue | The sample had activate_status and approved_status. Meanings and cancellation handling are unconfirmed. | Only future display cutoffs qualify. No inferred cancellation, registration state or venue. Missing fields stay unknown. |
| Timestamp | The sample had created_time and change_time. No verified revision or deletion semantics. | snapshot_at uses the landing HTTP Last-Modified header, never the vendor record timestamp. fetched_at identifies the MCP fetch. A missing timestamp or snapshot older than eight days sets stale. |
| Registration | No universal registration link contract was verified | source_url always links to the official numeric event details page. registration_url stays null. Check the source for instructions. |

[Weekly refresh](../.github/workflows/refresh-community-home.yml) is scheduled Mondays at 12:27 UTC. [The build](../landing/build.mjs) uses the signed-out site's Upcoming filter. [The projection](../landing/public-events.mjs) validates IDs, calendar dates and offsets, orders by cutoff and deduplicates the returned page. It does not prove pagination coverage. A failed build or publish can leave the old page in place. The [December 8 run](https://github.com/abhikarode/gmg-agent/actions/runs/47970643027) failed at the Azure Static Web Apps publish step.

The MCP reader fetches only that landing host over HTTPS, rejects redirects and responses over 64 KiB, and caches a validated snapshot per process for 15 minutes. On fetch or markup failure it retries after one minute, marks the prior result stale and retains it for at most 24 hours after its last good fetch. Expired events are dropped even on a cache hit. Without a usable snapshot it returns EVENT_SOURCE_UNAVAILABLE. A newly published page replaces the whole snapshot, so a rescheduled URL is still the same ID.

Redacted example of one projected event, with placeholders for dates and ID

```json
{
  "id": "<numeric-id>",
  "title": "<public title>",
  "date": "YYYY-MM-DD",
  "listing_until_utc": "<UTC cutoff>",
  "timezone": null,
  "location": null,
  "registration_url": null,
  "source_url": "https://www.garjemarathi.com/events/<numeric-id>"
}
```

## Official program pages

The [GMG home page](https://www.garjemarathi.com/) links to initiatives separately from its public calendar. A signed-out read confirmed the following sources on December 14. The curated descriptions are reviewed manually. Confirm schedules and application availability on the official sites before taking action.

- [Each Woman Champion](https://ewc.garjemarathi.com/) describes participants, training in Maharashtra and pilot selection. Its [Apply section](https://ewc.garjemarathi.com/#contact) owns the next step.
- [Venture Catalyst](https://vcat.garjemarathi.com/) describes support for early-stage founders and links to its [startup page](https://vcat.garjemarathi.com/home/startups).
- [Innovation Academy](https://garjemarathi.com/page/faculty%20mission%20and%20purpose-1826) publishes its mission. No enrollment link or cohort eligibility was verified.
- Campus to Corporate and Mentoring redirected to sign-in in a fresh browser. Neither is used as a public data source. Program-specific calendars need separate confirmation from their owners.

## Vendor and operator decision

[AlmaShines event instructions](https://support.almashines.com/portal/en/kb/articles/how-to-create-an-event) cover administrative event creation and the [platform overview](https://www.almashines.io/alumni-platform/) describes event management. Neither establishes a supported public event API or metadata-only export for GMG. Tenant access, pagination, refresh guarantees, cancellations, timezone fields, authoritative registration links and export frequency remain unverified. No vendor credentials or private exports were used.

GMG's website operator should confirm an approved public metadata API or export with AlmaShines and confirm which program calendars are authoritative. Until then, the weekly projection and manually reviewed official program links are the fallback. Review the program links at least every 90 days. The tools flag a review older than 90 days as stale.
