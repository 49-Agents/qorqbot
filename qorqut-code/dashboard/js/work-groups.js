// Work groups are ordinary Tasks: children use parent_id, every other related item uses a `concerns`
// relationship. This file holds the shared helpers the Task, Context, Signoff and upload views use to read and
// choose them.
const WORK_ITEM_TYPES = {tasks:'task',data_tables:'table',agent_profiles:'agent',action_logs:'action',signoffs:'signoff',
  email_conversations:'material',context_entities:'entity',documents:'material',notes:'material',uploads:'material'};
const workDate = value => sjDateTime(value);
const workStateLabel = task => TASK_SPECIAL_TYPES.includes(task.task_type)
  ? [typeof taskTypeLabel === 'function' ? taskTypeLabel(task) : TASK_TYPE_LABELS[task.task_type], customerStateText(task)].filter(Boolean).join(' · ') : T_LABEL[task.status] || task.status;
const workBall = task => taskTypeIcon(task.task_type) || `<span class="ball ${esc(task.status)}" aria-hidden="true"><span class="core"></span></span>`;

// The root route already supplies Global context. `scope` is sent only by a caller whose operation declares it
// (the Global relationship and item reads do); Task, Action and tag operations never receive an injected scope.
async function workCall(project, operation, args = {}, options = {}) {
  const result = await post(project ? `/project/${encodeURIComponent(project)}/operations/${operation}` : `/root/operations/${operation}`, {...args,...options,
    idempotency_key:options.idempotency_key || newRequestId()});
  if (result?.status === 'signoff_required') throw Object.assign(new Error('Waiting for approval. Nothing has changed yet, and what you typed is still here.'), {code: 'signoff_required'});
  return coreData(result);
}

// The shared item a resource is known as in relationships and Context review.
const workItem = (type, id) => typeof type === 'object' ? type : {type: WORK_ITEM_TYPES[type] || type, id};

async function workRelatedChips(host, project, type, id, beforeOpen) {
  if(!host)return;
  host.classList.add('work-associations');
  try {
    return await contextRelatedChips(host, project, workItem(type, id), beforeOpen);
  }catch(error){
    if(!host.isConnected)return;
    host.replaceChildren(stateBlock('failed','Could not load what is related.',{run:()=>workRelatedChips(host,project,type,id,beforeOpen)}));
  }
}

// Mail is handled in chat and the browser. A stored email reference stays readable as a label but is never fetched.
const HISTORICAL_EMAIL_TEXT = 'This is a historical email reference. Mail is no longer shown in the dashboard, so the conversation cannot be opened here.';
function historicalEmailMount(host) {
  host.replaceChildren();
  const note = elt('p', 'muted', HISTORICAL_EMAIL_TEXT); note.setAttribute('role', 'status');
  host.append(note);
}
function historicalEmailOpen(title) {
  modal({title: esc(title || 'Historical email reference'), stack: true, width: 520, body: '<div class="historical-email"></div>', onOpen: el => historicalEmailMount(el.querySelector('.historical-email'))});
}

async function workOpenLink(view, link) {
  if(link.resource_type==='data_tables')return tablesOpen(view.project,link.resource_id);
  if(link.resource_type==='documents' && (link.current || link.snapshot_json)?.kind==='data_upload')return tablesOpen(view.project,link.resource_id,'uploads');
  if(link.resource_type==='email_conversations' || link.resource_type==='email_messages')return historicalEmailOpen((link.current || link.snapshot_json)?.label);
  if(link.resource_type==='tasks')return taskOpenReference({id:link.resource_id,...(view.project ? {} : {project_id:null})},view.project || undefined);
  const current=link.current || link.snapshot_json;
  if(link.resource_type==='entity'){
    if(/^https?:\/\//.test(current.url || ''))window.open(current.url,'_blank','noopener,noreferrer');return;
  }
  if(link.resource_type==='agent_profiles')return agentProfileOpen(link.resource_id);
  if(link.resource_type==='documents' && ['project_note','agent_note','journal'].includes(current.kind)) {
    return agentJournalOpen(link.resource_id);
  }
  if(link.resource_type==='documents' && ['context_upload','context_dump'].includes(current.kind)) {if(state.scope==='global'){location.hash=`/global/context/library/${encodeURIComponent(link.resource_id)}`;return;}state.ctx=`_source/${link.resource_id}`;goTab('context');return;}
  if(link.resource_type==='documents' && current.path?.startsWith('context/')) {state.ctx=current.path.slice(8);goTab('context');return;}
  try {
    const mapping={documents:[current.kind==='asset'?'assets_get':'notes_get',current.kind==='asset'?'asset_id':'document_id'],signoffs:['signoffs_get','signoff_id'],action_logs:['actions_get','action_id']};
    const [op,key]=mapping[link.resource_type] || [];
    if(!op)return;
    let data;
    if(link.resource_type==='documents')data=await workCall(view.project,'context_get',{document_id:link.resource_id}).catch(()=>workCall(view.project,op,{[key]:link.resource_id}));
    else data=await workCall(view.project,op,{[key]:link.resource_id});
    const item=data.document || data.action || data.signoff || data.asset;
    if(link.resource_type==='signoffs'){
      return sgAttentionNavigate(view.project,item.id);
    }
    if(current.kind==='asset'){
      const url=`/api/project/${encodeURIComponent(view.project)}/asset/${item.path.split('/').map(encodeURIComponent).join('/')}`;
      const media=item.metadata?.media_type || '';
      const preview=/^image\/(png|jpeg|webp|gif|avif)$/.test(media)?`<img class="work-asset-preview" src="${esc(url)}" alt="${esc(current.label)}">`:
        /^video\/(mp4|webm|ogg)$/.test(media)?`<video class="work-asset-preview" src="${esc(url)}" controls playsinline></video>`:'';
      modal({title:esc(current.label),body:`${preview}<p>${esc(item.metadata?.notes || '')}</p><a href="${esc(url)}" target="_blank" rel="noopener noreferrer">Open file</a><div class="work-asset-associations"></div>`,
        onOpen:el=>workRelatedChips(el.querySelector('.work-asset-associations'),view.project,'uploads',link.resource_id)});return;
    }
    const content=item.body || item.detail || item.summary || item.text || [item.payload?.subject || item.payload?.title,item.payload?.body,item.state].filter(Boolean).join('\n\n') || 'Open this item in its workspace for more details.';
    modal({title:esc(current.label),body:`<div class="work-source">${esc(content)}</div><div class="work-source-associations"></div>`,onOpen:el=>workRelatedChips(el.querySelector(".work-source-associations"),view.project,link.resource_type,link.resource_id,()=>_modal?.close())});
  }catch(error){view.error(error);}
}

// An unsaved creation form keeps these choices locally. The creation operation writes the source and
// every selected `concerns` relationship together, or writes neither.
function workChooseTasks(project,selected,onChange) {
  const chosen=new Map((selected || []).map(task=>[task.id,task]));
  modal({stack:true,title:'Choose tasks',body:'<input class="inp" aria-label="Find tasks" placeholder="Find tasks"><div class="work-association-list"></div><div class="ferr" role="alert" hidden></div>',
    actions:[{label:'Use selected tasks',primary:true,onClick:close=>{onChange([...chosen.values()]);close();}}],onOpen:el=>{
      let generation=0,cursor=null;
      const input=el.querySelector('input'),list=el.querySelector('.work-association-list'),error=el.querySelector('.ferr');
      const load=async(more=false)=>{
        const own=++generation;
        try{
          const data=await workCall(project,'tasks_list',{search:input.value,include_closed:true,snooze_filter:'all',limit:50,...(more&&cursor?{cursor}:{})});
          if(!el.isConnected || (project ? state.project!==project : state.scope!=="global") || own!==generation)return;
          if(!more) list.replaceChildren();
          list.querySelector('.work-association-more')?.remove();
          const labels=[];
          for(const task of data.tasks){
            const row=elt('label','work-association-choice');
            row.innerHTML=`<input type="checkbox"${chosen.has(task.id)?' checked':''}>${workBall(task)}<span>${esc(task.title)}<small>${esc(workStateLabel(task))}</small></span>`;
            row.querySelector('input').onchange=e=>{if(e.target.checked)chosen.set(task.id,task);else chosen.delete(task.id);};list.appendChild(row);
            labels.push([row.querySelector('small'),task]);
          }
          taskRecordTypesFor(data.tasks,()=>labels.forEach(([label,task])=>{label.textContent=workStateLabel(task);}));
          cursor=data.next_cursor;
          if(cursor){const button=elt('button','btn-line btn-sm work-association-more','More tasks');button.type='button';button.onclick=()=>load(true);list.appendChild(button);}
          if(!data.tasks.length&&!more)list.innerHTML='<p class="muted">No matching tasks.</p>';
        }catch(e){error.hidden=false;error.textContent=uiFailure(e,{load:true});}
      };
      input.oninput=()=>load();load();
    }});
}

// Task/Story/Customer/Email links are scoped references, independent of plain labels and parents.
async function taskLinkOpen(link) {
  return taskOpenReference({id:link.task_id, project_id:link.project_id ?? null, project_slug:link.project_id == null ? null : link.project_slug,
    label:link.label || link.title, task_type:link.task_type});
}

// The chain-link glyph used for record links.
const TASK_LINK_ICON = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 14 14 10M8 16l-1 1a4 4 0 0 1-6-6l4-4a4 4 0 0 1 6 0M16 8l1-1a4 4 0 0 1 6 6l-4 4a4 4 0 0 1-6 0"/></svg>';

// The Tasks linked to one Task. `controlHost` puts the add control, an icon there, in a caller's section heading; without it the
// worded button "Link a task" ends the list. `onTask(task)` gets the newest whole Task after a link was added.
async function taskLinksMount(host,project,task,{open=taskLinkOpen,controlHost=null,onTask=null}={}) {
  if(!host)return;
  const token={};host._taskLinks=token;
  host.classList.add('task-links');
  controlHost?.replaceChildren();
  let current=task,items=[],cursor=null;
  const list=elt('span','task-link-list'),problem=elt('p','ferr task-link-error');problem.setAttribute('role','alert');problem.hidden=true;
  const alive=()=>host._taskLinks===token && host.isConnected;
  const button=(cls,text,run)=>{const node=elt('button',cls,text);node.type='button';node.onclick=run;return node;};
  const failed=(error,options)=>{if(alive()){problem.textContent=uiFailure(error,options);problem.hidden=false;}};
  const add=button('btn-line btn-sm task-link-add','',()=>taskLinkChoose(current,async target=>{
    const result=await workCall(project,'tasks_update',{task_id:current.id,changes:{related_task:{...target,linked:true}}},{expected_revision:current.revision});
    current=result.task;await load();
  }));
  add.innerHTML=TASK_LINK_ICON;
  if(controlHost){add.setAttribute('aria-label','Link a task');add.title='Link a task';}else add.append('Link a task');
  const present=()=>{
    if(!alive())return;
    problem.hidden=true;
    list.replaceChildren(...items.map(link=>{
      const wrap=elt('span','task-link-pair');
      const chip=button('chip task-link-chip','',()=>Promise.resolve(open(link)).catch(error=>failed(error,{load:true})));
      chip.innerHTML=taskTypeIcon(link.task_type)+esc(link.title)+customerStateChip(link);
      chip.title=link.title+' · '+(link.project_name || 'Global');
      const remove=button('task-link-remove','×',async()=>{
        remove.disabled=true;
        try{
          const origin=link.link_source;
          const originProject=origin.project_id ? state.projects.find(b=>(b.id || b.project_id)===origin.project_id)?.slug : null;
          if(origin.project_id && !originProject)throw new Error('This task is unavailable.');
          const incoming=origin.task_id!==current.id || origin.project_id!==current.project_id;
          const target=incoming?{task_id:current.id,project_id:current.project_id}:link;
          await workCall(originProject,'tasks_update',{task_id:origin.task_id,changes:{related_task:{task_id:target.task_id,project_id:target.project_id,linked:false}}},{expected_revision:origin.revision});
          await load();
        }catch(error){failed(error);remove.disabled=false;}
      });
      remove.setAttribute('aria-label','Unlink '+link.title);
      wrap.append(chip,remove);return wrap;
    }));
    if(cursor)list.append(button('btn-line btn-sm','More links',()=>load(true).catch(error=>failed(error,{load:true}))));
    if(!list.isConnected)host.replaceChildren(list,...(controlHost?[]:[add]),problem);
  };
  const load=async(more=false)=>{
    const data=await workCall(project,'tasks_get',{task_id:task.id,...(more&&cursor?{related_cursor:cursor}:{})});
    if(!alive())return;
    current=data.task;items=more?[...items,...(current.related_tasks || [])]:(current.related_tasks || []);cursor=current.related_tasks_next_cursor;
    present();
    if(!more)onTask?.(current);
  };
  controlHost?.append(add);
  // Reuse a detail response when available; mutation responses may omit links.
  if(Array.isArray(task.related_tasks)){items=task.related_tasks;cursor=task.related_tasks_next_cursor;present();}
  else try{await load();}catch(error){if(alive())host.replaceChildren(stateBlock('failed','Could not load the linked tasks.',{run:()=>taskLinksMount(host,project,task,{open,controlHost,onTask})}));}
}

function taskLinkChoose(source,onChoose) {
  modal({stack:true,title:'Link a Task, Story or Customer',body:`<select class="inp" aria-label="Task workspace"><option value="">Global</option>${workspaceProjectTree(state.projects || []).map(({project: b})=>`<option value="${esc(b.slug)}" data-id="${esc(b.id || b.project_id)}">${esc(workspaceProjectPath(b))}</option>`).join('')}</select><input class="inp" aria-label="Find linked task" placeholder="Find a Task, Story or Customer"><div class="task-link-options"></div><p class="ferr" role="alert" hidden></p>`,onOpen:el=>{
    const select=el.querySelector('select'),search=el.querySelector('input'),list=el.querySelector('.task-link-options'),error=el.querySelector('.ferr');
    select.value=state.projects.find(b=>(b.id || b.project_id)===source.project_id)?.slug || '';
    let generation=0,cursor=null,busy=false;
    const load=async(more=false)=>{
      const own=++generation,project=select.value || null;
      error.hidden=true;
      try{
        const data=await workCall(project,'tasks_list',{search:search.value,include_archived:true,include_closed:true,snooze_filter:'all',limit:50,...(more&&cursor?{cursor}:{})});
        if(!el.isConnected || own!==generation)return;
        if(!more)list.replaceChildren();
        list.querySelector('[data-more]')?.remove();
        for(const task of data.tasks){
          if(task.id===source.id && task.project_id===source.project_id)continue;
          const button=elt('button','task-link-option');button.type='button';
          button.innerHTML=taskTypeIcon(task.task_type)+esc(task.title)+customerStateChip(task);
          button.onclick=async()=>{if(busy)return;busy=true;button.disabled=true;try{await onChoose({task_id:task.id,project_id:task.project_id});el.querySelector('.mx')?.click();}catch(e){error.textContent=uiFailure(e);error.hidden=false;}finally{busy=false;button.disabled=false;}};
          list.append(button);
        }
        cursor=data.next_cursor;
        if(cursor){const more=elt('button','btn-line btn-sm','More');more.type='button';more.dataset.more='';more.onclick=()=>load(true);list.append(more);}
        if(!list.children.length)list.textContent='No matching tasks.';
      }catch(e){if(own===generation){error.textContent=uiFailure(e,{load:true});error.hidden=false;}}
    };
    select.onchange=()=>load();search.oninput=()=>load();load();search.focus();
  }});
}
