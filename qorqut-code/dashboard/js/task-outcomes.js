// Required outcomes belong to the Task. These owner decisions are not Signoff
// approvals, provider readbacks, or permission to dispatch/cancel an operation.
const TASK_OUTCOME_DECISIONS = {
  confirm: ['Confirm result', 'Record what you checked for this exact result. This records your confirmation, not a provider verification.'],
  waive: ['Waive requirement', 'Say why this result is no longer required. This does not cancel an external action.'],
  reopen: ['Reopen outcome', 'Explain what changed. Only this outcome reopens; its Task and any closed parent containers return to active work.'],
};
const TASK_OUTCOME_EVIDENCE = {
  verified: 'Verified by trusted readback', owner_confirmed: 'Confirmed by owner',
  worker_reported: 'Worker reported (not verified)', unverified: 'Not verified',
  owner_waived: 'Waived by owner', owner_reopened: 'Reopened by owner (not verified)',
};

// `onTask(task)`: a recorded decision returns the whole Task, for the page around this section.
function taskOutcomesMount(host, project, task, {onTask = null} = {}) {
  if (!host || !task?.id) return null;
  let current = task, owner = null, form = null, waiting = false, attempt = null, disposed = false;
  let notice = '';
  // The editor around this section and the outcomes have separate revisions. An outcome response can carry other people's newer
  // edits of the Task, so the page says when it takes a newer copy (`sync` with `adopted`); until then this section says that its
  // fields are older.
  let editorRevision = task.revision;
  const editorChanged = () => Number.isInteger(editorRevision) && Number.isInteger(current.revision)
    && current.revision > editorRevision;
  const live = () => !disposed && host.isConnected;
  const node = (tag, text) => elt(tag, '', text);
  const button = (text, fn) => {
    const el = node('button', text);
    el.type = 'button'; el.className = 'btn-line btn-sm'; el.onclick = fn;
    return el;
  };
  const ownerOf = session => session?.is_owner === true && session.principal_kind === 'human' && session.principal_id || null;
  owner = ownerOf(state.session);
  const status = node('p');
  status.setAttribute('role', 'status');
  status.className = 'muted';
  const tell = text => { notice = text; status.textContent = text; status.hidden = !text; };
  const paint = () => {
    if (!live()) return;
    const outcomes = current.outcomes || [];
    host.hidden = !outcomes.length && !notice;
    host.replaceChildren();
    if (!outcomes.length) { if (notice) host.append(status); return; }
    host.append(node('h4', 'Required outcomes'), status);
    if (editorChanged()) host.append(node('p', 'Task details changed. Your open editor has not been updated. Reopen this Task to review its latest fields before saving other edits.'));
    for (const item of outcomes) {
      const row = node('article');
      row.className = 'task-outcome';
      row.append(node('strong', item.description), node('p', 'Evidence required: ' + item.evidence_requirement));
      row.append(node('p', 'Requirement: ' + item.outcome_key + ' · revision ' + item.revision),
        node('p', 'Source: ' + item.source_ref), node('p', 'Evidence target: ' + item.evidence_key));
      const label = TASK_OUTCOME_EVIDENCE[item.evidence_label] || 'Not verified';
      const progress = {open: 'Open', blocked: 'Blocked', satisfied: 'Satisfied', waived: 'Waived'}[item.state] || 'Unknown';
      row.append(node('p', progress + ' · ' + label + (item.evidence_reference ? ': ' + item.evidence_reference : '')));
      if (item.blocker) row.append(node('p', 'Blocker: ' + item.blocker));
      if (item.due) row.append(node('p', 'Requested deadline: ' + item.due));
      if (item.next_check_at) row.append(node('p', 'Next verification: ' + sjDateTime(item.next_check_at)));
      if (owner && Number.isInteger(item.revision) && item.revision > 0) {
        const allowed = ['satisfied', 'waived'].includes(item.state) ? ['reopen']
          : ['open', 'blocked'].includes(item.state) ? ['confirm', 'waive'] : [];
        if (form?.id === item.id) row.append(form.element);
        else for (const decision of allowed) {
          const action = button(TASK_OUTCOME_DECISIONS[decision][0], () => begin(item, decision));
          action.disabled = !!form || waiting;
          row.append(action);
        }
      }
      host.append(row);
    }
    tell(notice);
  };
  const adopt = fresh => {
    if (fresh?.id !== current.id || !Array.isArray(fresh.outcomes)) throw new Error('The server did not return this Task and its outcomes.');
    current = fresh;
  };
  const reload = async () => {
    try { const result = await workCall(project, 'tasks_get', {task_id: current.id, scope: project ? 'project' : 'global'}); if (live()) adopt(result.task); }
    catch (error) {
      if (!live()) return false;
      if (accessLost(error) || sourceGone(error) || error.code === 'record_moved') current = {...current, outcomes: []};
      tell(uiFailure(error, {load: true})); return false;
    }
    return true;
  };
  const submit = async () => {
    if (!live() || !form || waiting || !owner || ownerOf(state.session) !== owner) return;
    const {id, revision, decision, reason, check, responsible, fields, save, cancel} = form;
    if (!attempt) {
      const entered = reason.value.trim();
      if (!entered) { tell('Add a reason or what you verified before recording the decision.'); reason.focus(); return; }
      const args = {task_id: current.id, outcome_id: id, expected_outcome_revision: revision, decision, reason: entered};
      if (decision === 'reopen') {
        const when = new Date(check.value);
        if (!(when.getTime() > Date.now())) { tell('Choose a future time for the next verification.'); check.focus(); return; }
        args.next_actor_id = responsible.value;
        args.next_check_at = when.toISOString();
      }
      attempt = {args, key: newRequestId()};
    }
    waiting = true; fields.disabled = true; save.disabled = true; cancel.disabled = true; tell('Recording decision…');
    try {
      const result = await workCall(project, 'tasks_outcome_decide', attempt.args, {idempotency_key: attempt.key});
      if (!live()) return;
      adopt(result.task);
      form = attempt = null;
      tell('Outcome decision recorded.');
      onTask?.(result.task);
    } catch (error) {
      if (!live()) return;
      if (error.code === 'revision_conflict') {
        form = attempt = null;
        // A stale decision is never rebound to current evidence, even if the
        // desired choice still looks applicable after the read.
        if (await reload()) tell('This outcome changed. Review the latest evidence before choosing again.');
      } else if (error.code === 'signoff_required') {
        // The decision itself waits for approval; sending it again would ask twice.
        form = attempt = null; tell('Waiting for approval. The decision is recorded once it is approved.');
      } else if (accessLost(error) || sourceGone(error) || error.code === 'record_moved') {
        form = attempt = null; owner = null; current = {...current, outcomes: []};
        tell(uiFailure(error));
      } else if (['validation_error', 'idempotency_conflict', 'unresolved_outcomes'].includes(error.code)) {
        attempt = null; fields.disabled = false; tell(uiFailure(error));
      } else {
        save.textContent = 'Retry exact decision';
        tell('Could not confirm the decision. Retry the same request or close and reopen this Task to check.');
      }
    } finally {
      waiting = false;
      if (live()) {
        if (form) { save.disabled = false; cancel.disabled = !!attempt; }
        paint();
      }
    }
  };
  function begin(item, decision) {
    if (!live() || form || waiting || !owner || ownerOf(state.session) !== owner) return;
    const element = node('form'), fields = node('fieldset');
    const [title, explanation] = TASK_OUTCOME_DECISIONS[decision];
    const legend = node('legend', title), label = node('label', 'Reason');
    const reason = node('textarea');
    reason.required = true; reason.maxLength = 2000; label.append(reason);
    fields.append(legend, node('p', explanation), label);
    const check = node('input'), responsible = node('select');
    if (decision === 'reopen') {
      check.type = 'datetime-local'; check.required = true;
      const checkLabel = node('label', 'Next verification (your local time)');
      checkLabel.append(check);
      const onus = node('label', 'Who checks next');
      if (item.next_actor_id && item.next_actor_id !== owner) {
        const retained = node('option', 'Keep the current responsible person'); retained.value = item.next_actor_id; responsible.append(retained);
      }
      const mine = node('option', 'I will check'); mine.value = owner; responsible.append(mine);
      onus.append(responsible); fields.append(onus, checkLabel);
    }
    const save = node('button', title); save.type = 'submit'; save.className = 'btn-main btn-sm';
    const cancel = button('Cancel', () => {
      if (waiting || attempt) return;
      form = null; tell(''); paint();
    });
    element.append(fields, save, cancel);
    element.onsubmit = event => { event.preventDefault(); return submit(); };
    form = {id: item.id, revision: item.revision, decision, element, reason, check, responsible, fields, save, cancel};
    tell(''); paint(); reason.focus();
  }
  paint();
  if (!owner && !state.session && typeof loadSession === 'function') void loadSession().then(session => {
    if (live()) { owner = ownerOf(session); paint(); }
  });
  return {dispose() { disposed = true; }, sync(fresh, {adopted = false} = {}) {
    if (!live() || fresh?.id !== current.id) return;
    if (adopted) editorRevision = fresh.revision;
    if (!form && !waiting && Array.isArray(fresh.outcomes)) { current = fresh; paint(); }
  }};
}
