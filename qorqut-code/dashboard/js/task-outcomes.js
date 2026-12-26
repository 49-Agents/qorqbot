// The owner's decisions on a Task's required outcomes. They are not Signoff approvals, provider readbacks or
// permission to dispatch anything. `onTask(task)` gets the whole Task a recorded decision returns.
function taskOutcomesMount(host, project, task, {onTask = null} = {}) {
  if (!host || !task?.id) return null;
  const decisions = {
    confirm: ['Confirm result', 'Record what you checked for this exact result. This records your confirmation, not a provider verification.'],
    waive: ['Waive requirement', 'Say why this result is no longer required. This does not cancel an external action.'],
    reopen: ['Reopen outcome', 'Explain what changed. Only this outcome reopens; its Task and any closed parent containers return to active work.'],
  };
  const evidence = {verified: 'Verified by trusted readback', owner_confirmed: 'Confirmed by owner',
    worker_reported: 'Worker reported (not verified)', unverified: 'Not verified',
    owner_waived: 'Waived by owner', owner_reopened: 'Reopened by owner (not verified)'};
  const node = (tag, text, props) => Object.assign(elt(tag, '', text), props);
  const button = (text, onclick) => node('button', text, {type: 'button', className: 'btn-line btn-sm', onclick});
  const ownerOf = session => session?.is_owner === true && session.principal_kind === 'human' && session.principal_id || null;
  const status = node('p', undefined, {className: 'muted'});
  status.setAttribute('role', 'status');
  let current = task, owner = ownerOf(state.session), form = null, waiting = false, attempt = null, disposed = false, notice = '';
  // The editor around this section has its own revision; until it adopts a newer copy, say that its fields are older.
  let editorRevision = task.revision;
  const live = () => !disposed && host.isConnected;
  const allowed = () => live() && !waiting && owner && ownerOf(state.session) === owner;
  const tell = text => {
    notice = status.textContent = text;
    status.hidden = !text;
  };
  const clearOutcomes = () => { current = {...current, outcomes: []}; };
  const lost = error => accessLost(error) || sourceGone(error) || error.code === 'record_moved';

  function paint() {
    if (!live()) return;
    const outcomes = current.outcomes || [];
    host.hidden = !outcomes.length && !notice;
    host.replaceChildren();
    if (!outcomes.length) {
      if (notice) host.append(status);
      return;
    }
    host.append(node('h4', 'Required outcomes'), status);
    if (Number.isInteger(editorRevision) && Number.isInteger(current.revision) && current.revision > editorRevision) {
      host.append(node('p', 'Task details changed. Your open editor has not been updated. Reopen this Task to review its latest fields before saving other edits.'));
    }
    host.append(...outcomes.map(card));
    tell(notice);
  }
  function card(item) {
    const row = node('article', undefined, {className: 'task-outcome'});
    const progress = {open: 'Open', blocked: 'Blocked', satisfied: 'Satisfied', waived: 'Waived'}[item.state] || 'Unknown';
    const proof = item.evidence_reference ? `: ${item.evidence_reference}` : '';
    const lines = [
      `Evidence required: ${item.evidence_requirement}`,
      `Requirement: ${item.outcome_key} · revision ${item.revision}`,
      `Source: ${item.source_ref}`,
      `Evidence target: ${item.evidence_key}`,
      `${progress} · ${evidence[item.evidence_label] || 'Not verified'}${proof}`,
      item.blocker && `Blocker: ${item.blocker}`,
      item.due && `Requested deadline: ${item.due}`,
      item.next_check_at && `Next verification: ${sjDateTime(item.next_check_at)}`,
    ];
    row.append(node('strong', item.description), ...lines.filter(Boolean).map(line => node('p', line)));
    if (!owner || !Number.isInteger(item.revision) || item.revision <= 0) return row;
    if (form?.id === item.id) {
      row.append(form.element);
      return row;
    }
    let choices = [];
    if (['satisfied', 'waived'].includes(item.state)) choices = ['reopen'];
    else if (['open', 'blocked'].includes(item.state)) choices = ['confirm', 'waive'];
    for (const decision of choices) {
      const action = button(decisions[decision][0], () => begin(item, decision));
      action.disabled = !!form || waiting;
      row.append(action);
    }
    return row;
  }
  function adopt(fresh) {
    if (fresh?.id !== current.id || !Array.isArray(fresh.outcomes)) throw new Error('The server did not return this Task and its outcomes.');
    current = fresh;
  }
  async function reload() {
    try {
      const result = await workCall(project, 'tasks_get', {task_id: current.id, scope: project ? 'project' : 'global'});
      if (live()) adopt(result.task);
      return true;
    } catch (error) {
      if (!live()) return false;
      if (lost(error)) clearOutcomes();
      tell(uiFailure(error, {load: true}));
      return false;
    }
  }
  async function submit() {
    if (!form || !allowed()) return;
    const {id, revision, decision, reason, check, responsible, fields, save, cancel} = form;
    if (!attempt) {
      const entered = reason.value.trim();
      if (!entered) {
        tell('Add a reason or what you verified before recording the decision.');
        return reason.focus();
      }
      const args = {task_id: current.id, outcome_id: id, expected_outcome_revision: revision, decision, reason: entered};
      if (decision === 'reopen') {
        const when = new Date(check.value);
        if (!(when.getTime() > Date.now())) {
          tell('Choose a future time for the next verification.');
          return check.focus();
        }
        Object.assign(args, {next_actor_id: responsible.value, next_check_at: when.toISOString()});
      }
      attempt = {args, key: newRequestId()};
    }
    waiting = true;
    fields.disabled = save.disabled = cancel.disabled = true;
    tell('Recording decision…');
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
        // A stale decision is never rebound to newer evidence.
        form = attempt = null;
        if (await reload()) tell('This outcome changed. Review the latest evidence before choosing again.');
      } else if (error.code === 'signoff_required') {
        form = attempt = null; // resending would ask for approval twice
        tell('Waiting for approval. The decision is recorded once it is approved.');
      } else if (lost(error)) {
        form = attempt = owner = null;
        clearOutcomes();
        tell(uiFailure(error));
      } else if (['validation_error', 'idempotency_conflict', 'unresolved_outcomes'].includes(error.code)) {
        attempt = null;
        fields.disabled = false;
        tell(uiFailure(error));
      } else {
        save.textContent = 'Retry exact decision';
        tell('Could not confirm the decision. Retry the same request or close and reopen this Task to check.');
      }
    } finally {
      waiting = false;
      if (live()) {
        if (form) {
          save.disabled = false;
          cancel.disabled = !!attempt;
        }
        paint();
      }
    }
  }
  function begin(item, decision) {
    if (form || !allowed()) return;
    const [title, explanation] = decisions[decision];
    const element = node('form'), fields = node('fieldset');
    const reason = node('textarea', undefined, {required: true, maxLength: 2000});
    const label = node('label', 'Reason'), check = node('input'), responsible = node('select');
    label.append(reason);
    fields.append(node('legend', title), node('p', explanation), label);
    if (decision === 'reopen') {
      Object.assign(check, {type: 'datetime-local', required: true});
      const option = (text, value) => responsible.append(node('option', text, {value}));
      const when = node('label', 'Next verification (your local time)'), who = node('label', 'Who checks next');
      if (item.next_actor_id && item.next_actor_id !== owner) option('Keep the current responsible person', item.next_actor_id);
      option('I will check', owner);
      when.append(check);
      who.append(responsible);
      fields.append(who, when);
    }
    const save = node('button', title, {type: 'submit', className: 'btn-main btn-sm'});
    const cancel = button('Cancel', () => {
      if (waiting || attempt) return;
      form = null;
      tell('');
      paint();
    });
    element.append(fields, save, cancel);
    element.onsubmit = event => {
      event.preventDefault();
      return submit();
    };
    form = {id: item.id, revision: item.revision, decision, element, reason, check, responsible, fields, save, cancel};
    tell('');
    paint();
    reason.focus();
  }
  paint();
  if (!owner && !state.session && typeof loadSession === 'function') {
    void loadSession().then(session => {
      if (!live()) return;
      owner = ownerOf(session);
      paint();
    });
  }
  return {
    dispose() { disposed = true; },
    sync(fresh, {adopted = false} = {}) {
      if (!live() || fresh?.id !== current.id) return;
      if (adopted) editorRevision = fresh.revision;
      if (form || waiting || !Array.isArray(fresh.outcomes)) return;
      current = fresh;
      paint();
    },
  };
}
