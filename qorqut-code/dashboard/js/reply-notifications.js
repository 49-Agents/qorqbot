// Owner reply notifications and shared unread markers, independent of the current page.
const replyNotifications=(()=>{
  let communicationCursor=null,brought=false,loaded=false,inflight=null,trailing=false,items=[],signature='',seen=new Set(),timer;
  try{seen=new Set(JSON.parse(sessionStorage.getItem('reply-notifications:seen') || '[]'));}catch(_){}
  // Main chats and task DMs share the same per-agent unread marker, for every scope.
  const unreadReply=item=>(item.chat===true || item.kind==='thread') && item.unread;
  const unreadAgent=agentId=>loaded?items.some(item=>unreadReply(item) && item.agent_id===agentId):null;
  const viewing=item=>item.chat===true && typeof globalChatReadable==='function' && globalChatReadable(item.agent_id);
  const eligible = id => primaryAgent(globalAgentProfile(id));
  // On a phone that shows the Screens side, the Chat button says that the agent whose chat it shows has replied.
  function paintDots(){
    const chat=document.querySelectorAll('[data-phone-chat]')[0];
    if(!chat)return;
    const shown=chat.closest('.agsplit.phone-show-work')?.dataset.workspaceAgent;
    let dot=chat.querySelector(':scope > .chat-unread-dot');
    if(!shown || !eligible(shown) || !unreadAgent(shown)){dot?.remove();chat.removeAttribute('aria-description');return;}
    if(!dot){dot=document.createElement('span');dot.className='chat-unread-dot';chat.appendChild(dot);}
    dot.setAttribute('role','img');dot.setAttribute('aria-label','Unread reply');
    chat.setAttribute('aria-description','Unread reply');
  }
  async function open(item){
    if(item.kind==='global'){await agentsOpen(item.agent_id,{chat:true});return;}
    // Record threads exist only with Ordubashy. A notification for any other agent is an old peer link:
    // it opens nothing to write to and carries no text to another conversation.
    await loadGlobalAgentProfiles().catch(()=>{});
    if(globalAgentProfile(item.agent_id)?.role?.id!=='ordubashy'){
      await window.focusExpansion.open({title:'Thread unavailable', agentId:item.agent_id, mount(host){
        const message=document.createElement('p');message.className='reply-notification-retired';message.setAttribute('role','status');
        message.textContent='This agent thread on a record is no longer available. Record conversations are with Ordubashy only.';host.append(message);
        return ()=>{message.remove();void refresh();};
      }});
      return;
    }
    await window.focusExpansion.open({title:`${item.agent_name} · ${item.source.type} thread`,agentId:item.agent_id,mount(host,session){
      const conversation=conversationMount(host,{type:item.source.type,id:item.source.id,project:item.project,project_id:item.source.project_id});
      session.setBeforeLeave(async()=>!conversation.state.sending);
      conversation.expand();
      return ()=>{conversation.dispose();void refresh();};
    }});
  }
  // Order-independent comparison of every field, so a changed flag or preview counts as well as a new ID.
  const canonical=value=>JSON.stringify(value,(_,v)=>v&&typeof v==='object'&&!Array.isArray(v)?Object.fromEntries(Object.entries(v).sort(([x],[y])=>x<y?-1:x>y?1:0)):v);
  async function load(){
    // What the change stream brought is the answer without the cursor.
    const whole=communicationCursor===null || brought;brought=false;
    try{
      const [response]=await Promise.all([api('/root/reply-notifications'+(whole?'':'?communications_after='+communicationCursor)),loadGlobalAgentProfiles()]);
      const data=coreData(response);
      const first=!loaded,next=data.items || [],nextSignature=canonical(next);
      const changed=first || nextSignature!==signature;
      items=next;signature=nextSignature;loaded=true;
      for(const item of items){
        if(seen.has(item.id))continue;
        seen.add(item.id);
        // Establish a baseline on first load; existing unread markers still appear.
        // The owner already looking at that chat needs no desktop notification for what is on screen.
        if(!first && eligible(item.agent_id) && !viewing(item)){
          if(typeof desktopNotify!=='undefined')desktopNotify.send({kind:'replies',title:item.agent_name,body:item.text,tag:'reply:'+item.id,onClick:()=>open(item)});
        }
      }
      const feed=data.communications;
      if(feed && Number.isSafeInteger(feed.next_cursor)){
        // Passive agent-to-agent traffic is not shown to the owner; only the cursor advances so the feed stays paged.
        communicationCursor=Math.max(communicationCursor ?? 0,feed.next_cursor);
        if(feed.has_more)trailing=true;
      }
      seen=new Set([...seen].slice(-1000));
      try{sessionStorage.setItem('reply-notifications:seen',JSON.stringify([...seen]));}catch(_){}
      if(changed){
        paintDots();
        document.dispatchEvent(new Event('reply-notifications-changed'));
      }
    }catch(_){/* Retain the last known unread state; the next read tries again. */}
  }
  // One request at a time. An explicit refresh arriving in flight records a single trailing
  // read and resolves after it; timer ticks never do.
  function run(){
    inflight=(async()=>{
      try{do{trailing=false;await load();}while(trailing);}
      finally{inflight=null;clearTimeout(timer);timer=setTimeout(poll,document.hidden?30000:10000);}
    })();
    return inflight;
  }
  // A hidden tab keeps polling at the slow pace only while replies are on for desktop notifications; otherwise it waits for the
  // return to the tab (below).
  const poll=()=>{
    if(inflight)return inflight;
    if(tabHiddenFor('replies')){clearTimeout(timer);timer=setTimeout(poll,30000);return undefined;}
    return run();
  };
  function refresh(){
    if(inflight){trailing=true;return inflight;}
    return run();
  }
  onTabBack(()=>void refresh(),{focus:false});
  // The server says when a reply source changed (the change kind `attention`); the poll above goes on at its own pace.
  if(typeof onChange==='function')onChange(['attention'],null,()=>{if(typeof liveViews==='undefined' || !liveViews.fed('reply-notifications'))void refresh();});
  // A hidden tab keeps to its own pace.
  if(typeof liveViews!=='undefined')liveViews.on('reply-notifications',()=>{if(!document.hidden){brought=true;void refresh();}});
  return {start:poll,refresh,paint:paintDots,open};
})();
