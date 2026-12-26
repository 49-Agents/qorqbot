// What the other screens show of a routine: its scope icon, its next run and its times, and the notice of a failed run.
const RT_ICONS = {
  active: lnSvg('<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
  logs: lnSvg('<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5M12 7v5l3 2"/>'),
};
function rtScope(scope) {
  const info = LN_SCOPE_BY_KEY[scope] || LN_SCOPE_BY_KEY.project;
  return `<span class="lnscopeico" title="${esc(info.label)}" aria-label="${esc(info.label)}">${info.ico}</span>`;
}
function rtTime(value, zone) {
  if (!value || !Number.isFinite(Date.parse(value))) return '—';
  const options = {weekday:'short', month:'short', day:'numeric', hour:'2-digit', minute:'2-digit', hour12:false, timeZoneName:'short'};
  try { return new Intl.DateTimeFormat('en-US', {...options, ...(zone ? {timeZone:zone} : {})}).format(new Date(value)); }
  catch (_) { return new Intl.DateTimeFormat('en-US', options).format(new Date(value)); }
}
function rtNext(value,now=Date.now()) {
  const hours=(Date.parse(value)-now)/3600000;
  if(!Number.isFinite(hours))return 'Not scheduled';
  if(hours<=0)return 'Due now';
  if(hours<1)return 'In less than 1 hour';
  return hours<48?`In ${Math.ceil(hours)} hours`:`In ${Math.ceil(hours/24)} days`;
}
// A failed run is told once per browser, as a desktop notification where the owner turned those on.
function rtFailureToasts(rows) {
  let prior;
  try { prior=JSON.parse(localStorage.getItem('routine-failures-seen') || '[]'); } catch (_) { prior=[]; }
  const seen=new Set((Array.isArray(prior) ? prior : []).filter(x=>typeof x === 'string' && x));
  (rows || []).slice().reverse().forEach(row=>{
    const id = row.id || row.run;
    if (!id || seen.has(id)) return;
    const detail = row.error && row.error.message || (row.runs || []).map(x=>x.stderr_tail).find(Boolean);
    const scope = row.scope === 'global' ? (row.target === 'root' ? 'Global' : 'All projects') : state.project;
    const sub=[scope,detail || (row.rc != null ? `rc ${row.rc}` : ''),row.end].filter(Boolean).join(' · ');
    seen.add(id);
    if(typeof desktopNotify!=='undefined')desktopNotify.send({kind:'routines',title:`Routine failed: ${row.name || row.routine}`,body:sub,tag:'routine:'+id});
  });
  localStorage.setItem('routine-failures-seen',JSON.stringify([...seen].slice(-500)));
}
