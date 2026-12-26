// Hold Tab and press O for Ordubashy. The chord never intercepts an editor, a composer, a terminal or an open dialog.
(() => {
  let tabHeld=false, chordAllowed=false, navigating=false;
  const typing=target=>target instanceof Element && !!target.closest('input,textarea,select,[contenteditable]:not([contenteditable="false"]),.xterm,.agentchat,[role="dialog"]');
  const reset=()=>{tabHeld=false;chordAllowed=false;};
  async function jump(role) {
    if(navigating)return;
    navigating=true;
    try {
      const agents=await loadGlobalAgentProfiles();
      const agent=agents.find(agent=>agent.role?.id===role && globalRosterAgent(agent));
      if(!agent){say('This agent is not available.',{error:true});return;}
      await agentsOpen(agent.agent_id);
    } catch(error){say(uiFailure(error, {load: true}),{error:true});}
    finally {navigating=false;}
  }
  document.addEventListener('keydown',event=>{
    if(event.isComposing || event.altKey || event.ctrlKey || event.metaKey)return;
    if(event.key==='Tab') {
      if(event.repeat)return;
      tabHeld=true;chordAllowed=!event.shiftKey && !typing(event.target) && !document.querySelector('.overlay');return;
    }
    if(tabHeld && chordAllowed && !event.shiftKey && event.key.toLowerCase()==='o') {
      event.preventDefault();event.stopImmediatePropagation();reset();void jump('ordubashy');
    }
  },true);
  document.addEventListener('keyup',event=>{if(event.key==='Tab')reset();},true);
  window.addEventListener('blur',reset);
})();
