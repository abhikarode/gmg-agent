import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createInterface } from "node:readline";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium, webkit } from "playwright";

const fixturePath = fileURLToPath(new URL("./flex_oidc_fixture.py", import.meta.url));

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
        { name: "unmatched", callback: 403, message: /couldn’t match this address/ },
        { name: "expired", callback: 401, message: /sign-in attempt is no longer active/ },
        { name: "timeout", callback: 503, message: /sign-in service is temporarily unavailable/ },
      ];

      for (const scenario of scenarios) {
        await browserTest.test(scenario.name, async () => {
          const context = await browser.newContext({ ignoreHTTPSErrors: true });
          try {
            await context.addCookies([{ name: "fixture-scenario", value: scenario.name, url: issuer }]);
            if (scenario.name === "stale-cookie") {
              await context.addCookies([{ name: "__Host-gmg-flex-desk", value: "unreadable-old-session", url: desk, secure: true }]);
            }
            const page = await context.newPage();
            page.setDefaultTimeout(12_000);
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
              assert.equal(joined.status(), 303);
              assert.equal(joined.request().method(), "POST");
              const target = `${desk}/api/desk?from=linkedin&session=v2`;
              await page.waitForURL(target);
              await page.getByRole("button", { name: "Find member" }).waitFor();
              const cookies = await context.cookies(desk);
              const session = cookies.find((cookie) => cookie.name === "__Host-gmg-flex-desk-v2");
              assert.ok(session?.secure && session.httpOnly && session.sameSite === "Lax");
              assert.ok(!cookies.some((cookie) => cookie.name === "__Host-gmg-flex-oauth"));
              await context.clearCookies({ name: "__Host-gmg-flex-desk-v2" });
              assert.equal((await page.reload({ waitUntil: "domcontentloaded" })).status(), 401);
              await page.getByText(/couldn’t open your session after sign-in/).waitFor();
            } else {
              await page.getByText(scenario.message).waitFor();
              assert.ok(!((await context.cookies(desk)).some((cookie) => cookie.name === "__Host-gmg-flex-desk-v2")));
            }
            assert.equal(await page.getByRole("link", { name: "Try LinkedIn sign-in again" }).count(), 1);
            assert.equal(await page.getByRole("button", { name: "Find member" }).count(), 0);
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
          await context.addCookies([{ name: "fixture-scenario", value: scenario, url: issuer }]);
          const page = await context.newPage();
          page.setDefaultTimeout(10_000);
          await page.goto(issuer, { waitUntil: "domcontentloaded" });
          await page.getByRole("link", { name: "Continue with LinkedIn" }).click();
          await page.getByRole("link", { name: "Projects & Requests" }).click();
          await page.waitForURL(board);
          return page;
        }

        try {
          const lead = await signIn("project-steward");
          await lead.getByLabel("Project title").fill(title);
          await lead.getByLabel("What are you working on?").fill("Assemble a synthetic workshop for the pilot test.");
          await lead.getByLabel("What will the team deliver?").fill("A bilingual workshop kit.");
          await lead.getByLabel(/Apply by/).fill(date);
          await lead.locator('[name="role_title_1"]').fill("Workshop facilitator");
          await lead.getByRole("button", { name: "Publish and open recruiting", exact: true }).click();
          await lead.getByRole("heading", { name: title, exact: true }).waitFor();
          const projectUrl = lead.url().split("?")[0];
          assert.match(projectUrl, /\/api\/desk\/projects\/[0-9a-f]{32}$/);

          const volunteer = await signIn("approved");
          assert.equal(await volunteer.getByRole("link", { name: "Publish a project" }).count(), 0);
          await volunteer.getByRole("link", { name: title }).click();
          await volunteer.getByRole("radio", { name: /Workshop facilitator/ }).check();
          await volunteer.getByLabel(/Note to the coordinator/).fill("Synthetic private volunteer note.");
          await volunteer.getByRole("button", { name: "Request to volunteer" }).click();
          await volunteer.getByText("Awaiting review", { exact: true }).waitFor();
          assert.equal(await volunteer.getByText("Synthetic private volunteer note.").count(), 0);

          await lead.goto(projectUrl, { waitUntil: "domcontentloaded" });
          await lead.getByText("Synthetic private volunteer note.", { exact: true }).waitFor();
          await lead.getByRole("button", { name: "Accept Fixture Volunteer for Workshop facilitator" }).click();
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
