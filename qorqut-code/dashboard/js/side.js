// ---------------------------------------------------------------- side rail
// Side refresh: the last 30 log actions, fetched once per refresh, never more. They feed the toasts (and the
// `#log` list if a page ever has one; the right rail is gone for now).
const LOG_N = 30;
const _logSeen = {};      // project -> Set of log ids already on screen, so only actions logged since the last fetch toast
const _liveSince = {};    // project -> the last /live response's cursor, so the next poll asks for changes only
let sideT;
function refreshSideSoon() { clearTimeout(sideT); sideT = setTimeout(refreshSide, 800); }
let sidePending = false;
async function refreshSide() {
  if (!state.project || document.hidden || sidePending) return;
  sidePending = true;
  try {
  const project = state.project;
  const since = _liveSince[project];
  const liveUrl = `/project/${project}/live` + (since ? `?since=${encodeURIComponent(since)}` : "");
  const results = await Promise.allSettled([pageRead(`/project/${project}/log?n=${LOG_N}`), pageRead(liveUrl)]);
  if (results.some(result => result.status === "rejected")) return;
  const [log, live] = results.map(result => result.value);
  if (state.project !== project) return;
  const rows = Array.isArray(log) ? log.slice(0, LOG_N) : [];
  logToasts(project, rows);
  if (live && live.since) _liveSince[project] = live.since;
  if (typeof rtFailureToasts === "function") rtFailureToasts(live && live.routine_failures);
  if (typeof sgLivePaint === "function") sgLivePaint(project, live);
  } catch (_) { /* Keep the last good sidebar snapshot. */ } finally { sidePending = false; }
}

// When an entry happened, precision-aware: a backfilled day has no time, an hour shows HH:00, and the
// stored anchor of either is never shown as an exact time. Stored dates retain the record's timezone.
function logWhen(e) {
  const raw = String(e.ts || ""), precision = e.time_precision || "instant";
  const zone = e.time_zone || e.occurred?.time_zone || SJ_ZONE;
  const day = e.occurred_date || sjDate(raw, zone);
  if (precision === "day") return { day, time: "", full: day ? `${day}, time unknown` : "" };
  if (precision === "hour") { const time = `${String(e.occurred_hour).padStart(2, "0")}:00`; return { day, time, full: `${day} ${time}` }; }
  return { day, time: sjTime(raw, zone), full: sjDateTime(raw, {dateStyle:"medium", timeStyle:"short"}, zone) || raw };
}

// New log entries, oldest first so the toasts read in order; the first fetch of a project only seeds the set.
function logToasts(project, rows) {
  const key = e => e.id || `${e.ts}|${e.summary}`;
  const seen = _logSeen[project];
  if (!seen) { _logSeen[project] = new Set(rows.map(key)); return; }
  rows.filter(e => !seen.has(key(e))).reverse().forEach(e => {
    seen.add(key(e));
    const who = String(e.actor || "").replace(/^(agent|human|system):/, "");
    if (typeof notify === "function") notify({ text: e.summary || e.tag || "action", sub: `${logWhen(e).time || logWhen(e).day} · ${who}` });
  });
}
