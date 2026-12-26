let writingTipEl = null, writingTipT = null, writingTipFrame = 0;

function writingTipEnsure() {
  if (!writingTipEl) {
    writingTipEl = document.createElement("div");
    writingTipEl.className = "jrtip";
    writingTipEl.setAttribute("role", "tooltip");
    document.body.appendChild(writingTipEl);
  }
  return writingTipEl;
}
function writingTipPosition(target) {
  const tip = writingTipEl;
  if (!tip) return;
  const at = target.getBoundingClientRect(), box = tip.getBoundingClientRect();
  const clamp = (value, span) => Math.max(6, Math.min(value, span - 6));
  let top = at.top - box.height - 8;
  if (top < 6) top = at.bottom + 8;
  tip.style.left = `${clamp(at.left + at.width / 2 - box.width / 2, window.innerWidth - box.width)}px`;
  tip.style.top = `${clamp(top, window.innerHeight - box.height)}px`;
}
function writingTipShow(target) {
  const label = target.getAttribute("data-tip");
  if (!label) return;
  const tip = writingTipEnsure();
  tip.textContent = label;
  tip.classList.remove("on");
  writingTipPosition(target);
  writingTipFrame = requestAnimationFrame(() => { writingTipPosition(target); tip.classList.add("on"); });
}
function writingTipHide() {
  clearTimeout(writingTipT); writingTipT = null;
  cancelAnimationFrame(writingTipFrame);
  writingTipEl?.classList.remove("on");
}
for (const type of ["mouseover", "mouseout", "focusin", "focusout"]) {
  document.addEventListener(type, event => {
    const target = event.target.closest && event.target.closest("[data-tip]");
    if (!target || (type.startsWith("mouse") && target.contains(event.relatedTarget))) return;
    if (type.endsWith("out")) return writingTipHide();
    clearTimeout(writingTipT);
    if (type === "focusin") writingTipShow(target);
    else writingTipT = setTimeout(() => writingTipShow(target), 300);
  });
}
// A click may remove the control, and a tap has no pointer that would leave it.
for (const type of ["scroll", "click"]) document.addEventListener(type, () => writingTipHide(), true);

function relativeTime(iso) {
  const at = Date.parse(iso || "");
  if (isNaN(at)) return "";
  const minutes = Math.floor((Date.now() - at) / 60000), hours = Math.floor(minutes / 60), days = Math.floor(hours / 24);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes}m ago`;
  if (hours < 24) return `${hours}h ago`;
  if (days < 7) return `${days}d ago`;
  return new Date(at).toLocaleDateString(undefined, {month: "short", day: "numeric", timeZone: SJ_ZONE});
}

const WRITING_HEAT_MAX_MONTHS = 6;
const WRITING_HEAT_MIN_WEEKS = 4;
const WRITING_HEAT_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const WRITING_HEAT_ROWS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const writingHeatKey = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const writingHeatFromKey = key => { const [y, m, d] = key.split("-").map(Number); return new Date(y, m - 1, d); };
const writingHeatLevel = n => n <= 0 ? 0 : [1, 2, 3].includes(n) ? n : 4;

function writingHeatmapData(entries) {
  const counts = new Map();
  (entries || []).forEach(entry => {
    const raw = String(entry.date || ""), key = raw.length > 10 ? sjDate(raw) : raw;
    if (key) counts.set(key, (counts.get(key) || 0) + 1);
  });
  const today = writingHeatFromKey(sjToday()), todayKey = writingHeatKey(today);
  const cap = new Date(today), least = new Date(today);
  cap.setMonth(cap.getMonth() - WRITING_HEAT_MAX_MONTHS);
  least.setDate(least.getDate() - WRITING_HEAT_MIN_WEEKS * 7);
  const capKey = writingHeatKey(cap), leastKey = writingHeatKey(least);
  let start = [...counts.keys()].reduce((a, b) => b < a ? b : a, todayKey);
  if (start < capKey) start = capKey;
  if (start > leastKey) start = leastKey;
  // Whole weeks: from the start week's Sunday through this week's Saturday.
  const day = writingHeatFromKey(start), end = writingHeatFromKey(todayKey);
  day.setDate(day.getDate() - day.getDay());
  end.setDate(end.getDate() + 6 - end.getDay());
  const weeks = Math.max(1, Math.round((end.getTime() - day.getTime()) / T_DAY + 1) / 7);
  const columns = [];
  for (let week = 0; week < weeks; week++) {
    const column = [];
    for (let i = 0; i < 7; i++, day.setDate(day.getDate() + 1)) {
      const key = writingHeatKey(day);
      column.push({key, count: counts.get(key) || 0, future: key > todayKey || key < start, month: day.getMonth()});
    }
    columns.push(column);
  }
  const monthLabels = columns.map(() => "");
  let month = -1, labelled = -10;
  columns.forEach(([first], week) => {
    if (first.month === month) return;
    month = first.month;
    // A label less than 3 columns before the next one is dropped so they do not collide.
    if (labelled >= 0 && week - labelled < 3) monthLabels[labelled] = "";
    monthLabels[week] = WRITING_HEAT_MONTHS[month];
    labelled = week;
  });
  return {columns, monthLabels};
}
function writingHeatmapHtml(entries) {
  const {columns, monthLabels} = writingHeatmapData(entries);
  const monthRow = monthLabels.map(label => `<div class="jrhmonth">${label ? `<span>${esc(label)}</span>` : ""}</div>`).join("");
  const rowLabels = WRITING_HEAT_ROWS.map(label => `<div class="jrhrow-lbl">${label}</div>`).join("");
  const cellHtml = ({future, key, count}) => {
    if (future) return `<div class="jrhcell jrhcell-blank"></div>`;
    const date = writingHeatFromKey(key);
    const title = `${count} ${count === 1 ? "entry" : "entries"} · ${WRITING_HEAT_MONTHS[date.getMonth()]} ${date.getDate()}, ${date.getFullYear()}`;
    return `<button type="button" class="jrhcell jrhl${writingHeatLevel(count)}" data-key="${esc(key)}" data-tip="${esc(title)}"></button>`;
  };
  const cols = columns.map(column => `<div class="jrhcol">${column.map(cellHtml).join("")}</div>`).join("");
  return `<div class="jrheat">
    <div class="jreyebrow">Activity</div>
    <div class="jrhwrap">
      <div class="jrhmonths">${monthRow}</div>
      <div class="jrhbody">
        <div class="jrhrows">${rowLabels}</div>
        <div class="jrhcols">${cols}</div>
      </div>
    </div>
  </div>`;
}

function writingCard({id, title, updated, detail = "", icon = "", role, org, summary}) {
  const person = role !== undefined || org !== undefined;
  const line = (name, value) => `<div class="person-${name}" title="${esc(value || "")}">${esc(value || "")}</div>`;
  return `<button class="jrcard${person ? " person-card" : ""}" type="button" data-id="${esc(id)}"><div class="jrcrow1"><span class="jrctitle">${esc(title || "Untitled")}</span>${icon}</div>`
    + `${summary ? `<p class="jrcsummary">${esc(summary)}</p>` : ""}${person ? line("role", role) + line("org", org) : ""}`
    + `<div class="jrcfoot"><span>${updated ? esc(relativeTime(updated)) : ""}</span><span>${esc(detail)}</span></div></button>`;
}
