if (agentWorkspaceEmbedded()) {
  window.agentWorkspaceReady = agentWorkspaceBootEmbedded();
} else {
agentWorkspaceShellStart();
// Not awaited: the read gives up after 1.5 s and a late answer repaints through `agent-mode-changed`.
if (typeof agentMode !== 'undefined') void agentMode.load();
onChange(['action_logs', 'signoffs', 'jobs_routines'], null, refreshSide);
setInterval(refreshSide, 60000);
// The walkthrough starts even when the preflight is missing, throws or rejects.
loadProject().then(() => accountGate.boot()).then(async () => { try { await agentClients.preflight(); } catch (_) {} }).then(() => onboarding.boot());
replyNotifications.start();
waitingMark.start();
connectEvents();
if (typeof extensionsLoad === 'function') {
  const idle = typeof requestIdleCallback === 'function' ? requestIdleCallback : fn => setTimeout(fn, 0);
  idle(() => { void extensionsLoad(); });
}
}
