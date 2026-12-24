// Routines use the journal/notes rail, learning scope icons, and shared dialogs/toasts.
let rtData = null, rtRuns = null, rtProject = null, rtGeneration = 0;
let rtPage = 'active', rtShowPaused = false, rtDialog = null;
let rtPreviewTimer = null, rtPreviewGeneration = 0, rtError = null;
const rtCache = new Map();
let rtPending = null;
const rtGlobal = () => state.scope === 'global';
const rtContextProject = () => state.project;
const rtContextKey = () => rtGlobal() ? 'global' : state.project;
const rtVisible = () => tView === 'routines';
function rtSuspend() {
  rtGeneration++; rtPreviewGeneration++; clearTimeout(rtPreviewTimer);
  if (rtDialog) { rtDialog.close(); rtDialog = null; }
}

const RT_ICONS = {
  active: lnSvg('<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
  logs: lnSvg('<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5M12 7v5l3 2"/>'),
};
const rtMoney = n => '$' + Number(n || 0).toFixed(4);
const rtEndpoint = (global, project = state.project) => global ? '/root/routines' : `/project/${encodeURIComponent(project)}/routines`;
const rtKey = row => row.key || `${row.scope}/${row.location || ''}/${row.id}`;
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
function tPaintRoutines() {
  if (rtProject !== rtContextKey()) {
    if (rtDialog) rtDialog.close();
    rtDialog = null; rtProject = rtContextKey();
    const cached = rtCache.get(rtProject);
    rtData = cached?.data || null; rtRuns = cached?.runs || null; rtError = null; rtGeneration++;
  }
  rtRender(); rtRefresh();
}
function rtRefresh() {
  const key = JSON.stringify([rtContextKey(), rtGeneration, rtPage]);
  if (rtPending?.key === key) return rtPending.promise;
  const pending = {};
  pending.promise = rtLoad().finally(() => { if (rtPending === pending) rtPending = null; });
  pending.key = JSON.stringify([rtContextKey(), rtGeneration, rtPage]);
  rtPending = pending;
  return pending.promise;
}
async function rtLoad() {
  if (!rtVisible() || !rtGlobal() && !rtContextProject()) return;
  const project = rtContextProject(), key = rtContextKey(), global = rtGlobal(), generation = ++rtGeneration;
  const current = () => key === rtContextKey() && generation === rtGeneration && rtVisible();
  const base = rtEndpoint(global, project);
  try {
    const [data, logs] = await Promise.all([api(base), rtPage === 'logs' ? api(base + '/runs?n=50') : Promise.resolve(null)]);
    if (!current()) return;
    if (!data || !Array.isArray(data.routines)) throw new Error(data && data.error || 'Could not load routines');
    if (logs !== null && !Array.isArray(logs)) throw new Error(logs && logs.error || 'Could not load run history');
    rtData = global ? {...data, routines:data.routines.filter(row => row.scope === 'global'),
      current:data.current?.definition_ref_json?.scope === 'global' ? data.current : null,
      queued:(data.queued || []).filter(row => row.definition_ref_json?.scope === 'global'),
      invalid:(data.invalid || []).filter(row => row.namespace === 'global')} : data;
    if (logs !== null) rtRuns = global ? logs.filter(row => row.scope === 'global') : logs;
    rtCache.set(key, {data:rtData, runs:rtRuns});
    rtError = null;
    rtRender();
  } catch (error) {
    if (current()) { rtError = error.message || 'Could not load routines'; rtRender(); }
  }
}
function rtRows() {
  const seen = new Set();
  return (rtData && rtData.routines || []).filter(row => {
    const key = rtKey(row); if (seen.has(key)) return false; seen.add(key); return true;
  }).sort((a,b) => (a.status === 'paused') - (b.status === 'paused') || String(a.next || '').localeCompare(String(b.next || '')) || a.name.localeCompare(b.name));
}
function rtNext(value,now=Date.now()) {
  const hours=(Date.parse(value)-now)/3600000;
  if(!Number.isFinite(hours))return 'Not scheduled';
  if(hours<=0)return 'Due now';
  if(hours<1)return 'In less than 1 hour';
  return hours<48?`In ${Math.ceil(hours)} hours`:`In ${Math.ceil(hours/24)} days`;
}
function rtChart(row){
  if(!rtData?.hourly)return '<span class="rtchart-empty">History unavailable</span>';
  const slots=rtData.hourly.routines[rtKey(row)] || Array.from({length:48},(_,i)=>({hour:new Date(Date.parse(rtData.hourly.start)+i*3600000).toISOString(),succeeded:0,failed:0}));
  const max=Math.max(1,...slots.map(x=>x.succeeded));
  const points=slots.map((x,i)=>({x:22+i*218/47,y:64-x.succeeded/max*60}));
  return `<svg class="global-spark rtchart" viewBox="0 0 244 70" role="img" aria-label="Successful runs per hour over the last 48 hours; red dots show failures"><path class="global-spark-grid" d="M22 64H240"/><polyline class="global-spark-line" points="${points.map(p=>p.x+','+p.y).join(' ')}"/>${slots.map((slot,i)=>`<circle class="${slot.failed?'rt-failure':'global-spark-point'}" cx="${points[i].x}" cy="${points[i].y}" r="${slot.failed?3:2}"><title>${esc(slot.hour)}: ${slot.succeeded} succeeded, ${slot.failed} failed</title></circle>`).join('')}</svg>`;
}
function rtRoutineRow(row) {
  const next = row.status === 'paused' ? (row.paused_reason ? 'Paused · ' + row.paused_reason : 'Paused') : row.scheduling_available === false ? row.scheduling_unavailable_reason || 'Scheduling unavailable' : rtNext(row.next);
  const current = rtData.current && rtData.current.key === row.key;
  return `<article class="rtrow" data-key="${esc(rtKey(row))}">
    ${rtScope(row.scope)}<button class="rttitle" data-action="detail" title="${esc(row.name)}">${esc(row.name)}</button>
    <div class="rtmeta" title="${esc(next)}">${current ? '<span class="rtok">Running</span><span class="sep">·</span>' : ''}${esc(next)}</div>
    <div class="rtchart-wrap">${rtChart(row)}</div></article>`;
}
function rtRunRow(run, index) {
  const costTitle = (run.scope === 'global' ? 'Total for this global run' : 'Cost of this project run') + (rtCostNote(run) ? ' · ' + rtCostNote(run) : '');
  return `<article class="rtrow rtrunrow" data-run="${index}">
    ${rtScope(run.scope)}<button class="rttitle" data-action="run-detail" title="${esc(run.name || run.routine)}">${esc(run.name || run.routine)}</button>
    <div class="rtmeta" title="${esc(rtTime(run.start, run.zone))}"><span class="${run.ok ? 'rtok' : 'rtfail'}">${rtRunState(run)}</span><span class="sep">·</span><time>${esc(rtTime(run.start, run.zone))}</time><span class="sep">·</span>${esc(run.seconds)}s</div>
    <span class="rtprice" title="${esc(costTitle)}">${rtMoney(run.usd)}</span></article>`;
}
function rtCostNote(run) {
  if (typeof run.usage_complete === 'boolean') return run.usage_complete ? '' : 'Some usage was not reported; the recorded cost may be incomplete.';
  return (run.runs || []).some(x => !x.model) ? 'Some usage was not reported; the recorded cost may be incomplete.' : '';
}
function rtRunState(run) {
  return run.running ? 'Running' : run.ok ? 'Succeeded' : run.state === 'cancelled' ? 'Cancelled' : 'Failed';
}
function rtRender() {
  if (!rtVisible()) return;
  const body = $('#tbody'); if (!body) return;
  body.classList.add('rt');
  if (!rtGlobal() && !rtContextProject()) { body.innerHTML = '<div class="jrfaint jrfaint-pad">Pick a project first.</div>'; return; }
  const rows = rtRows(), active = rows.filter(r => r.status === 'active'), paused = rows.length - active.length;
  const logs = Array.isArray(rtRuns) ? rtRuns : [];
  const visible = rtShowPaused ? rows : active;
  const isLog = rtPage === 'logs';
  const current = rtData && rtData.current, queued = rtData && rtData.queued || [];
  const status = rtError ? 'Unavailable' : !rtData ? 'Loading…' : !rtData.enabled ? 'Runner disabled' : current ? `${current.routine} running · ${current.seconds}s` : queued.length ? `${queued.length} queued` : '';
  const problem = rtError || rtData && rtData.error || isLog && rtRuns && rtRuns.error;
  body.innerHTML = `<div class="rtworkspace"><section class="rtcontent"><header class="jrhhead"><div class="rttoggle" role="group" aria-label="Routines view">
    <button class="jricon ${!isLog?'on':''}" data-page="active" aria-label="Routines" aria-pressed="${!isLog}">${RT_ICONS.active}</button>
    <button class="jricon ${isLog?'on':''}" data-page="logs" aria-label="Recent runs" aria-pressed="${isLog}">${RT_ICONS.logs}</button></div></header>
    ${!isLog ? `<div class="rttoolbar"><span class="rtmuted" title="${esc(rtData && rtData.last_sweep || '')}">${esc(status)}</span>${paused ? `<label class="rtpaused"><input id="rtpaused" type="checkbox" ${rtShowPaused ? 'checked' : ''}>Show paused</label>` : ''}</div>` : ''}
    ${problem ? `<p class="rtfail" role="alert">${esc(problem)} <button class="btn quiet" id="rtretry">Retry</button></p>` : ''}
    <div class="rtlist">${!rtData ? (rtError ? '' : '<p class="jrfaint jrfaint-pad">Loading routines…</p>') : isLog ? (logs.length ? logs.map(rtRunRow).join('') : '<p class="jrfaint jrfaint-pad">No runs yet.</p>') : (visible.length ? visible.map(rtRoutineRow).join('') : '<p class="jrfaint jrfaint-pad">No active routines.</p>')}</div>
    ${!isLog && rtData && (rtData.invalid || []).length ? `<details class="mkchain rtissues"><summary>${rtData.invalid.length} invalid definitions</summary>${rtData.invalid.map(x => `<p class="rtfail">${esc(x.routine_id || x.file)}: ${esc(x.error)}</p>`).join('')}</details>` : ''}
    </section></div>`;
  body.querySelectorAll('[data-page]').forEach(el => el.onclick = () => { rtPage = el.dataset.page; rtRender(); rtRefresh(); });
  body.querySelectorAll('.rtrow[data-key]').forEach(el => el.onclick = e => {
    const button = e.target.closest('[data-action]'); if (!button) return;
    const row = rows.find(r => rtKey(r) === el.dataset.key); if (!row) return;
    if (button.dataset.action === 'detail') return rtDetail(row);
  });
  body.querySelectorAll('.rtrunrow').forEach(el => el.onclick = () => rtRunDetail(logs[Number(el.dataset.run)]));
  const retry = $('#rtretry'); if (retry) retry.onclick = rtRefresh;
  const show = $('#rtpaused');
  if (show) show.onchange = () => { rtShowPaused = show.checked; rtRender(); };
}
function rtDetail(row) {
  const fields = [
    ['Next scheduled',row.status === 'paused' ? 'Paused' : rtTime(row.next,row.zone)],
    ['Program',row.program], ['Arguments',JSON.stringify(row.arguments || {})],
    ['Timeout',row.timeout + ' seconds'], ['Target',{root:'Global','each-project':'Each project',project:'This project'}[row.target || 'project'] || row.target],
    ...(row.paused_reason && row.status === 'paused' ? [['Paused because',row.paused_reason]] : []),
    ...(row.scheduling_available === false ? [['Scheduling',row.scheduling_unavailable_reason || 'Unavailable']] : []),
  ];
  rtDialog = modal({title:esc(row.name),width:620,body:`<div class="tdetail rtdetail"><div class="rtscope">${rtScope(row.scope)}</div><div class="flds">${fields.map(([label,value])=>`<span class="k">${label}</span><span class="v">${esc(value)}</span>`).join('')}</div><p>${esc(row.why)}</p></div>`,actions:[
    {label:'Close',onClick:close=>close()},
  ]});
}
function rtRunDetail(run) {
  if (!run) return;
  const result = rtRunState(run);
  const models = [...new Set((run.runs || []).map(x => x.model).filter(Boolean))].join(', ');
  rtDialog = modal({title:esc(run.name || run.routine),width:680,body:`<div class="tdetail rtdetail"><div class="rtscope">${rtScope(run.scope)}<span class="${run.ok ? 'rtok' : 'rtfail'}">${result}</span><span class="rtprice">${rtMoney(run.usd)}</span></div>
    <div class="flds"><span class="k">Started</span><span class="v">${esc(rtTime(run.start,run.zone))}</span><span class="k">Duration</span><span class="v">${esc(run.seconds)} seconds</span>${models ? `<span class="k">Model</span><span class="v">${esc(models)}</span>` : ''}</div>
    ${rtCostNote(run) ? `<p class="rtmuted">${rtCostNote(run)}</p>` : ''}
    ${(run.runs || []).map(x=>`<details class="mkchain rtoutput" ${(run.runs || []).length === 1 ? 'open' : ''}><summary>${esc(x.slug === 'root' ? 'Global' : x.slug)} · ${rtRunState({...x,running:['queued','running','applying','waiting_signoff','cancel_requested'].includes(x.state)})}${x.rc != null ? ' · rc ' + esc(x.rc) : ''}</summary><pre>${esc(x.stdout_tail || 'No additional output.')}${x.stderr_tail ? '\n\nError: ' + esc(x.stderr_tail) : ''}${x.git_error ? '\nCommit error: ' + esc(x.git_error) : ''}</pre></details>`).join('')}</div>`,actions:[{label:'Close',onClick:close=>close()}]});
}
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
    seen.add(id);notify({text:`Routine failed: ${row.name || row.routine}`,sub,color:'var(--danger)'});
    if(typeof desktopNotify!=='undefined')desktopNotify.send({kind:'routines',title:`Routine failed: ${row.name || row.routine}`,body:sub,tag:'routine:'+id});
  });
  localStorage.setItem('routine-failures-seen',JSON.stringify([...seen].slice(-500)));
}
