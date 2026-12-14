import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createInterface } from "node:readline";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium, webkit } from "playwright";

const fixturePath = fileURLToPath(new URL("./flex_oidc_fixture.py", import.meta.url));
const fixturePicture = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVQIHWP4DwABAQEAG7buVgAAAABJRU5ErkJggg==", "base64",
);

function mockLinkedInPicture(context) {
  return context.route(/^https:\/\/media\.licdn(?:-ei)?\.com\/dms\/image\//, route =>
    route.request().url().endsWith("unavailable-photo")
      ? route.fulfill({ status: 404 })
      : route.fulfill({ contentType: "image/png", body: fixturePicture }));
}

test("LinkedIn sign-in through the Flex HTTP adapter", { timeout: 60_000 }, async (t) => {
  const fixture = spawn("python3", [fixturePath], { stdio: ["ignore", "pipe", "inherit"] });
  t.after(() => fixture.kill());
  const lines = createInterface({ input: fixture.stdout });
  const [port] = await Promise.race([
    once(lines, "line"),
    once(fixture, "exit").then(([code]) => { throw new Error(`Flex fixture exited with status ${code}`); }),
  ]);
  assert.match(port, /^\d+$/);
  const desk = `https://127.0.0.1:${port}`;
  const issuer = `https://localhost:${port}`;

  for (const engine of [chromium, webkit]) {
    await t.test(engine.name(), async (browserTest) => {
      const browser = await engine.launch();
      browserTest.after(() => browser.close());

      const scenarios = [
        { name: "approved", callback: 200 },
        { name: "stale-cookie", callback: 200 },
        { name: "redirect-cookie-stale", callback: 200 },
        { name: "azure-cookie-encoding", callback: 200 },
        { name: "unsafe-picture", callback: 200 },
        { name: "unavailable-picture", callback: 200 },
        { name: "unmatched", callback: 403, message: /couldn’t match this address/ },
        { name: "expired", callback: 401, message: /sign-in attempt is no longer active/ },
        { name: "timeout", callback: 503, message: /sign-in service is temporarily unavailable/ },
      ];

      for (const scenario of scenarios) {
        await browserTest.test(scenario.name, async () => {
          const context = await browser.newContext({ ignoreHTTPSErrors: true });
          try {
            await mockLinkedInPicture(context);
            await context.addCookies([{ name: "fixture-scenario", value: scenario.name, url: issuer }]);
            if (scenario.name === "stale-cookie") {
              await context.addCookies([{ name: "__Host-gmg-flex-desk", value: "unreadable-old-session", url: desk, secure: true }]);
            }
            if (scenario.name === "redirect-cookie-stale") {
              await context.addCookies([
                { name: "__Host-gmg-flex-desk-v2", value: "unreadable-desk-session", url: desk, secure: true },
                { name: "fixture-ignore-redirect-cookie", value: "1", url: desk },
              ]);
            }
            if (scenario.name === "azure-cookie-encoding") {
              await context.addCookies([{ name: "fixture-azure-cookie-encoding", value: "1", url: desk }]);
            }
            const page = await context.newPage();
            page.setDefaultTimeout(12_000);
            if (scenario.name === "unmatched") await page.setViewportSize({ width: 390, height: 844 });
            await page.goto(issuer, { waitUntil: "domcontentloaded" });
            const completion = scenario.callback === 200
              ? page.waitForResponse((response) => new URL(response.url()).pathname === "/api/desk/complete")
              : null;
            const [callback] = await Promise.all([
              page.waitForResponse((response) => new URL(response.url()).pathname === "/api/callback/linkedin"),
              page.getByRole("link", { name: "Continue with LinkedIn" }).click(),
            ]);
            assert.equal(callback.status(), scenario.callback);
            assert.equal((await callback.allHeaders())["cache-control"], "no-store");

            if (scenario.callback === 200) {
              const callbackCookies = await callback.headerValues("set-cookie");
              assert.ok(!callbackCookies.some((cookie) => cookie.startsWith("__Host-gmg-flex-desk")));
              const joined = await completion;
              assert.equal(joined.status(), 200);
              assert.equal((await joined.allHeaders()).location, undefined);
              assert.equal(joined.request().method(), "POST");
              const target = `${desk}/api/desk?from=linkedin&session=v2`;
              await page.waitForURL(target);
              assert.doesNotMatch(await page.locator('main').innerText(), /GMG-S2/);
              await page.getByRole("heading", { name: "Find people by expertise", exact: true }).waitFor();
              await page.getByRole("button", { name: "Find matches" }).waitFor();
              assert.equal(await page.getByRole("link", { name: "By expertise", exact: true }).getAttribute("aria-current"), "page");
              const accountName = page.locator("header .account-name");
              const expectedName = {
                approved: "Maya <QA> & Patil", "azure-cookie-encoding": "Maya Susare",
                "unsafe-picture": "Fixture No Photo", "unavailable-picture": "Fixture No Photo",
              };
              assert.equal(await accountName.innerText(), expectedName[scenario.name] ?? "Signed in");
              assert.equal(await accountName.locator("*").count(), 0);
              const picture = page.locator(".account-avatar img");
              if (scenario.name === "approved") {
                await page.waitForFunction(() => document.querySelector(".account-avatar img")?.naturalWidth > 0);
                assert.equal(await picture.getAttribute("referrerpolicy"), "no-referrer");
              } else {
                await picture.waitFor({ state: "detached" });
              }
              const cookies = await context.cookies(desk);
              const session = cookies.find((cookie) => cookie.name === "__Host-gmg-flex-desk-v2");
              assert.ok(session?.secure && session.httpOnly && session.sameSite === "Lax");
              assert.match(session.value, /^[A-Za-z0-9_-]+$/);
              assert.ok(!cookies.some((cookie) => cookie.name === "__Host-gmg-flex-oauth"));
              if (scenario.name === "approved") {
                assert.equal(await page.getByRole("link", { name: "Projects & Requests Beta", exact: true }).count(), 0);
                await testNameSearch(page);
                await page.getByRole("link", { name: "Garje Marathi Global Community Desk home" }).click();
                await page.getByRole("heading", { name: "Find people by expertise", exact: true }).waitFor();
                assert.equal(await page.getByRole("textbox", { name: /What do you need/ }).inputValue(), "");
                await page.getByRole("link", { name: "Ask GMG", exact: true }).click();
                assert.equal(await page.getByRole("link", { name: "Projects & Requests Beta", exact: true }).count(), 0);
                await page.getByRole("textbox", { name: "Ask about the GMG community" }).fill("Who works ate AWS?");
                await page.getByRole("button", { name: "Ask GMG", exact: true }).click();
                const answer = page.getByRole("region", { name: "Ask GMG answer" });
                await answer.getByText("Showing 1–10 of 12").waitFor();
                await answer.getByRole("button", { name: "Next", exact: true }).click();
                await answer.getByText("Showing 11–12 of 12").waitFor();
                await answer.getByRole("link", { name: /Synthetic Network Contact/ }).waitFor();
                assert.match(await answer.innerText(), /Amazon Web Services[\s\S]*LinkedIn export/);
                assert.doesNotMatch(await answer.innerText(), /Private Donor/);
                assert.equal(new URL(page.url()).search, "");
                await answer.getByRole("button", { name: "Previous" }).click();
                await answer.getByText("Showing 1–10 of 12").waitFor();
                for (const place of ["Colorado", "Edinburgh"]) {
                  await page.locator("#gmg-question").fill(`Who lives in ${place}?`);
                  await page.getByRole("button", { name: "Ask GMG", exact: true }).click();
                  await answer.getByRole("heading", { name: `Recorded location · ${place}` }).waitFor();
                  assert.doesNotMatch(await answer.innerText(), /Distant Member|University of Edinburgh/);
                  assert.match(await answer.innerText(), place === "Colorado" ? /Denver, Colorado/ : /No profiles list/);
                }
                await testLocationChanges(page);
                await page.setViewportSize({ width: 320, height: 800 });
                const agents = desk + "/api/desk/agents";
                const ticket = engine.name()[0].repeat(43);
                const finish = "https://fixture-agent.azurewebsites.net/finish?ticket=" + ticket;
                await page.route(finish, route => route.fulfill({ contentType: "text/plain", body: "Grant returned" }));
                await page.goto(agents + "?ticket=" + ticket);
                await page.getByRole("button", { name: "Allow read access" }).click();
                await page.getByText("Grant returned").waitFor();
                await page.goto(agents);
                await page.getByRole("button", { name: "Disconnect all apps" }).click();
                await page.getByText(/All connected apps have lost access/).waitFor();
                const signOut = page.getByRole("button", { name: "Sign out" });
                assert.equal(await accountName.innerText(), "Maya <QA> & Patil");
                assert.equal(await page.locator("header").evaluate(header => header.scrollWidth <= header.clientWidth), true);
                await signOut.click();
                await page.getByRole("heading", { name: "You’re signed out" }).waitFor();
                assert.equal(await accountName.count(), 0);
                assert.equal(await signOut.count(), 0);
                await page.goto(target);
              }
              await context.clearCookies({ name: "__Host-gmg-flex-desk-v2" });
              assert.equal((await page.reload({ waitUntil: "domcontentloaded" })).status(), 401);
              await page.getByText(/couldn’t open your session after sign-in/).waitFor();
            } else {
              await page.getByText(scenario.message).waitFor();
              assert.ok(!((await context.cookies(desk)).some((cookie) => cookie.name === "__Host-gmg-flex-desk-v2")));
            }
            const gmgWebsite = page.getByRole("link", { name: "Open GMG website", exact: true });
            if (scenario.name === "unmatched") {
              assert.equal(await page.getByRole("heading", { name: "Check your GMG profile email" }).count(), 1);
              assert.equal(await gmgWebsite.getAttribute("href"), "https://www.garjemarathi.com/");
              assert.ok(await gmgWebsite.isVisible());
              const guidance = await page.locator("main").innerText();
              assert.match(guidance, /LinkedIn verified unmatched@example[.]test/);
              assert.match(guidance, /add this email to your existing GMG profile/);
              assert.match(guidance, /After the directory updates/);
              assert.doesNotMatch(guidance, /\bmember@example[.]test\b/);
            } else {
              assert.equal(await gmgWebsite.count(), 0);
            }
            assert.equal(await page.getByRole("link", { name: "Try LinkedIn sign-in again" }).count(), 1);
            assert.equal(await page.getByRole("button", { name: "Find member" }).count(), 0);
            assert.equal(await page.locator("header .desk-account").count(), 0);
          } finally {
            await context.close();
          }
        });
      }

      await browserTest.test("a project moves from publishing to volunteering to delivery", async () => {
        const board = `${desk}/api/desk/projects`;
        const title = `Bilingual workshop fixture · ${engine.name()}`;
        const date = new Date(Date.now() + 7 * 86_400_000).toISOString().slice(0, 10);
        const contexts = [];
        async function signIn(scenario) {
          const context = await browser.newContext({ ignoreHTTPSErrors: true, viewport: { width: 390, height: 844 } });
          contexts.push(context);
          await mockLinkedInPicture(context);
          await context.addCookies([{ name: "fixture-scenario", value: scenario, url: issuer }]);
          const page = await context.newPage();
          page.setDefaultTimeout(10_000);
          await page.goto(issuer, { waitUntil: "domcontentloaded" });
          await page.getByRole("link", { name: "Continue with LinkedIn" }).click();
          await page.getByRole("heading", { name: "Find people by expertise", exact: true }).waitFor();
          return page;
        }

        async function openBoard(page) {
          await page.getByRole("link", { name: "Projects & Requests Beta", exact: true }).click();
          await page.waitForURL(board);
          await page.getByRole("heading", { name: "Projects & Requests Beta", exact: true }).waitFor();
        }

        try {
          const lead = await signIn("project-steward");
          await openBoard(lead);
          await lead.getByLabel("Project title").fill(title);
          await lead.getByLabel("What are you working on?").fill("Assemble a synthetic workshop for the pilot test.");
          await lead.getByLabel("What will the team deliver?").fill("A bilingual workshop kit.");
          await lead.getByLabel(/Apply by/).fill(date);
          await lead.locator('[name="role_title_1"]').fill("Workshop facilitator");
          for (const [index, role] of ["Transcription", "Editing", "Publishing", "Sponsor outreach"].entries()) {
            const row = index + 2;
            await lead.locator(`[name="role_title_${row}"]`).fill(role);
            await lead.locator(`[name="role_capacity_${row}"]`).fill("1");
          }
          await lead.getByRole("button", { name: "Publish and open recruiting", exact: true }).click();
          await lead.getByRole("heading", { name: title, exact: true }).waitFor();
          await lead.getByText("Sponsor outreach", { exact: true }).waitFor();
          const projectUrl = lead.url().split("?")[0];
          assert.match(projectUrl, /\/api\/desk\/projects\/[0-9a-f]{32}$/);
          const outsider = await signIn("approved");
          for (const url of [board, projectUrl]) {
            const response = await outsider.goto(url, { waitUntil: "domcontentloaded" });
            assert.equal(response.status(), 404);
            assert.ok(!(await response.text()).includes(title));
          }
          const outsiderPost = await outsider.request.post(projectUrl, {
            headers: { Origin: desk },
            form: { action: "apply", role_id: "fixture-role" },
          });
          assert.equal(outsiderPost.status(), 404);

          await lead.getByText(/viewing this project as its coordinator/).waitFor();
          const review = lead.locator("#volunteer-requests > summary");
          const emptyReview = lead.getByText("No volunteer requests yet.", { exact: true });
          assert.equal(await emptyReview.isVisible(), false);
          await review.click();
          await emptyReview.waitFor();
          await review.press("Enter");
          await emptyReview.waitFor({ state: "hidden" });
          assert.equal(await lead.getByRole("link", { name: "Volunteer for a role" }).count(), 0);
          assert.equal(await lead.getByRole("button", { name: "Request to volunteer" }).count(), 0);

          await lead.getByRole("link", { name: "View work plan" }).click();
          const workPlan = lead.getByRole("region", { name: "Work plan" });
          await workPlan.getByLabel("Paste Task, Owner, and Status columns").fill(
            "Task\tOwner\tStatus\nDraft participant guide\tFixture Coordinator\t\nRun practice session\t\tNot started",
          );
          await workPlan.getByRole("button", { name: "Publish work plan" }).click();
          await workPlan.getByRole("row", { name: /Draft participant guide Fixture Coordinator Not reported/ }).waitFor();
          assert.equal(new URL(lead.url()).hash, "#work-plan");
          await workPlan.locator('summary[aria-label="Update progress for Draft participant guide"]').click();
          await workPlan.getByLabel("Progress for Draft participant guide", { exact: true }).selectOption("Done");
          await workPlan.getByRole("button", { name: "Save progress for Draft participant guide" }).click();
          await workPlan.getByText("1 of 2 marked done", { exact: true }).waitFor();
          await workPlan.getByRole("row", { name: /Run practice session Unassigned Not started/ }).waitFor();
          assert.equal(await workPlan.getByRole("table").evaluate(table => table.scrollWidth <= table.clientWidth), true);

          const volunteer = await signIn("project-volunteer");
          await openBoard(volunteer);
          await volunteer.waitForFunction(() => document.querySelector(".account-avatar img")?.naturalWidth > 0);
          assert.equal(await volunteer.locator(".account-name").innerText(), "Fixture Volunteer");
          assert.equal(await volunteer.getByRole("link", { name: "Publish a project" }).count(), 0);
          const detail = await volunteer.goto(`${projectUrl}#work-plan`, { waitUntil: "domcontentloaded" });
          assert.equal(detail.status(), 200);
          assert.doesNotMatch(await detail.text(), /Draft participant guide|Run practice session|plan_revision/);
          assert.equal(await volunteer.getByRole("link", { name: "View work plan" }).count(), 0);
          assert.equal(await volunteer.locator("#work-plan").count(), 0);
          await volunteer.getByRole("link", { name: "Volunteer for a role" }).click();
          assert.equal(new URL(volunteer.url()).hash, "#volunteer-roles");
          assert.equal(await volunteer.getByText(/viewing this project as its coordinator/).count(), 0);
          assert.equal(await volunteer.locator("#volunteer-requests").count(), 0);
          await volunteer.getByRole("radio", { name: /Workshop facilitator/ }).check();
          await volunteer.getByLabel(/Note to the coordinator/).fill("Synthetic private volunteer note.");
          await volunteer.getByRole("button", { name: "Request to volunteer" }).click();
          await volunteer.getByText("Awaiting review", { exact: true }).waitFor();
          assert.equal(await volunteer.getByText("Synthetic private volunteer note.").count(), 0);

          await lead.goto(projectUrl, { waitUntil: "domcontentloaded" });
          await review.click();
          await lead.getByText("Synthetic private volunteer note.", { exact: true }).waitFor();
          await lead.getByRole("button", { name: "Accept Fixture Volunteer for Workshop facilitator" }).click();
          await lead.getByText("Volunteer confirmed for the role.", { exact: true }).waitFor();
          assert.equal(await lead.locator("#volunteer-requests").evaluate(section => section.open), true);
          await lead.getByRole("button", { name: "Start project" }).click();
          await lead.getByLabel("What did the team deliver?").fill("The fixture team completed the bilingual workshop kit.");
          await lead.getByLabel(/Link to the work/).fill("https://example.test/workshop-kit");
          await lead.getByRole("button", { name: "Publish outcome" }).click();
          await lead.getByRole("heading", { name: "What the team delivered" }).waitFor();

          await volunteer.goto(projectUrl, { waitUntil: "domcontentloaded" });
          await volunteer.getByText("The fixture team completed the bilingual workshop kit.").waitFor();
          assert.equal(await volunteer.getByRole("link", { name: /View project work/ }).getAttribute("href"),
            "https://example.test/workshop-kit");
          assert.equal(await volunteer.getByText("Accepted", { exact: true }).count(), 1);
          assert.equal(await volunteer.getByRole("heading", { name: "Manage project" }).count(), 0);
          assert.ok(await volunteer.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
        } finally {
          await Promise.all(contexts.map((context) => context.close()));
        }
      });
    });
  }
});

async function testNameSearch(page) {
  await page.getByRole("link", { name: "Find people", exact: true }).click();
  assert.equal(new URL(page.url()).searchParams.get("view"), "name");
  const name = page.getByRole("searchbox", { name: "Name or part of a name" });
  const results = page.getByRole("region", { name: "Search results" });
  await name.fill("Testpr");
  await page.getByRole("button", { name: "Find member" }).click();
  await results.getByText("Showing 1–10 of 11").waitFor();
  await results.getByRole("button", { name: "Next", exact: true }).click();
  await results.getByText("Showing 11–11 of 11").waitFor();
  assert.equal(await results.getByRole("heading", { level: 3 }).innerText(), "Testprefix Person 11");
  assert.equal(await name.inputValue(), "Testpr");
  assert.doesNotMatch(page.url(), /Testpr/i);
  for (const query of ["Anil", "Kadlag", "Anil Kad", "Anil Kadlag"]) {
    await name.fill(query);
    const [response] = await Promise.all([
      page.waitForResponse(result => result.request().method() === "POST" && new URL(result.url()).pathname === "/api/desk"),
      page.getByRole("button", { name: "Find member", exact: true }).click(),
    ]);
    assert.equal(response.status(), 200);
    await results.getByRole("heading", { name: "Anil Kadlag", exact: true }).waitFor();
    if (query === "Anil Kadlag") {
      assert.equal(await results.getByRole("heading", { level: 3 }).first().innerText(), "Anil Kadlag");
    }
  }
}

async function testLocationChanges(page) {
  await page.getByRole("link", { name: "By expertise", exact: true }).click();
  await page.setViewportSize({ width: 375, height: 812 });
  const need = page.getByRole("textbox", { name: /What do you need/ });
  const find = page.getByRole("button", { name: "Find matches" });
  assert.equal(await need.getAttribute("placeholder"), null);
  assert.equal(await find.isDisabled(), true);
  for (const topic of ["AI", "scm"]) {
    await need.fill(topic);
    assert.equal(await find.isEnabled(), true);
    assert.equal(await need.evaluate(field => field.checkValidity()), true);
  }
  await need.fill("  short   ");
  assert.equal(await find.isDisabled(), true);
  await page.getByRole("button", { name: "Startup funding" }).click();
  assert.equal(await need.inputValue(), "Startup funding");
  assert.equal(await find.isEnabled(), true);
  await find.click();
  await page.getByRole("heading", { name: "Suggested people" }).waitFor();
  const first = page.locator(".member-list li").first();
  await first.getByText("Example Mentor").click();
  await first.getByText("Investor · Studio").waitFor();
  assert.match(await first.innerText(), /Member expertise · Finance/);
  assert.match(await first.innerText(), /LinkedIn profile not listed/);
  assert.equal(await first.locator("a").count(), 0);
  assert.equal(await page.getByRole("link", { name: "Example Partner on LinkedIn" }).getAttribute("href"),
    "https://www.linkedin.com/in/example-fixture");
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await need.fill("Help with startup finances");
  const location = page.getByRole("combobox", { name: /Location/ });
  assert.equal(await page.getByLabel("Location optional", { exact: true }).evaluate(element => element.tagName), "SELECT");
  const search = async (expectedPlace, expectedPreset = expectedPlace) => {
    const [response] = await Promise.all([
      page.waitForResponse(result => result.request().method() === "POST" && new URL(result.url()).pathname === "/api/desk/people"),
      page.getByRole("button", { name: "Find matches" }).click(),
    ]);
    assert.equal(response.status(), 200);
    const data = new URLSearchParams(response.request().postData());
    assert.equal(data.get("place"), expectedPlace);
    assert.equal(data.get("place_preset"), expectedPreset);
    await page.getByRole("heading", { name: "Suggested people" }).waitFor();
    assert.equal(await page.locator("#people-location").inputValue(), expectedPlace);
  };

  await location.selectOption({ label: "Bay Area" });
  await search("Bay Area");
  assert.equal(await location.inputValue(), "Bay Area");
  await location.selectOption({ label: "San Jose" });
  await search("San Jose");
  assert.equal(await location.inputValue(), "San Jose");
  await location.selectOption({ label: "Other location…" });
  const custom = page.getByRole("textbox", { name: "Other location" });
  const hint = page.getByText("Enter a city or region, or choose Anywhere.", { exact: true });
  for (const invalid of ["", "   ", " Anywhere ", "कुठेही"]) {
    await custom.fill(invalid);
    assert.ok(await hint.isVisible());
    assert.ok(await find.isDisabled());
    assert.equal(await custom.evaluate(field => field.checkValidity()), false);
    await custom.press("Enter");
    assert.equal(await location.inputValue(), "__custom__");
    assert.equal(await page.locator("#people-search").getAttribute("aria-busy"), null);
  }
  await custom.fill("Toronto");
  assert.ok(await find.isEnabled());
  await search("Toronto", "__custom__");
  assert.ok(await custom.isVisible());
  await custom.clear();
  assert.ok(await find.isDisabled());
  await location.selectOption({ label: "Anywhere" });
  await search("");
  assert.equal(await location.inputValue(), "");
}
