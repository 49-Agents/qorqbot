// A fake Qorqbot server for the Signoff speed tests: only `fetch` is faked, every dashboard file the page loads is the real one.
// `rig.log` records each request; `rig.hold` keeps a request open until released; `rig.fail` answers a request with a refusal.
(() => {
  const rig = window.rig = {log: [], signoffs: {}, order: [], viewed: [], gates: [], failures: [], drops: [], etags: true, sessionOk: true,
    session: {principal_kind: 'human', is_owner: true, principal_id: 'o1'}, clock: 0, make: {}};
  const hash = text => { let h = 5381; for (const ch of text) h = ((h << 5) + h + ch.charCodeAt(0)) >>> 0; return h.toString(16); };
  const clone = value => JSON.parse(JSON.stringify(value));
  const ok = data => ({status: 200, body: {status: 'ok', data}});
  const refuse = (status, code, message, details) => ({status, body: {status: 'error', error: {code, message, details: details || {}}}});
  rig.refuse = refuse;
  rig.add = signoff => { rig.signoffs[signoff.id] = signoff; if (!rig.order.includes(signoff.id)) rig.order.push(signoff.id); return signoff; };
  rig.pending = () => rig.order.map(id => rig.signoffs[id]).filter(s => s.state === 'pending');
  rig.make.approval = (id, extra = {}) => ({id, state: 'pending', category: 'operation', operation_name: 'generic_change', review_project_id: null,
    status_revision: 1, proposal_revision: 1, payload_hash: 'h' + id, actionable: true, title: 'Change ' + id, proposer_display_name: 'Ordubashy',
    created_at: new Date(Date.now() - (60 - rig.order.length) * 60000).toISOString(), updated_at: new Date().toISOString(),
    attention: {blocking: false, urgent: false, reason: 'Because ' + id},
    preview: {rationale: 'Why ' + id, effects: [], changes: [{kind: 'text', resource: 'Project', diff: '-old\n+new', before: 'old', after: 'new'}]}, ...extra});
  rig.make.questionnaire = (id, extra = {}) => ({...rig.make.approval(id), category: 'input_request', operation_name: 'signoffs_input_create', title: 'Question ' + id,
    input: {title: 'Question ' + id, kind: 'question', schema_version: 2, response_policy: 'owner_only', questions: [
      {id: 'q1', prompt: 'Which date?', required: true, notes_required: false, selection_mode: 'single', choices: [
        {id: 'a', label: 'Monday', explanation: 'Monday it is.'}, {id: 'b', label: 'Tuesday', explanation: 'Tuesday it is.'}]},
      {id: 'q2', prompt: 'Anything else?', required: false, notes_required: false, selection_mode: 'none', choices: []}]},
    preview: {changes: []}, ...extra});
  rig.make.acknowledge = (id, extra = {}) => ({...rig.make.approval(id), category: 'input_request', operation_name: 'signoffs_input_create', title: 'Report ' + id,
    input: {title: 'Report ' + id, kind: 'acknowledge', selection_mode: 'none', notes_required: false, choices: [], explanation: 'Read this.'}, preview: {changes: []}, ...extra});
  rig.make.draftReview = (id, extra = {}) => ({...rig.make.approval(id), category: 'input_request', operation_name: 'signoffs_input_create', title: 'Draft ' + id,
    input: {title: 'Review a draft', explanation: 'Edit before returning.', kind: 'draft_review', selection_mode: 'none', notes_required: false, choices: [],
      response_policy: 'owner_only', draft_fields: [{id: 'body', label: 'Body', value: 'Initial draft', required: true}]},
    draft_review: {values: {body: 'Initial draft'}, revision: 1}, draft_history: [], preview: {changes: []}, ...extra});
  // Hold every request the matcher accepts until `release()`; `matcher` is (method, path) => boolean.
  rig.hold = matcher => { let release; const gate = {matcher, promise: new Promise(resolve => { release = resolve; }), release: () => { release(); rig.gates = rig.gates.filter(g => g !== gate); }}; rig.gates.push(gate); return gate; };
  // Answer matching requests with a refusal (`times` of them, default every one) instead of the normal answer.
  rig.fail = (method, pattern, status, code, message, details, times = Infinity) => rig.failures.push({method, pattern, status, code, message, details, times});
  // Make the next `times` matching requests fail the way a lost connection does.
  rig.drop = (method, pattern, times = 1) => rig.drops.push({method, pattern, times});
  rig.count = (method, pattern, from = 0) => rig.log.slice(from).filter(r => r.method === method && pattern.test(r.path)).length;
  const decide = (s, action, body) => {
    const next = {...s, status_revision: s.status_revision + 1, updated_at: new Date().toISOString(), actionable: false};
    next.state = action === 'approve' ? 'approved' : action === 'reject' ? 'rejected' : 'answered';
    next.decision = {kind: action, by: 'o1', at: new Date().toISOString(), feedback: body.feedback ?? null, notes: body.notes ?? null,
      answers: body.answers, selected_choices: body.selected_choices, draft_values: body.draft_values, draft_answer: body.draft_answer};
    return next;
  };
  const route = (method, path, body) => {
    const [pure, query] = path.split('?');
    let m;
    if (method === 'GET' && pure === '/session') return rig.sessionOk ? ok(rig.session) : refuse(500, 'internal_error', 'No session.');
    if (method === 'GET' && pure === '/root/extensions') return ok({extensions: []});
    if (method === 'GET' && pure === '/root/agents') return ok({agents: []});
    if (pure === '/root/attention-queue') { if (method === 'POST') rig.viewed.push(...(body.viewed || [])); return ok({items: [], discarded: []}); }
    if (method === 'GET' && pure === '/me/attention') return ok({projects: [], urgent: []});
    if (method === 'GET' && pure === '/me/attention/deliveries') return ok({items: []});
    if (method === 'POST' && (m = /^\/me\/attention\/signoffs\/([^/]+)\/snooze$/.exec(pure))) {
      const s = rig.signoffs[decodeURIComponent(m[1])];
      rig.signoffs[s.id] = {...s, attention: {...s.attention, snoozed_until: body.until}};
      return ok({signoff_id: s.id, snoozed_until: body.until});
    }
    if (method === 'GET' && pure === '/root/signoffs') return ok({items: rig.pending().map(clone), next_cursor: null, counts: {pending: rig.pending().length}});
    if (method === 'GET' && (m = /^\/root\/signoffs\/([^/]+)$/.exec(pure))) {
      const s = rig.signoffs[decodeURIComponent(m[1])];
      return s ? ok({signoff: clone(s)}) : refuse(404, 'not_found', 'This Signoff no longer exists.');
    }
    if (method === 'POST' && (m = /^\/root\/signoffs\/([^/]+)\/(approve|reject|respond)$/.exec(pure))) {
      const s = rig.signoffs[decodeURIComponent(m[1])];
      if (!s) return refuse(404, 'not_found', 'This Signoff no longer exists.');
      const done = rig.decisions?.get(body.idempotency_key);
      if (done) return ok({signoff: clone(done)});
      if (s.state !== 'pending') return refuse(409, 'conflict', 'This Signoff was already decided.', {signoff: clone(s)});
      if (body.expected_status_revision !== s.status_revision) return refuse(409, 'stale_revision', 'The revision changed.');
      const next = decide(s, m[2], body);
      rig.signoffs[s.id] = next; (rig.decisions ||= new Map()).set(body.idempotency_key, next);
      return ok({signoff: clone(next)});
    }
    if (method === 'POST' && (m = /^\/root\/signoffs\/([^/]+)\/draft$/.exec(pure))) {
      const s = rig.signoffs[decodeURIComponent(m[1])];
      if (!s || s.state !== 'pending' || body.expected_status_revision !== s.status_revision) return refuse(409, 'stale_revision', 'The revision changed.');
      const next = {...s, status_revision: s.status_revision + 1, draft_review: {values: {...body.values}, revision: s.draft_review.revision + 1}};
      rig.signoffs[s.id] = next;
      return ok({signoff: clone(next)});
    }
    if (method === 'POST' && (m = /^\/root\/signoffs\/([^/]+)\/amend$/.exec(pure))) {
      const s = rig.signoffs[decodeURIComponent(m[1])];
      if (!s) return refuse(404, 'not_found', 'This Signoff no longer exists.');
      if (s.state !== 'pending' || body.expected_status_revision !== s.status_revision) return refuse(409, 'stale_revision', 'The revision changed.');
      const next = {...s, id: s.id + '-r2', supersedes_id: s.id, status_revision: 1, proposal_revision: s.proposal_revision + 1, payload_hash: s.payload_hash + '2'};
      rig.signoffs[s.id] = {...s, state: 'cancelled', status_revision: s.status_revision + 1, superseded_by_id: next.id, actionable: false};
      rig.add(next);
      return ok({signoff: clone(next)});
    }
    return refuse(404, 'not_found', 'Unknown request ' + method + ' ' + path);
  };
  const realFetch = window.fetch.bind(window);
  window.fetch = async (url, init = {}) => {
    const text = String(url);
    if (!text.startsWith('/api/')) return realFetch(url, init);
    const method = (init.method || 'GET').toUpperCase(), path = text.slice(4), body = init.body ? JSON.parse(init.body) : undefined;
    const headers = new Headers(init.headers || {});
    const entry = {method, path, body, keepalive: !!init.keepalive, ifNoneMatch: headers.get('If-None-Match'), at: Date.now()};
    rig.log.push(entry);
    await Promise.all(rig.gates.filter(g => g.matcher(method, path)).map(g => g.promise));
    const drop = rig.drops.find(d => d.method === method && d.pattern.test(path) && d.times > 0);
    if (drop) { drop.times--; throw new TypeError('Failed to fetch'); }
    const failure = rig.failures.find(f => f.method === method && f.pattern.test(path) && f.times > 0);
    let answer;
    if (failure) { failure.times--; answer = refuse(failure.status, failure.code, failure.message, failure.details); }
    else answer = route(method, path, body);
    entry.status = answer.status;
    const json = JSON.stringify(answer.body), responseHeaders = {'content-type': 'application/json'};
    if (method === 'GET' && answer.status === 200 && rig.etags) {
      const etag = '"' + hash(json) + '"'; responseHeaders.etag = etag;
      if (entry.ifNoneMatch === etag) { entry.status = 304; return new Response(null, {status: 304, headers: responseHeaders}); }
    }
    return new Response(json, {status: answer.status, headers: responseHeaders});
  };
  // The test's own setup (seed Signoffs, storage) runs before any dashboard file does.
  if (window.__setupSource) (0, eval)('(' + window.__setupSource + ')')(rig);
})();
