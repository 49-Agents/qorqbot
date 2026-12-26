const RT_ICONS = {
  active: lnSvg('<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
  logs: lnSvg('<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5M12 7v5l3 2"/>'),
};
function rtScope(scope) {
  const {label, ico} = LN_SCOPE_BY_KEY[scope] || LN_SCOPE_BY_KEY.project;
  return `<span class="lnscopeico" title="${esc(label)}" aria-label="${esc(label)}">${ico}</span>`;
}
function rtTime(value, zone) {
  if (!value || !Number.isFinite(Date.parse(value))) return '—';
  const format = extra => new Intl.DateTimeFormat('en-US', {weekday: 'short', month: 'short', day: 'numeric',
    hour: '2-digit', minute: '2-digit', hour12: false, timeZoneName: 'short', ...extra}).format(new Date(value));
  try { return format(zone && {timeZone: zone}); } catch (_) { return format(); }
}
function rtNext(value, now = Date.now()) {
  const hours = (Date.parse(value) - now) / 3600000;
  if (!Number.isFinite(hours)) return 'Not scheduled';
  if (hours <= 0) return 'Due now';
  if (hours < 1) return 'In less than 1 hour';
  return hours < 48 ? `In ${Math.ceil(hours)} hours` : `In ${Math.ceil(hours / 24)} days`;
}
function rtFailureToasts(rows) {
  let stored;
  try { stored = JSON.parse(localStorage.getItem('routine-failures-seen') || '[]'); } catch (_) {}
  const seen = new Set(Array.isArray(stored) ? stored.filter(id => typeof id === 'string' && id) : []);
  for (const row of (rows || []).slice().reverse()) {
    const id = row.id || row.run;
    if (!id || seen.has(id)) continue;
    const detail = row.error?.message || (row.runs || []).map(run => run.stderr_tail).find(Boolean);
    const scope = row.scope !== 'global' ? state.project : row.target === 'root' ? 'Global' : 'All projects';
    const body = [scope, detail || (row.rc != null ? `rc ${row.rc}` : ''), row.end].filter(Boolean).join(' · ');
    seen.add(id);
    if (typeof desktopNotify !== 'undefined') {
      desktopNotify.send({kind: 'routines', title: `Routine failed: ${row.name || row.routine}`, body, tag: 'routine:' + id});
    }
  }
  localStorage.setItem('routine-failures-seen', JSON.stringify([...seen].slice(-500)));
}
