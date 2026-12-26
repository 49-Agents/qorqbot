// A read-only snapshot of the selected agent's canonical Actions, loaded only while navigation is open.
// The last report of each agent is kept while this page is open: the menu shows it at once and reads again behind it, at most
// once a minute. A failed read keeps what was shown.
const AGENT_NAV_REPORT_MS=60000;
const agentNavReports=new Map();      // agent id -> {until, at, rows, days, messages (null: not read yet)}
let agentNavTasks=null;               // {at, data}: completed tasks per day, the same for every agent
function agentNavTimelineMount(nav) {
  const panel=document.createElement('aside');
  panel.className='agent-nav-timeline';panel.setAttribute('aria-label','Weekly Report');
  panel.innerHTML='<header><h2>Weekly Report</h2>'+(typeof ownerTimelineToggleHtml==='function'?ownerTimelineToggleHtml():'')+'</header><p class="agent-nav-timeline-status" data-status role="status"></p><div class="agent-nav-charts"><section><h3>Actions per day</h3><div class="agent-nav-chart" role="group" aria-label="Recorded actions per day in the last 7 days"></div></section><section><h3>Tasks done per day</h3><p class="agent-nav-tasks-status" data-tasks-status role="status">Loading completed tasks…</p><div class="agent-nav-chart agent-nav-tasks-chart" role="group" aria-label="Completed tasks per day across workspaces" hidden></div></section></div><button type="button" class="btn-line btn-sm" data-reset hidden>Show all dates</button><ol class="agent-nav-events" aria-label="Recent recorded actions"></ol>';
  nav.append(panel);
  const status=panel.querySelector('[data-status]'),chart=panel.querySelector('.agent-nav-chart'),list=panel.querySelector('ol'),reset=panel.querySelector('[data-reset]');
  const taskStatus=panel.querySelector('[data-tasks-status]'),taskChart=panel.querySelector('.agent-nav-tasks-chart');
  let taskRequest=null,taskVersion=0,agentTimer;
  let agent=null,rows=[],days=[],filter=null,request=null,version=0,messages=null,messageVersion=0,messageRequest=null;
  const active=()=>nav.isConnected && nav.matches(':popover-open');
  const compact=()=>matchMedia('(max-width:700px)').matches;
  const column=(tag,day,value,max)=>{
    const box=document.createElement(tag);box.className='agent-nav-chart-day';
    const count=document.createElement('span');count.className='agent-nav-chart-count';count.textContent=value;
    const track=document.createElement('span');track.className='agent-nav-chart-track';
    const bar=document.createElement('i');bar.style.height=(value/max*100)+'%';track.append(bar);
    const label=document.createElement('span');label.textContent=day.slice(5);box.append(count,track,label);return box;
  };
  function paint() {
    const counts=days.map(day=>rows.filter(row=>row.occurred?.date===day).length),max=Math.max(1,...counts);
    chart.replaceChildren(...days.map((day,i)=>{
      const button=column('button',day,counts[i],max);button.type='button';
      button.setAttribute('aria-label',`${day}: ${counts[i]} recorded actions`);button.setAttribute('aria-pressed',String(filter===day));
      button.onclick=()=>{filter=filter===day?null:day;paint();};return button;
    }));
    chart.hidden=!days.length;reset.hidden=!filter;reset.textContent=filter+' · Show all dates';
    const shownRows=rows.filter(row=>!filter || row.occurred?.date===filter);
    const shownMessages=typeof ownerTimelineIsShown==='function' && ownerTimelineIsShown()?(messages || []).filter(item=>!filter || sjParts(item.at).date===filter):[];
    if(shownMessages.length){
      list.innerHTML=ownerTimelineMerge(shownRows,shownMessages).map(entry=>entry.kind==='action'?ownerTimelineActionRow(entry.action):ownerTimelineRow(entry)).join('');
      return;
    }
    list.replaceChildren(...shownRows.map(action=>{
      const item=document.createElement('li'),time=document.createElement('time'),text=document.createElement('p');
      time.textContent=acOccurred(action);text.textContent=action.text || action.summary || 'Recorded action';
      item.append(time,text);
      if(action.attribution==='recorded'){
        const attribution=document.createElement('small');attribution.textContent='Recorded by '+(action.recorded_by?.name || 'unknown');item.append(attribution);
      }
      return item;
    }));
  }
  const tell=text=>{status.textContent=text;status.hidden=!text;};
  const settled=()=>tell(rows.length?'':'No actions recorded in the last 7 days.');
  function paintTasks(data) {
    const recent=[...data.series].sort((a,b)=>a.date.localeCompare(b.date)).slice(-7),max=Math.max(1,...recent.map(day=>day.tasks_done));
    taskChart.replaceChildren(...recent.map(day=>{
      const box=column('div',day.date,day.tasks_done,max);box.setAttribute('aria-label',`${day.date}: ${day.tasks_done} completed tasks`);return box;
    }));
    taskChart.hidden=false;
    taskStatus.textContent=`Last 7 days${data.timezone?' · '+data.timezone:''}`;
  }
  async function refreshTasks() {
    if(!active() || !agent || taskRequest || compact())return;
    if(agentNavTasks){paintTasks(agentNavTasks.data);if(Date.now()-agentNavTasks.at<AGENT_NAV_REPORT_MS)return;}
    else {taskStatus.textContent='Loading completed tasks…';taskChart.hidden=true;}
    const mine=++taskVersion,controller=taskRequest=new AbortController();
    const current=()=>active() && taskVersion===mine;
    try {
      const data=coreData(await post('/root/operations/global_progress_get',{days:30},{signal:controller.signal}));
      if(!current())return;
      if(!Array.isArray(data.series) || !data.series.length)throw Error('Invalid progress response');
      if(data.series.some(day=>!/^\d{4}-\d{2}-\d{2}$/.test(day.date) || !Number.isInteger(day.tasks_done) || day.tasks_done<0))throw Error('Invalid task counts');
      agentNavTasks={at:Date.now(),data};paintTasks(data);
    } catch(error) {
      if(!current() || controller.signal.aborted)return;
      if(agentNavTasks){taskStatus.textContent='Could not update. These are the last counts read.';return;}
      taskChart.replaceChildren();taskChart.hidden=true;taskStatus.textContent='Completed tasks unavailable. Reopen navigation to retry.';
    } finally {if(taskVersion===mine)taskRequest=null;}
  }
  async function refresh() {
    if(!active() || compact() || request || !agent)return;
    void refreshTasks();
    const id=agent.agent_id,until=sjToday(),since=sjAddDays(until,-6);
    const last=agentNavReports.get(id),kept=last?.until===until?last:null;
    if(kept){rows=kept.rows;days=kept.days;messages=kept.messages;settled();}
    else {rows=[];days=[];messages=null;tell('Loading actions…');}
    paint();
    const fresh=!!kept && Date.now()-kept.at<AGENT_NAV_REPORT_MS;
    if(!fresh || messages===null)void refreshMessages(since);
    if(fresh)return;
    const mine=++version,controller=request=new AbortController();
    const current=()=>active() && version===mine && agent?.agent_id===id;
    const loaded=new Map(),cursors=new Set();
    try {
      // Publish totals only after every page in this week has loaded.
      let cursor;
      do {
        const data=coreData(await post('/root/operations/actions_list',{
          performer:id,since,until,limit:200,...(cursor?{cursor}:{}),
        },{signal:controller.signal}));
        if(!current())return;
        if(!Array.isArray(data.actions))throw Error('Invalid actions response');
        for(const row of data.actions)loaded.set(row.action_id,row);
        cursor=data.next_cursor;
        if(cursor!=null && (typeof cursor!=='string' || !cursor || cursors.has(cursor)))throw Error('Invalid actions cursor');
        if(cursor)cursors.add(cursor);
      }while(cursor);
      rows=[...loaded.values()];
      days=Array.from({length:7},(_,i)=>sjAddDays(since,i));
      agentNavReports.set(id,{until,at:Date.now(),rows,days,messages});
      settled();paint();
    } catch(error) {
      if(!current() || controller.signal.aborted)return;
      if(kept){tell('Could not update. This is the last report read.');return;}
      rows=[];days=[];paint();tell('Actions unavailable. Reopen navigation to retry.');
    } finally {
      if(version===mine)request=null;
    }
  }
  // Your messages for the same week: all of them beside Ordubashy, only those in its own chat beside another agent.
  async function refreshMessages(since) {
    if(typeof ownerTimelineLoad!=='function' || !ownerTimelineIsShown() || !agent || messageRequest)return;
    const mine=++messageVersion,id=agent.agent_id,controller=messageRequest=new AbortController();
    const start=sjInstant(since);if(!Number.isFinite(start.getTime())){messageRequest=null;return;}
    try {
      const items=await ownerTimelineLoad({since:start.toISOString(),until:new Date().toISOString(),
        agentId:(agent.role?.id || agent.role_id)==='ordubashy'?null:id,signal:controller.signal});
      if(!active() || messageVersion!==mine || agent?.agent_id!==id)return;
      messages=items;const report=agentNavReports.get(id);if(report)report.messages=items;
      paint();
    } catch(error) {
      // Messages already shown stay; without any, the report shows the actions alone.
    } finally {if(messageVersion===mine)messageRequest=null;}
  }
  document.addEventListener('owner-timeline-toggle',()=>{if(!active())return;paint();if(ownerTimelineIsShown() && !messages?.length && agent)void refreshMessages(sjAddDays(sjToday(),-6));});
  function stop(){clearTimeout(agentTimer);version++;request?.abort();request=null;taskVersion++;taskRequest?.abort();taskRequest=null;messageVersion++;messageRequest?.abort();messageRequest=null;}
  reset.onclick=()=>{filter=null;paint();};
  return {
    panel,
    setAgent(next){
      if(agent?.agent_id===next?.agent_id)return;
      stop();agent=next;rows=[];days=[];filter=null;messages=null;paint();
      if(!agent){taskChart.hidden=true;taskStatus.textContent='Select an agent to view completed tasks.';}
      tell(agent?'Open navigation to view actions.':'Select an agent to view its actions.');
      // Picking an agent closes the menu right away: read only if it is still open after that.
      agentTimer=setTimeout(()=>void refresh());
    },
    open(){filter=null;void refresh();},close:stop,
  };
}
