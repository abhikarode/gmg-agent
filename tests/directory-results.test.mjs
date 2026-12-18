import assert from "node:assert/strict";
import test from "node:test";
import { directoryQuery, memberKey, parseDirectoryResults } from "../directory-results.ts";

test("a directory response yields browseable members and clean profile links", () => {
  const people = parseDirectoryResults(`Found 2 member(s):

**Example Member**
- 🔗 https://www.linkedin.com/in/example/?utm_source=app
- 💼 Software Engineer at Example
- 📍 San Jose, California
- Source: Company and title from LinkedIn export

**Another Member**
- 🔗 https://notlinkedin.com/in/another/
`);
  assert.deepEqual(people, [
    { name: "Example Member", linkedin: "https://www.linkedin.com/in/example/",
      location: "San Jose, California", source: "Company and title from LinkedIn export",
      work: "Software Engineer at Example" },
    { name: "Another Member" },
  ]);
  assert.notEqual(memberKey(people[0]), memberKey(people[1]));
});

test("search uses the existing directory API without assuming that chat prose is a profile", () => {
  assert.equal(directoryQuery("Bay Area", " Design "), "Find members Bay Area Design");
  assert.equal(directoryQuery("", "Example Member"), "Find members Example Member");
  assert.deepEqual(parseDirectoryResults("No members found matching your search."), []);
  assert.deepEqual(parseDirectoryResults("**Example Member**\n- An AI-generated suggestion"), []);
});

test("a reviewed LinkedIn profile summary has its own source label", () => {
  const [member] = parseDirectoryResults(`Found 1 member(s):

**Example Member**
- 🔗 https://www.linkedin.com/in/example/
- LinkedIn profile summary: Builds tools for designers.
`);
  assert.equal(member.summary, "Builds tools for designers.");
  assert.equal(member.summarySource, "LinkedIn profile");
});

test("AC-001.1: trims leading and trailing spaces from the place", () => {
  assert.equal(directoryQuery(" Bay Area ", "Design"), "Find members Bay Area Design");
});

test("AC-001.2: omits a place containing only spaces", () => {
  assert.equal(directoryQuery("   ", "Design"), "Find members Design");
});

test("AC-001.3: collapses repeated spaces inside the term", () => {
  assert.equal(directoryQuery("Bay Area", "Product   Design"), "Find members Bay Area Product Design");
});

test("AC-001.4: handles padded terms and empty places", () => {
  assert.equal(directoryQuery("Bay Area", " Design "), "Find members Bay Area Design");
  assert.equal(directoryQuery("", "Example Member"), "Find members Example Member");
  assert.equal(directoryQuery("", " \tExample\n  Member "), "Find members Example Member");
});

test("AC-002.1: collapses runs of whitespace inside the place", () => {
  assert.equal(directoryQuery("Bay   Area", "Design"), "Find members Bay Area Design");
  assert.equal(directoryQuery("Bay\t\nArea", "Design"), "Find members Bay Area Design");
});

test("AC-002.2: omits a place containing a single space", () => {
  assert.equal(directoryQuery(" ", "Design"), "Find members Design");
});

test("AC-002.3: exports a two-argument function that returns a query string", () => {
  assert.equal(directoryQuery.length, 2);
  assert.equal(typeof directoryQuery("Bay Area", "Design"), "string");
  assert.equal(directoryQuery(" Bay Area ", " Design "), "Find members Bay Area Design");
});

test("AC-003.1: builds the query synchronously without calling fetch", (t) => {
  const fetchStub = t.mock.method(globalThis, "fetch", () => {
    throw new Error("Unexpected fetch call");
  });

  const query = directoryQuery(" Bay Area ", "Design");
  assert.equal(fetchStub.mock.callCount(), 0);
  assert.equal(typeof query, "string");
  assert.equal(query, "Find members Bay Area Design");
});
