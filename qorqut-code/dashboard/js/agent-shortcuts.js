(() => {
  let armed = null, busy = false; // armed: null while Tab is up, else whether this Tab press may fire
  const reset = () => { armed = null; };
  const openOrdubashy = async () => {
    if (busy) return;
    busy = true;
    try {
      const found = (await loadGlobalAgentProfiles()).find(agent => agent.role?.id === 'ordubashy' && globalRosterAgent(agent));
      if (found) await agentsOpen(found.agent_id);
      else say('This agent is not available.', {error: true});
    } catch (error) {
      say(uiFailure(error, {load: true}), {error: true});
    } finally { busy = false; }
  };
  document.addEventListener('keydown', event => {
    const {key, target, shiftKey} = event;
    if (event.isComposing || event.altKey || event.ctrlKey || event.metaKey) return;
    if (key === 'Tab') {
      if (!event.repeat) armed = !shiftKey && !(target instanceof Element && target.closest('input,textarea,select,[contenteditable]:not([contenteditable="false"]),.xterm,.agentchat,[role="dialog"]'))
        && !document.querySelector('.overlay');
    } else if (armed && !shiftKey && key.toLowerCase() === 'o') {
      event.preventDefault();
      event.stopImmediatePropagation();
      reset();
      void openOrdubashy();
    }
  }, true);
  document.addEventListener('keyup', event => { if (event.key === 'Tab') reset(); }, true);
  window.addEventListener('blur', reset);
})();
