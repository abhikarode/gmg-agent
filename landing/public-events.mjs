export const calendarUrl = "https://www.garjemarathi.com/events?cat=all";

const localDate = /^\d{4}-\d{2}-\d{2}$/;
const zoneOffset = /^[+-](?:(?:0\d|1[0-3]):[0-5]\d|14:00)$/;
const twelveHourTime = /^(0?[1-9]|1[0-2]):([0-5]\d)\s+(AM|PM)$/i;
const twentyFourHourTime = /^([01]\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?$/;
const formatDate = new Intl.DateTimeFormat("en-US", {
  month: "short", day: "numeric", year: "numeric", timeZone: "UTC",
});

export function escapeHtml(value) {
  const entities = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  return value.replace(/[&<>"']/g, (character) => entities[character]);
}

function timeOnCalendar(value) {
  const time = typeof value === "string" ? value.trim() : "";
  if (!time) return "23:59:59";
  if (twentyFourHourTime.test(time)) return time.length === 5 ? time + ":00" : time;
  const match = twelveHourTime.exec(time);
  if (!match) return null;
  const hour = Number(match[1]) % 12 + (match[3].toUpperCase() === "PM" ? 12 : 0);
  return String(hour).padStart(2, "0") + ":" + match[2] + ":00";
}

function publicEvent(row) {
  if (!row || typeof row !== "object") return null;
  const id = String(row.event_id);
  const title = typeof row.title === "string" ? row.title.trim().replace(/\s+/g, " ") : "";
  const date = row.sdate;
  const zone = row.timezone;
  if (!/^\d{1,12}$/.test(id) || !title || typeof date !== "string" || !localDate.test(date)
      || typeof zone !== "string" || !zoneOffset.test(zone)) return null;
  const day = new Date(date + "T00:00:00Z");
  const time = timeOnCalendar(row.stime);
  if (!Number.isFinite(day.valueOf()) || !day.toISOString().startsWith(date) || time === null) return null;
  const until = new Date(date + "T" + time + zone);
  return { id, title, date, until, label: formatDate.format(day) };
}

export function upcomingEvents(rows, now = Date.now()) {
  if (!Array.isArray(rows)) throw new Error("GMG calendar returned an unexpected event list.");
  const validated = rows.map(publicEvent).filter(Boolean);
  if (rows.length && !validated.length) throw new Error("GMG calendar returned no recognizable event records.");

  const upcoming = validated.filter((event) => event.until.valueOf() > now)
    .sort((first, second) => first.until - second.until);
  const seen = new Set();
  return upcoming.filter(({ id }) => {
    if (seen.has(id)) return false;
    seen.add(id);
    return true;
  }).slice(0, 3);
}

export function renderEvents(events) {
  if (!events.length) return "<p>No upcoming events are currently listed on the calendar.</p>";
  const items = events.map(({ id, title, date, until, label }) => {
    const language = /\p{Script=Devanagari}/u.test(title) ? ' lang="mr"' : "";
    return '<li data-until="' + until.toISOString() + '"><time datetime="' + date + '">' + label
      + '</time><a class="text-link" href="https://www.garjemarathi.com/events/' + id + '"' + language
      + '>' + escapeHtml(title) + '</a></li>';
  });
  return '<ul class="news-list">' + items.join("") + "</ul>";
}
