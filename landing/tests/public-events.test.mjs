import assert from "node:assert/strict";
import test from "node:test";
import { renderEvents, upcomingEvents } from "../public-events.mjs";

const now = Date.parse("2026-12-02T12:00:00Z");
const fixture = (event_id, values = {}) => ({
  event_id, title: "Synthetic GMG event", sdate: "2026-12-20", stime: "02:00 PM",
  timezone: "+05:30", ...values,
});

test("orders upcoming public events by instant, omits started events, and caps the list", () => {
  const events = upcomingEvents([
    fixture("1", { sdate: "2026-12-01" }), fixture("2", { sdate: "2026-12-25" }),
    fixture("3", { sdate: "2026-12-03", stime: "03:00 AM" }), fixture("4"),
    fixture("5", { sdate: "2026-12-19" }), fixture("3", { sdate: "2026-12-26" }),
  ], now);
  assert.deepEqual(events.map(({ id }) => id), ["3", "5", "4"]);
  assert.equal(events[0].label, "Dec 3, 2026");
  assert.equal(events[0].until.toISOString(), "2026-12-02T21:30:00.000Z");
  assert.equal(upcomingEvents([fixture("3", { sdate: "2026-12-03", stime: "03:00 AM" })],
    Date.parse("2026-12-02T21:30:00Z")).length, 0);
});

test("keeps a date-only event through its published local day", () => {
  const [event] = upcomingEvents([fixture("10", { sdate: "2026-12-03", stime: null })], now);
  assert.equal(event.until.toISOString(), "2026-12-03T18:29:59.000Z");
});

test("escapes the public title and links to the original event by validated ID", () => {
  const html = renderEvents(upcomingEvents([
    fixture("28", { title: 'मराठी <script>alert("fixture")</script>', url: "https://example.test/" }),
  ], now));
  assert.match(html, /data-until="2026-12-20T08:30:00.000Z"/);
  assert.match(html, /href="https:\/\/www\.garjemarathi\.com\/events\/28" lang="mr"/);
  assert.match(html, /&lt;script&gt;alert\(&quot;fixture&quot;\)&lt;\/script&gt;/);
  assert.doesNotMatch(html, /<script>|example\.test/);
});

test("distinguishes an empty calendar from an unusable source", () => {
  assert.match(renderEvents(upcomingEvents([], now)), /No upcoming events/);
  assert.throws(() => upcomingEvents(undefined, now), /unexpected event list/);
  assert.throws(() => upcomingEvents([fixture('9"'), fixture("11", { sdate: "2026-02-30" })], now),
    /no recognizable event records/);
});
