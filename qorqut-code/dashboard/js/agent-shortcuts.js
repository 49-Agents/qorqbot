// Navigation keys never intercept an editor, a composer with text in it, a terminal or an open dialog.
// Alt+Up and Alt+Down go to the previous or next agent of the menu; hold Tab and press O for Ordubashy.
(() => {
  let tabHeld=false, chordAllowed=false, navigating=false;
  const typing=target=>target instanceof Element && !!target.closest('input,textarea,select,[contenteditable]:not([contenteditable="false"]),.xterm,.agentchat,[role="dialog"]');
  // The keys do nothing in an empty composer, so they may switch agents from there too.
  const editing=target=>target instanceof Element && !(target.matches('.gchat-composer textarea') && !target.value)
    && !!target.closest('input,textarea,select,[contenteditable]:not([contenteditable="false"]),.xterm,[role="dialog"]');
  const reset=()=>{tabHeld=false;chordAllowed=false;};
  async function jump(role) {
    if(navigating)return;
    navigating=true;
    try {
      const agents=await loadGlobalAgentProfiles();
      const agent=agents.find(agent=>agent.role?.id===role && globalRosterAgent(agent));
      if(!agent){say('This agent is not available.',{error:true});return;}
      ls('ag:scope:global',agent.agent_id);
      await selectGlobal('agents');
    } catch(error){say(uiFailure(error, {load: true}),{error:true});}
    finally {navigating=false;}
  }
  document.addEventListener('keydown',event=>{
    if(event.isComposing || event.ctrlKey || event.metaKey)return;
    if(event.altKey) {
      if(event.shiftKey || !['ArrowUp','ArrowDown'].includes(event.key) || editing(event.target) || document.querySelector('.overlay'))return;
      const agents=document.querySelector('.global-agents');
      if(!agents?.stepAgent)return;
      event.preventDefault();event.stopImmediatePropagation();
      if(!event.repeat)agents.stepAgent(event.key==='ArrowDown'?1:-1);
      return;
    }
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
