// ---------------------------------------------------------------- live updates of the open project
// One small read per refresh: failed routines (js/routines.js) and Signoffs that changed (js/signoffs.js).
const _liveSince = {};    // project -> the last /live response's cursor, so the next poll asks for changes only
let sideT;
function refreshSideSoon() { clearTimeout(sideT); sideT = setTimeout(refreshSide, 800); }
let sidePending = false;
async function refreshSide() {
  if (!state.project || document.hidden || sidePending) return;
  sidePending = true;
  try {
    const project = state.project, since = _liveSince[project];
    const live = await pageRead(`/project/${project}/live` + (since ? `?since=${encodeURIComponent(since)}` : ""));
    if (state.project !== project) return;
    if (live && live.since) _liveSince[project] = live.since;
    if (typeof rtFailureToasts === "function") rtFailureToasts(live && live.routine_failures);
  } catch (_) { /* The next refresh asks again. */ } finally { sidePending = false; }
}
