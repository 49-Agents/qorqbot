const _liveSince = {}; // project slug -> cursor of its last /live answer
let sideT, sidePending = false;
function refreshSideSoon() { clearTimeout(sideT); sideT = setTimeout(refreshSide, 800); }
async function refreshSide() {
  const {project} = state;
  if (!project || document.hidden || sidePending) return;
  sidePending = true;
  try {
    const since = _liveSince[project];
    const live = await pageRead(`/project/${project}/live${since ? `?since=${encodeURIComponent(since)}` : ''}`);
    if (state.project !== project) return;
    if (live?.since) _liveSince[project] = live.since;
    if (typeof rtFailureToasts === 'function') rtFailureToasts(live?.routine_failures);
  } catch (_) {} finally { sidePending = false; }
}
