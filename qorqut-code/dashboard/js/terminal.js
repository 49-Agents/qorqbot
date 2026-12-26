let _termES = null, _term = null, _termRO = null;

// The server PTY keeps running; only this viewer goes.
function teardownTerm() {
  _termRO?.disconnect();
  _termES?.close();
  // _term is cleared first: dispose() fires render and resize callbacks that must not see it
  const term = _term;
  _termRO = _termES = _term = null;
  term?.dispose();
}

// onStat gets "live", "ended" or "disconnected". Returns a function that drops unsent input and closes the viewer.
function mountTerminal(agent, pane, onStat, terminalBase) {
  teardownTerm();
  pane.innerHTML = '<div class="termpane"><div class="termhost" id="termhost"></div></div>';
  const host = $("#termhost", pane);
  const term = new Terminal({
    fontFamily: 'var(--mono, ui-monospace, monospace)', fontSize: 14, cursorBlink: true, scrollback: 8000,
    theme: {background: '#0b0e14', foreground: '#c8d3e0', cursor: '#7dd3fc'},
  });
  term.open(host);
  _term = term;
  const sized = () => host.clientWidth && host.clientHeight;
  const sendSize = () => post(`${terminalBase}/resize`, {cols: term.cols, rows: term.rows});

  const fit = () => {
    // a hidden viewer must not resize the shared PTY
    if (_term !== term || !host.isConnected || !sized()) return;
    // xterm's measured cell, else an estimate for 14px mono; too large an estimate would clip the input line
    const cell = term._core?._renderService?.dimensions?.css?.cell;
    const style = typeof getComputedStyle === 'function' ? getComputedStyle(host) : {};
    const px = name => Number.parseFloat(style[name]) || 0;
    const viewport = host.querySelector('.xterm-viewport');
    const gutter = viewport ? Math.max(0, viewport.offsetWidth - viewport.clientWidth) : 0;
    const width = Math.max(0, host.clientWidth - px('paddingLeft') - px('paddingRight') - gutter);
    const height = Math.max(0, host.clientHeight - px('paddingTop') - px('paddingBottom'));
    const cols = Math.max(20, Math.floor(width / (cell?.width || 8.4))), rows = Math.max(6, Math.floor(height / (cell?.height || 18.5)));
    if (cols === term.cols && rows === term.rows) return;
    const atBottom = term.buffer.active.viewportY >= term.buffer.active.baseY;
    term.resize(cols, rows);
    sendSize();
    if (atBottom) term.scrollToBottom();
  };
  requestAnimationFrame(fit);
  let settle;
  _termRO = new ResizeObserver(() => { clearTimeout(settle); settle = setTimeout(fit, 100); });
  _termRO.observe(host);

  const report = status => {
    if (_term !== term) return;
    try { onStat?.(status); } catch {}
  };

  let replayNext = false, replaying = false, written = Promise.resolve();
  const stream = _termES = new EventSource(evUrl(`${terminalBase}/stream`));
  // the first layout can precede the server's preparation, so the size is sent again once attached
  stream.onopen = () => { if (_term === term && sized()) sendSize(); };
  stream.addEventListener('replay', () => { replayNext = true; });
  stream.onmessage = ({data}) => {
    const replay = replayNext;
    replayNext = false;
    written = written.then(() => new Promise(resolve => {
      if (_term !== term) return resolve();
      const done = () => { replaying = false; resolve(); };
      replaying = replay;
      try {
        const binary = atob(data), bytes = new Uint8Array(binary.length);
        for (let i = binary.length; i--;) bytes[i] = binary.charCodeAt(i);
        term.write(bytes, done);
      } catch { done(); }
    }));
    report('live');
  };
  stream.addEventListener('done', () => report('ended'));
  // no retry: it would replay the whole scrollback a second time
  stream.onerror = () => {
    stream.close();
    if (_termES === stream) _termES = null;
    report('disconnected');
  };

  // keystrokes coalesce while a request is in flight; a failed write stops input for good
  let queued = '', sending = false, failed = false;
  const flush = async () => {
    if (sending) return;
    sending = true;
    while (!failed && _term === term && queued) {
      const data = queued.slice(0, 57344); // the server bounds the size of one request
      queued = queued.slice(data.length);
      try { failed = !!(await post(`${terminalBase}/input`, {data})).error; } catch { failed = true; }
      if (failed) report('disconnected');
    }
    sending = false;
  };
  term.onData(typed => {
    // replayed terminal queries must not type their generated replies into the shell
    if (failed || _term !== term || (replaying && /^\x1b\[(?:\?|>)?[0-9;]*[cnR]$/.test(typed))) return;
    queued += typed;
    flush();
  });

  return () => { queued = ''; teardownTerm(); };
}
