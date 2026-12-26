// The start of the page. This is the first script, so it uses nothing of the others.
// It asks for everything the page reads at its start in one request (/root/start), before the other scripts and the styles load. The
// answer is a stream with one line per part, each sent the moment it is ready. `pageStart.read(key, ask)` (used by js/core.js `api`)
// gives a reader the part that stands for its path, and asks as always when there is none.
// `pageStart.settled(run)` runs once the first real content is on the screen and the browser is idle; with `latest`, at the latest
// that many ms after the page began. The views say when they show their content through `uiSpeed.ready` (js/speed.js).
const pageStart = (() => {
  const FRESH_MS = 3000;      // how long a part is good after it arrived
  const PATIENCE_MS = 1500;   // a reader whose part is not there by then asks for itself too, and uses what comes first
  const LATER_MS = 2000;
  const ORDER = ['session', 'project', 'testing-mode', 'agents', 'runtime', 'display-preferences', 'chat', 'reminders-due', 'attention-queue', 'signoffs',
    'reply-notifications', 'account', 'chat-options', 'chat-models', 'extensions', 'sessions', 'connector-status', 'onboarding'];
  // The kinds of change (app/qorqut/service/changes.py) that can show in a part, in any project. An empty list: it is read from
  // files, of which no change tells. A part that is not listed is void after every change: no kind stands for all that it shows.
  const KINDS = {session: ['agents', 'owner_settings'], 'testing-mode': ['owner_settings'], 'display-preferences': ['owner_settings'], agents: ['agents'], runtime: ['agents'],
    chat: ['attention', 'agents'], 'chat-options': ['agents'], 'chat-models': ['agents'], 'reminders-due': ['jobs_routines', 'schedules'], signoffs: ['signoffs'],
    'attention-queue': ['signoffs', 'attention', 'tasks', 'tables', 'agents', 'jobs_routines', 'schedules'], 'reply-notifications': ['attention', 'signoffs', 'tasks', 'tables', 'agents'],
    account: [], extensions: [], onboarding: []};
  // What a reader asks for -> the part. The due reminders are an operation, not a path: their reader names the part.
  const names = new Map([['/session', 'session'], ['/project', 'project'], ['/root/testing-mode', 'testing-mode'], ['/root/agents', 'agents'],
    ['/root/agents/runtime', 'runtime'], ['/root/display-preferences', 'display-preferences'], ['reminders-due', 'reminders-due'],
    ['/root/attention-queue', 'attention-queue'], ['/root/signoffs?states=pending&limit=50', 'signoffs'], ['/root/reply-notifications', 'reply-notifications'],
    ['/root/account', 'account'], ['/root/extensions', 'extensions'], ['/root/sessions?state=active', 'sessions'],
    ['/root/connectors?fields=status', 'connector-status'], ['/root/onboarding', 'onboarding']]);
  // Whose chat it is: the agent the link names, else the coordinator, known from the agents' part. Another agent's chat is never waited for.
  const nameChat = agent => {
    const base = `/root/agents/${encodeURIComponent(agent)}/chat`;
    names.set(`${base}?limit=30`, 'chat').set(`${base}/options`, 'chat-options').set(`${base}/models`, 'chat-models');
  };
  const parts = new Map();    // name -> {line: a promise of the part or null, give, at: when it arrived}
  let stream = null, place;
  // Where the change stream (js/events.js) goes on from: the position of the change feed, {seq, nonce}, before any part was read, and
  // the views it feeds as their parts brought them, name -> {tag, data}. It waits for those: what changes meanwhile comes after.
  const VIEWS = 4, from = {at: null, views: {}}, placed = new Promise(resolve => { place = resolve; });
  const position = () => Promise.race([placed, new Promise(resolve => setTimeout(resolve, PATIENCE_MS))]).then(() => from);
  // A change the page knows of (js/core.js `dataChanged`) makes the parts void that can show it: whoever waits for one asks for
  // itself, at once. The stream goes on for the others. Without `kinds` every part is void, and the stream ends.
  function drop(kinds = null) {
    const gone = [...parts].filter(([name]) => !kinds || !KINDS[name] || KINDS[name].some(kind => kinds.includes(kind)));
    for (const [name] of gone) parts.delete(name);
    if (!kinds) { stream?.abort(); stream = null; }
    for (const [, part] of gone) part.give(null);
  }
  function arrived(text, linked) {
    if (!text.trim()) return;
    const line = JSON.parse(text), part = parts.get(line.part);
    if (line.part === 'position') from.at = line.body;
    if (line.tag) { from.views[line.part] = {tag: line.tag, data: line.body.data}; if (Object.keys(from.views).length === VIEWS) place(); }
    if (!part) return;
    const lead = line.part === 'agents' && !linked && line.body?.data?.agents?.find?.(agent => agent?.role?.id === 'ordubashy');
    if (lead) nameChat(lead.agent_id);
    part.at = performance.now(); part.give(line);
  }
  async function begin(linked) {
    const mine = stream = new AbortController();
    if (linked) nameChat(linked);
    for (const name of ORDER) {
      const part = {at: null};
      part.line = new Promise(resolve => { part.give = resolve; });
      parts.set(name, part);
    }
    try {
      const answer = await fetch(`/api/root/start?parts=${ORDER.join(',')}${linked ? `&agent=${encodeURIComponent(linked)}` : ''}`, {signal: mine.signal});
      if (answer.ok) {
        const reader = answer.body.getReader(), decoder = new TextDecoder();
        let rest = '';
        for (let done = false; !done;) {
          const chunk = await reader.read();
          done = chunk.done;
          const lines = (rest + decoder.decode(chunk.value, {stream: !done})).split('\n');
          rest = lines.pop();
          if (stream === mine) for (const text of lines) arrived(text, linked);
        }
      }
    } catch (_) { /* An older server, a broken stream or a change: whoever still waits asks for itself. */ }
    place();
    if (stream !== mine) return;
    for (const [name, part] of parts) if (part.at === null) { parts.delete(name); part.give(null); }
    setTimeout(() => { if (stream === mine) drop(); }, FRESH_MS);
  }
  // An answer that the change stream brought (js/live-views.js) stands for its part from now on, as if it had just been read.
  function give(name, data) {
    const path = name === 'reminders-due' ? null : [...names].find(([, part]) => part === name)[0], line = {path, status: 200, body: {status: 'ok', data}};
    parts.get(name)?.give(line);
    parts.set(name, {line: Promise.resolve(line), give() {}, at: performance.now()});
  }
  // Resolves to a Response: the part's, exactly as its own request would have been answered, or the one of `ask()`.
  function read(key, ask) {
    const name = names.get(key), part = parts.get(name);
    if (!part || (part.at !== null && performance.now() - part.at > FRESH_MS)) return ask();
    return new Promise((resolve, reject) => {
      let asked = false;
      const own = () => { if (!asked) { asked = true; ask().then(resolve, reject); } };
      const patience = setTimeout(own, PATIENCE_MS);
      void part.line.then(line => {
        clearTimeout(patience);
        if (!line || line.path !== (name === 'reminders-due' ? null : key)) { own(); return; }
        if (line.status >= 400 && parts.get(name) === part) parts.delete(name);   // trying again asks again
        resolve(new Response(JSON.stringify(line.body), {status: line.status, headers: line.etag ? {ETag: line.etag} : {}}));
      });
    });
  }

  let shown;
  const content = new Promise(resolve => { shown = resolve; });
  const idle = run => typeof requestIdleCallback === 'function' ? requestIdleCallback(run) : setTimeout(run, 0);
  function settled(run, latest = null) {
    let ran = false;
    const once = () => { if (!ran) { ran = true; run(); } };
    void content.then(() => idle(once));
    if (latest !== null) setTimeout(once, Math.max(0, latest - performance.now()));
  }
  // For the reads of what nobody sees at first.
  const later = run => settled(run, LATER_MS);

  // An agent's id is a UUID; a link that names anything else opens the coordinator.
  const link = new URLSearchParams(location.search), linked = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.exec(link.get('agent') || '')?.[0] || null;
  if (!link.has('agent-pane-embed')) void begin(linked); else place();
  return {read, give, position, drop, shown: () => shown(), settled, later};
})();
