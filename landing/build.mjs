import { copyFile, mkdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { chromium } from "playwright";
import { calendarUrl, escapeHtml, renderEvents, upcomingEvents } from "./public-events.mjs";

const feedUrl = "https://www.garjemarathi.com/feed?cat=34556";
const marker = "<!-- GMG_NEWS_ITEMS -->";
const eventMarker = "<!-- GMG_UPCOMING_EVENTS -->";
const dateFormat = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  year: "numeric",
  timeZone: "UTC",
});

async function readNews(page) {
  await page.goto(feedUrl, { waitUntil: "domcontentloaded", timeout: 25_000 });
  const titles = page.locator("#campus_feed_cards .ellipsis-2-lines.hover-primary");
  await titles.first().waitFor({ timeout: 25_000 });
  if (page.url() !== feedUrl) throw new Error("GMG NewsCorner redirected away from the public news category.");

  return page.locator("#campus_feed_cards > div").evaluateAll((cards) => cards.map((card) => ({
    title: card.querySelector(".ellipsis-2-lines.hover-primary")?.textContent?.trim(),
    date: card.querySelector(".icon-event_note + span")?.textContent?.trim(),
  })));
}

async function readCalendar(page) {
  const waitForEvents = () => page.waitForResponse((response) => {
    const url = new URL(response.url());
    return url.origin === new URL(calendarUrl).origin && url.pathname === "/api/events/getEvents";
  }, { timeout: 25_000 });

  const [initial] = await Promise.all([
    waitForEvents(),
    page.goto(calendarUrl, { waitUntil: "domcontentloaded", timeout: 25_000 }),
  ]);
  if (!initial.ok() || page.url() !== calendarUrl) throw new Error("The public GMG calendar did not load.");

  const [filtered] = await Promise.all([
    waitForEvents(),
    page.getByText("Upcoming events", { exact: true }).click({ timeout: 15_000 }),
  ]);
  if (!filtered.ok()) throw new Error("The GMG calendar could not return upcoming events.");
  return upcomingEvents((await filtered.json())?.data);
}

async function readSources() {
  const browser = await chromium.launch();
  try {
    // A fresh browser context reads the same public feed as a signed-out visitor.
    const options = { locale: "en-US", acceptDownloads: false };
    const [newsPage, calendarPage] = await Promise.all([browser.newPage(options), browser.newPage(options)]);
    return await Promise.all([readNews(newsPage), readCalendar(calendarPage)]);
  } finally {
    await browser.close();
  }
}

const destination = process.argv[2];
if (!destination) throw new Error("Provide a directory for the static site.");

const [news, events] = await readSources();
const headlines = news.flatMap(({ title, date }) => {
  if (!title || !date || !/^[A-Z][a-z]{2} \d{1,2}, \d{4}$/.test(date)) return [];
  const published = new Date(Date.parse(`${date} UTC`));
  if (!Number.isFinite(published.valueOf()) || published.valueOf() > Date.now()) return [];
  return [{ title, published }];
}).sort((first, second) => second.published - first.published).slice(0, 3);

// Fail before creating the deployment when the feed is unavailable or its markup changes.
if (headlines.length === 0) throw new Error("GMG NewsCorner returned no dated headlines. Keep the last published snapshot.");

const rows = headlines.map(({ title, published }) => {
  const lang = /\p{Script=Devanagari}/u.test(title) ? ' lang="mr"' : "";
  const date = published.toISOString().slice(0, 10);
  return `<li><time datetime="${date}">${dateFormat.format(published)}</time><span${lang}>${escapeHtml(title)}</span></li>`;
});
const template = await readFile(new URL("./index.html", import.meta.url), "utf8");
if (!template.includes(marker)) throw new Error("The landing page has no NewsCorner insertion point.");
if (!template.includes(eventMarker)) throw new Error("The landing page has no event insertion point.");

await mkdir(destination, { recursive: true });
for (const file of ["landing.css", "staticwebapp.config.json"]) {
  await copyFile(new URL(`./${file}`, import.meta.url), join(destination, file));
}
await copyFile(new URL("./landing.js", import.meta.url), join(destination, "landing-flex-desk.js"));
await copyFile(new URL("../public/garje-marathi-logo.png", import.meta.url), join(destination, "garje-marathi-logo.png"));
await copyFile(new URL("../app/icon.jpg", import.meta.url), join(destination, "gmg-favicon.jpg"));
const page = template.replace(marker, () => `<ul class="news-list">${rows.join("")}</ul>`)
  .replace(eventMarker, () => renderEvents(events));
await writeFile(join(destination, "index.html"), page);
console.log(`Built landing page with ${headlines.length} headlines and ${events.length} upcoming GMG calendar events.`);
