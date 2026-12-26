const focusJournal = (() => {
  const TITLE = 'Notes';
  const mounts = new Map();   // pane -> {handle, root}
  const carriedKey = id => `qorqbot.notesCarried.${id}`;
  const carried = id => { try { return localStorage.getItem(carriedKey(id)) === '1'; } catch { return false; } };
  const markCarried = id => { try { localStorage.setItem(carriedKey(id), '1'); } catch {} };
  const editor = () => typeof ntEditor === 'undefined' ? null : ntEditor;

  // Older notes kept a ball's state as a U+2063 token after its dash; it becomes an ordinary status.
  function untoken(text, known) {
    const statuses = {...known};
    const content = text.split('\n').map(line => {
      const found = /^([ \t]*-)\u2063(white|in_progress|done|blocked|cancelled)\u2063/.exec(line);
      if (!found) return line;
      const clean = found[1] + line.slice(found[0].length), key = ntParseRaw(clean).display.trim();
      if (!(key in statuses)) statuses[key] = found[2];
      return clean;
    }).join('\n');
    return {content, statuses};
  }

  // The last list, kept in IndexedDB so a pane paints at once; stale saves are still refused by revision.
  let cached = null, reading = null, writeTimer = null;
  const settle = request => new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  const openDb = () => {
    const request = indexedDB.open('qorqbot-notes', 1);
    request.onupgradeneeded = () => request.result.createObjectStore('lists');
    return settle(request);
  };
  const readCache = () => reading ||= (async () => {
    try {
      const db = await openDb();
      const rows = await settle(db.transaction('lists').objectStore('lists').get('/root'));
      db.close();
      if (Array.isArray(rows)) cached ||= rows;
    } catch {}
    return cached;
  })();
  function remember(rows) {
    cached = rows;
    clearTimeout(writeTimer);
    writeTimer = setTimeout(async () => {
      try {
        const db = await openDb(), transaction = db.transaction('lists', 'readwrite');
        transaction.objectStore('lists').put(rows, '/root');
        transaction.oncomplete = () => db.close();
      } catch {}
    }, 500);
  }
  if (typeof indexedDB !== 'undefined') void readCache();

  // Shown as page 1 only (cursor and total are unknown until the server answers); pinned pages are always on it.
  const show = rows => { ntNotes = rows; ntLoadedScope = '/root'; ntNext = null; ntTotal = rows.length; ntLoadedPages = 1; };
  async function pickDefault(handle) {
    if (ls('nt:/root')) return;
    const rank = note => note.title === TITLE ? -1 : 0;
    const pinned = ntNotes.filter(note => note.pinned).sort((a, b) => rank(a) - rank(b) || String(b.updatedAt).localeCompare(String(a.updatedAt)))[0];
    if (pinned) await handle.select(pinned.id);
  }
  // The read that notices a change must paint it: the Journal's own concurrent read then finds nothing new.
  async function reread(handle, isLive) { if (await handle.fetch() && isLive()) ntRepaint(); }

  async function carryOver(p, handle, isLive) {
    const id = p.agentId;
    if (carried(id)) return;
    let layout;
    try { layout = coreData(await api(`/root/agents/${encodeURIComponent(id)}/focus-layout`)); } catch { return; }
    if (!isLive() || !Array.isArray(layout?.blocks)) return;
    const raw = layout.blocks.map(block => block.text).join('\n\n');
    if (['', 'Your notes here'].includes(raw.trim())) return markCarried(id);
    await reread(handle, isLive);
    if (!isLive()) return;
    const role = String(p.workspaceRole || '').replace(/[-_]+/g, ' ').trim().replace(/^./, c => c.toUpperCase());
    const exists = name => ntNotes.some(note => note.title === name);
    const title = role && exists(TITLE) ? `${TITLE} · ${role}` : TITLE;
    if (exists(title)) return markCarried(id);
    const {content, statuses} = untoken(raw, layout.statuses || {});
    const made = await ntCreate({title, content, pinned: true}, '/root');
    if (!made) return;
    if (Object.keys(statuses).length) await ntPatch('/root', made.id, {statuses});
    markCarried(id);
    await reread(handle, isLive);
  }

  function mount(p, board) {
    const host = board.querySelector('.agfocus-notes');
    if (!p.agentId || !host || typeof journalMount !== 'function') return () => {};
    const div = className => Object.assign(document.createElement('div'), {className});
    const root = div('agent-journal-host agfocus-journal');
    host.replaceChildren(root);
    let dead = false;
    const isLive = () => !dead && !!p.focusMount?.isConnected && p.view === 'focus';
    if (cached && ntLoadedScope !== '/root') show(cached);
    const handle = journalMount(root, {scope: '/root', isCurrent: isLive});
    if (ntLoadedScope === '/root') void pickDefault(handle);
    else if (typeof indexedDB !== 'undefined') void readCache().then(rows => {
      if (!rows || !isLive() || ntLoadedScope === '/root' || !root.querySelector('.nt-loading')) return;
      show(rows);
      ntRender();
      return pickDefault(handle);
    });
    const voice = div('gchat-voice-float agfocus-notes-voice');
    host.append(voice);
    let caret = null;
    const keepCaret = () => { caret = editor()?.caret?.() || caret; };
    document.addEventListener('selectionchange', keepCaret);
    // voiceInput reads the field's `disabled` and calls focus(); the open page's editor stands in.
    const stand = document.createElement('textarea');
    Object.defineProperty(stand, 'disabled', {get: () => !editor()});
    stand.focus = () => editor()?.doc?.focus?.({preventScroll: true});
    const mic = typeof voiceInput === 'undefined' ? null : voiceInput.attach({form: voice, input: stand,
      insertText: text => editor() ? editor().insertText(text, caret) : false, hotkeyFallback: false});
    mounts.set(p, {handle, root});
    void (async () => {
      try { await carryOver(p, handle, isLive); } catch {}
      if (!isLive()) return;
      await reread(handle, isLive).catch(() => {});
      if (isLive()) await pickDefault(handle);
    })();
    return () => {
      dead = true;
      mounts.delete(p);
      document.removeEventListener('selectionchange', keepCaret);
      mic?.dispose();
      voice.remove();
      handle?.dispose();
    };
  }
  function load(p) {
    const entry = mounts.get(p);
    if (!entry) return Promise.resolve();
    return entry.handle.fetch().then(changed => {
      // The first reply may have landed while another view was shown, leaving "Loading notes" up.
      if (entry.root.querySelector('.nt-loading')) { ntRender(); return pickDefault(entry.handle); }
      if (changed) ntRepaint();
    }).catch(() => {});
  }
  function focus(p) {
    const open = mounts.has(p) && editor();
    if (open && !open.placeCaret(open.caret())) open.focusLine(Infinity, Infinity);
  }
  return {mount, load, focus, remember};
})();
