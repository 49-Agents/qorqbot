// Notes in the Focus area: the Global Journal's pages, the same for every agent's pane (js/notes.js `journalMount`).
// The old per-pane text (saved under /root/agents/<id>/focus-layout) is carried over once as a pinned
// Journal page called "Notes" and left untouched where it was. The pinned Notes page opens by default; the owner's last open
// page is remembered by the Journal itself. The microphone floats at the page's bottom right, as it did over the old text.
const focusJournal = (() => {
  const SAMPLE = 'Your notes here', TITLE = 'Notes';
  const mounts = new Map();   // pane -> {handle, root, dispose}
  const carriedKey = id => `qorqbot.notesCarried.${id}`;
  const carried = id => { try { return localStorage.getItem(carriedKey(id)) === '1'; } catch { return false; } };
  const markCarried = id => { try { localStorage.setItem(carriedKey(id), '1'); } catch { /* Asked again next time; the title check keeps it from being copied twice. */ } };
  // Notes saved by an earlier version kept a ball's state as an invisible token after its dash; they become statuses like a Journal page's.
  const TOKEN = /^([ \t]*-)⁣(white|in_progress|done|blocked|cancelled)⁣/;
  function untoken(text, statuses) {
    const kept = {...statuses};
    const lines = text.split('\n').map(line => {
      const m = TOKEN.exec(line);
      if (!m) return line;
      const clean = m[1] + line.slice(m[0].length), key = ntParseRaw(clean).display.trim();
      if (!(key in kept)) kept[key] = m[2];
      return clean;
    });
    return {text: lines.join('\n'), statuses: kept};
  }
  // The last notes list, kept in this browser (IndexedDB) so a pane paints at once and the fresh list replaces it seconds
  // later. Saves still carry the page's revision, so an edit on a stale copy is refused by the server, never lost.
  const DB = 'qorqbot-notes', STORE = 'lists', KEY = '/root';
  let cached = null, cachedReady = null, saveTimer = null;
  const idb = () => new Promise((resolve, reject) => {
    const req = indexedDB.open(DB, 1);
    req.onupgradeneeded = () => req.result.createObjectStore(STORE);
    req.onsuccess = () => resolve(req.result); req.onerror = () => reject(req.error);
  });
  function readCache() {
    if (cachedReady) return cachedReady;
    cachedReady = (async () => {
      try {
        const db = await idb();
        const rows = await new Promise((resolve, reject) => {
          const r = db.transaction(STORE).objectStore(STORE).get(KEY); r.onsuccess = () => resolve(r.result); r.onerror = () => reject(r.error);
        });
        db.close();
        if (Array.isArray(rows) && !cached) cached = rows;
      } catch { /* No copy: the pane waits for the server as before. */ }
      return cached;
    })();
    return cachedReady;
  }
  function remember(rows) {
    cached = rows;
    clearTimeout(saveTimer);
    saveTimer = setTimeout(async () => {
      try { const db = await idb(); const tx = db.transaction(STORE, 'readwrite'); tx.objectStore(STORE).put(rows, KEY); tx.oncomplete = () => db.close(); }
      catch { /* Kept in memory only. */ }
    }, 500);
  }
  // Paint the kept copy into a pane still showing "Loading notes"; the server's reply then replaces it.
  async function paintCached(root, handle, isLive) {
    const rows = await readCache();
    if (!rows || !isLive() || ntLoadedScope === KEY || !root.querySelector('.nt-loading')) return;
    // The kept copy is painted as the first page only: the next cursor and the server's total are unknown
    // until ntFetch answers. Pinned pages are always on page 1, so the default page still opens from it.
    ntNotes = rows; ntLoadedScope = KEY;
    ntNext = null; ntTotal = rows.length; ntLoadedPages = 1;
    ntRender();
    await pickDefault(handle);
  }
  if (typeof indexedDB !== 'undefined') void readCache();   // start reading at page load, before any pane mounts

  // A second agent's old text gets "Notes · <role>" (e.g. "Notes · Learning applier"); the role id is what the pane knows.
  const agentName = p => String(p.workspaceRole || '').replace(/[-_]+/g, ' ').trim().replace(/^./, c => c.toUpperCase());

  // Opening reads the list twice, here and in the Journal itself. The read that notices a change paints it: the other one, landing
  // a moment later, finds nothing new, and the kept copy would stay on screen.
  async function reread(handle, isLive) { if (await handle.fetch() && isLive()) ntRepaint(); }

  // The agent's old text becomes one pinned page, once. A page of the same title already there (made from another
  // browser or pane) counts as carried, so nothing is copied twice.
  async function carryOver(p, handle, isLive) {
    if (!p.agentId || carried(p.agentId)) return;
    let layout;
    try { layout = coreData(await api(`/root/agents/${encodeURIComponent(p.agentId)}/focus-layout`)); } catch { return; }
    if (!isLive() || !Array.isArray(layout?.blocks)) return;
    const raw = layout.blocks.map(b => b.text).join('\n\n');
    if (!raw.trim() || raw.trim() === SAMPLE) { markCarried(p.agentId); return; }
    await reread(handle, isLive);
    if (!isLive()) return;
    const name = agentName(p), title = ntNotes.some(n => n.title === TITLE) && name ? `${TITLE} · ${name}` : TITLE;
    if (ntNotes.some(n => n.title === title)) { markCarried(p.agentId); return; }
    const {text, statuses} = untoken(raw, layout.statuses || {});
    const made = await ntCreate({title, content: text, pinned: true}, '/root');
    if (!made) return;                                  // not saved: tried again the next time Notes opens
    if (Object.keys(statuses).length) await ntPatch('/root', made.id, {statuses});
    markCarried(p.agentId);
    await reread(handle, isLive);
  }

  async function open(p, handle, isLive) {
    try { await carryOver(p, handle, isLive); } catch { /* The Journal still opens. */ }
    if (!isLive()) return;
    await reread(handle, isLive).catch(() => {});
    if (!isLive()) return;
    await pickDefault(handle);
  }
  // The Journal remembers the page the owner was on; otherwise the pinned Notes page opens.
  async function pickDefault(handle) {
    if (ls('nt:/root')) return;
    const pinned = ntNotes.filter(n => n.pinned).sort((a, b) => (a.title === TITLE ? -1 : 0) - (b.title === TITLE ? -1 : 0) || String(b.updatedAt).localeCompare(String(a.updatedAt)))[0];
    if (pinned) await handle.select(pinned.id);
  }

  function mount(p, board) {
    const host = board.querySelector('.agfocus-notes');
    if (!p.agentId || !host || typeof journalMount !== 'function') return () => {};
    const root = document.createElement('div');
    root.className = 'agent-journal-host agfocus-journal';
    host.replaceChildren(root);
    let dead = false;
    const isLive = () => !dead && !!p.focusMount?.isConnected && p.view === 'focus';
    // The kept list paints at once when it is already read; otherwise as soon as it is. Either way it is the
    // first page only until the server answers: pinned pages are always on page 1, so carryOver and the default
    // page still find what they look for there.
    if (cached && ntLoadedScope !== '/root') { ntNotes = cached; ntLoadedScope = '/root'; ntNext = null; ntTotal = cached.length; ntLoadedPages = 1; }
    const handle = journalMount(root, {scope: '/root', isCurrent: isLive});
    if (ntLoadedScope === '/root') void pickDefault(handle);
    else if (typeof indexedDB !== 'undefined') void paintCached(root, handle, isLive);
    // The microphone: words go where the caret was in the open page.
    const voice = document.createElement('div');
    voice.className = 'gchat-voice-float agfocus-notes-voice';
    host.append(voice);
    let lastCaret = null;
    const keepCaret = () => { const sel = typeof ntEditor !== 'undefined' && ntEditor?.caret?.(); if (sel) lastCaret = sel; };
    document.addEventListener('selectionchange', keepCaret);
    // voiceInput reads the field's `disabled` and calls `focus()`; the open page's editor stands in for it.
    const stand = document.createElement('textarea');
    Object.defineProperty(stand, 'disabled', {get: () => typeof ntEditor === 'undefined' || !ntEditor});
    stand.focus = () => { if (typeof ntEditor !== 'undefined') ntEditor?.doc?.focus?.({preventScroll: true}); };
    const mic = typeof voiceInput === 'undefined' ? null
      : voiceInput.attach({form: voice, input: stand, insertText: text => typeof ntEditor !== 'undefined' && ntEditor ? ntEditor.insertText(text, lastCaret) : false, hotkeyFallback: false});
    mounts.set(p, {handle, root});
    void open(p, handle, isLive);
    return () => {
      dead = true; mounts.delete(p);
      document.removeEventListener('selectionchange', keepCaret);
      mic?.dispose(); voice.remove();
      handle?.dispose();
    };
  }

  // The slow reread while Focus is shown: the page list refreshes; an open page being edited is never repainted.
  function load(p) {
    const entry = mounts.get(p);
    if (!entry) return Promise.resolve();
    return entry.handle.fetch().then(changed => {
      // "Loading notes" is still up when the first reply landed while the pane was on another view; the list is in, so paint it.
      const stuck = !!entry.root.querySelector('.nt-loading');
      if (stuck) ntRender(); else if (changed) ntRepaint();
      if (stuck) return pickDefault(entry.handle);
    }).catch(() => {});
  }
  // The Notes launcher: the caret goes back into the open page.
  function focus(p) {
    if (!mounts.has(p) || typeof ntEditor === 'undefined' || !ntEditor) return;
    if (!ntEditor.placeCaret(ntEditor.caret())) ntEditor.focusLine(Infinity, Infinity);
  }
  return {mount, load, focus, remember};
})();
