const voiceInputModel = (() => {
  const RECORDINGS = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus'];
  const MAX_SECONDS = 900, BITS_PER_SECOND = 32000; // 15 minutes stay near 4 MB
  const WAVE_BARS = 20, WAVE_TICK_MS = 80, BAR_MIN = 2, BAR_MAX = 24; // bar heights in px
  const isHotkey = event => event?.code === 'Space' && event.ctrlKey && event.shiftKey && !event.altKey && !event.metaKey
    && !event.repeat && !event.isComposing;
  const hotkeyLabel = platform => /mac|iphone|ipad/i.test(platform || '') ? '⌃⇧Space' : 'Ctrl+Shift+Space';
  const mediaType = type => String(type || '').split(';', 1)[0].trim().toLowerCase();
  const pickRecording = supports => RECORDINGS.find(type => {
    try { return supports(type); } catch { return false; }
  }) || '';
  // Puts `spoken` over the selection, spaced from its neighbours and cut to `maxLength`.
  function insert(draft, start, end, spoken, maxLength = Infinity) {
    const value = String(draft ?? ''), text = String(spoken ?? '').trim();
    const from = Math.max(0, Math.min(start ?? value.length, value.length)), to = Math.max(from, Math.min(end ?? from, value.length));
    if (!text) return {value, cursor: to, inserted: ''};
    const before = value.slice(0, from), after = value.slice(to);
    const spaced = (before && !/\s$/.test(before) ? ' ' : '') + text + (after && !/^[\s.,;:!?)]/.test(after) ? ' ' : '');
    const inserted = spaced.slice(0, Math.max(0, maxLength - before.length - after.length));
    return {value: before + inserted + after, cursor: before.length + inserted.length, inserted};
  }
  function microphoneProblem(error) {
    const name = error?.name || '';
    return name === 'NotAllowedError' || name === 'SecurityError' ? 'Allow the microphone for this page to use voice input.'
      : name === 'NotFoundError' || name === 'OverconstrainedError' ? 'No microphone was found.'
        : name === 'NotReadableError' ? 'The microphone is in use by another app.' : 'The microphone could not be started.';
  }
  // 0..1 from byte time-domain samples (128 is silence); the floor hides room noise, the root lifts quiet speech.
  function level(samples) {
    const size = samples?.length || 0; if (!size) return 0;
    let sum = 0; for (const sample of samples) sum += ((sample - 128) / 128) ** 2;
    return Math.min(1, Math.sqrt(Math.max(0, Math.sqrt(sum / size) - 0.01) * 5));
  }
  const barHeight = value => Math.round(BAR_MIN + (BAR_MAX - BAR_MIN) * Math.max(0, Math.min(1, Number(value) || 0)));
  function elapsedLabel(ms) {
    const seconds = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
  }
  const pushLevel = (history, value, size = WAVE_BARS) => [...Array(size).fill(0), ...(history || []).slice(-(size - 1)), value].slice(-size);
  const statusOf = connectors => (Array.isArray(connectors) ? connectors : []).find(entry => entry?.id === 'openrouter')?.status || 'not_installed';
  const showsMicrophone = status => !!status && status !== 'not_installed'; const canRecord = status => status === 'ready';
  return {RECORDINGS, MAX_SECONDS, BITS_PER_SECOND, WAVE_BARS, WAVE_TICK_MS, BAR_MIN, BAR_MAX, isHotkey, hotkeyLabel, mediaType,
    pickRecording, insert, microphoneProblem, level, barHeight, elapsedLabel, pushLevel, statusOf, showsMicrophone, canRecord};
})();
if (typeof module !== 'undefined') module.exports = voiceInputModel;

// OpenRouter's state, asked for by the microphone and the call: one small read between them, a minute old at most. A read that
// a change overtook is made once more.
async function openRouterStatus() {
  const read = () => uiReads.read('connector-status',
    async () => coreData(await api('/root/connectors?fields=status')).connectors, {maxAge: 60000});
  return voiceInputModel.statusOf(await read().catch(error => { if (error?.name === 'AbortError') return read(); throw error; }));
}

const voiceInput = (() => {
  const svg = (cls, weight, rest) => `<svg ${cls}width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"`
    + ` stroke-width="${weight}" stroke-linecap="round" ${rest}</svg>`;
  const SPINNER = svg('class="gchat-mic-spinner" ', 2, 'aria-hidden="true"><path d="M12 3a9 9 0 1 0 9 9"/>');
  const ICON = svg('', 1.75, 'stroke-linejoin="round" aria-hidden="true"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21M8.5 21h7"/>');
  const controllers = new Set(); let status = null;
  // Also the public `refresh`: the last known status stands until the new one arrives.
  function refresh() { uiReads.invalidate('connector-status'); return readStatus(); }
  function readStatus() {
    return openRouterStatus().then(next => { status = next; })
      .catch(() => { status ||= 'not_installed'; })
      .finally(() => { controllers.forEach(controller => controller.paint()); });
  }
  async function openConnections() {
    // an agent's pane in its own frame asks the page around it
    const page = typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane ? window.parent : window;
    ls('qorqbot:settings-section', 'connections'); await page.selectGlobal('settings');
    if (page === window && typeof settingsShowSection === 'function') settingsShowSection('connections');
  }
  const retry = run => ({stay: true, actions: [{label: 'Try again', run}, {label: 'Discard', run() {}}]});

  // options: {form, input, before, maxLength, onChange, insertText(text) -> went in (for a non-textarea),
  // hotkeyFallback, say(text, {error, stay, actions}) -> dismiss}
  function attach(options) {
    const {form, input} = options, model = voiceInputModel; const button = document.createElement('button');
    // js/oncall-call.js reads this class and data-state="recording" to stop listening meanwhile.
    button.type = 'button'; button.className = 'gchat-mic quiet'; button.hidden = true; button.innerHTML = ICON;
    form.insertBefore(button, options.before || null); const wave = document.createElement('div');
    wave.className = 'gchat-wave'; wave.hidden = true; wave.setAttribute('aria-hidden', 'true');
    wave.innerHTML = `<span class="gchat-wave-bars">${'<span></span>'.repeat(model.WAVE_BARS)}</span><span class="gchat-wave-time">0:00</span>`;
    form.insertBefore(wave, form.querySelector(':scope > .gchat-attach') || button);
    const bars = [...wave.querySelector('.gchat-wave-bars').children], clock = wave.querySelector('.gchat-wave-time');
    let state = 'idle', recorder = null, stream = null, chunks = [], timer = 0, locked = false, lockedWhy = '', cancelled = false;
    let disposed = false, after = null, transcribing = false, clearWords = () => {};
    let audio = null, analyser = null, samples = null, ticker = 0, history = [], startedAt = 0;

    function tell(text, {stay = false, actions = []} = {}) {
      clearWords(); if (!disposed) clearWords = (options.say || sayBeside)(text, {error: true, stay, actions});
    }
    function sayBeside(text, {stay, actions}) {
      const line = elt('div', 'gchat-voice-note'); line.setAttribute('role', 'alert'); let timeout = 0;
      const close = () => { clearTimeout(timeout); line.remove(); };
      const press = (cls, label, onclick) => {
        const control = elt('button', cls, label); control.type = 'button'; control.onclick = onclick; line.append(control);
        return control;
      };
      line.append(elt('span', '', text));
      for (const action of actions) press('btn-line btn-sm', action.label, () => { close(); void action.run(); });
      press('gchat-voice-note-close', '×', close).setAttribute('aria-label', 'Close message'); form.insertBefore(line, wave);
      if (!stay) timeout = setTimeout(close, 9000);
      return close;
    }
    function paint() {
      if (disposed) return;
      button.hidden = !model.showsMicrophone(status);
      if (button.dataset.state !== state) button.innerHTML = state === 'working' ? SPINNER : ICON;
      button.dataset.state = state;
      button.disabled = state === 'working' || (state === 'idle' && (locked || input.disabled));
      button.setAttribute('aria-pressed', String(state === 'recording'));
      const label = state === 'recording' ? 'Stop and insert what you said' : state === 'working' ? 'Turning your words into text…'
        : lockedWhy ? `Voice input is off. ${lockedWhy}` : `Voice input (${model.hotkeyLabel(navigator.platform)})`;
      button.setAttribute('aria-label', label); button.title = label;
      wave.hidden = state !== 'recording'; wave.dataset.state = state; options.onChange?.();
    }
    function drawWave() {
      history.forEach((value, i) => { bars[i].style.height = model.barHeight(value) + 'px'; });
      const text = model.elapsedLabel(Date.now() - startedAt); if (clock.textContent !== text) clock.textContent = text;
    }
    function tick() {
      if (analyser) {
        try {
          analyser.getByteTimeDomainData(samples); history = model.pushLevel(history, model.level(samples));
        } catch { analyser = null; }
      }
      drawWave();
    }
    function closeAudio() {
      try { audio?.close().catch(() => {}); } catch { /* already closed */ }
      audio = analyser = samples = null;
    }
    // Without Web Audio, or with reduced motion, only the clock runs; the analyser never reaches the speakers.
    function startWave() {
      history = model.pushLevel([], 0); startedAt = Date.now();
      const still = typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
      const Context = typeof window !== 'undefined' && (window.AudioContext || window.webkitAudioContext);
      if (!still && Context) {
        try {
          audio = new Context(); analyser = audio.createAnalyser();
          analyser.fftSize = 512; audio.createMediaStreamSource(stream).connect(analyser);
          samples = new Uint8Array(analyser.fftSize); audio.resume?.().catch(() => {});
        } catch { closeAudio(); }
      }
      drawWave(); ticker = setInterval(tick, still ? 250 : model.WAVE_TICK_MS);
    }
    function release() {
      clearTimeout(timer); clearInterval(ticker); closeAudio(); stream?.getTracks().forEach(track => track.stop());
      stream = recorder = null; chunks = [];
    }
    async function finish(type) {
      const blob = new Blob(chunks, {type}); release();
      const then = cancelled ? null : after;
      after = null; if (!cancelled && blob.size) return transcribe(blob, type, then);
      state = 'idle'; paint(); then?.();
    }
    // Answers whether the words went in; words that did not stay with their message.
    function place(text) {
      const keep = why => { tell(why, retry(() => place(text))); return false; };
      if (options.insertText) return options.insertText(text) ? true : keep('Your words could not be put in.');
      if (input.disabled) return keep('Your words are kept. Put them in when this chat takes text again.');
      const draft = model.insert(input.value, input.selectionStart, input.selectionEnd, text, options.maxLength);
      if (!draft.inserted.trim()) return keep('The message is full. Send it or shorten it, then try again.');
      input.value = draft.value; input.setSelectionRange(draft.cursor, draft.cursor);
      input.dispatchEvent(new Event('input', {bubbles: true})); return true;
    }
    async function transcribe(blob, type, then = null) {
      if (disposed || (state !== 'idle' && state !== 'recording')) return;
      state = 'working'; transcribing = true; paint();
      try {
        const data = coreData(await api('/root/extensions/openrouter/transcribe',
          {method: 'POST', headers: {'Content-Type': model.mediaType(type) || 'audio/webm'}, body: blob}));
        if (disposed) return;
        then = after || then;
        if (!String(data.text || '').trim()) tell('Nothing was heard. Try again a little closer to the microphone.');
        else if (!place(data.text)) then = null;
      } catch (failure) {
        then = null;
        // The service's own sentence (balance, refused key) says what to do; the recording is kept.
        tell(failure.serverMessage || failure.message || 'Your words could not be turned into text.',
          retry(() => transcribe(blob, type)));
      }
      after = null; transcribing = false; state = 'idle'; paint();
      if (!disposed && !input.disabled) input.focus();
      if (!disposed) then?.(); // taking the focus can close the composer
    }
    function fail(why) { state = 'idle'; paint(); tell(why); }
    async function start() {
      if (state !== 'idle' || locked || input.disabled) return;
      clearWords();
      if (!model.canRecord(status)) await refresh();
      if (disposed) return;
      if (!model.canRecord(status)) {
        tell('Voice input needs OpenRouter. Connect it in Settings, Connections.',
          {stay: true, actions: [{label: 'Open Connections', run: openConnections}]});
        return;
      }
      if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') {
        tell(window.isSecureContext ? 'This browser cannot record audio.' : 'Voice input needs this page opened on this computer or over https.');
        return;
      }
      // Disabling the button drops its focus, and Escape is only heard from inside the composer.
      const focused = document.activeElement === button; state = 'working'; paint();
      try { stream = await navigator.mediaDevices.getUserMedia({audio: true}); }
      catch (failure) { return fail(model.microphoneProblem(failure)); }
      if (disposed) return release();
      const wanted = model.pickRecording(type => MediaRecorder.isTypeSupported(type));
      try {
        recorder = new MediaRecorder(stream, {audioBitsPerSecond: model.BITS_PER_SECOND, ...(wanted ? {mimeType: wanted} : {})});
      } catch { release(); return fail('This browser cannot record audio.'); }
      chunks = []; cancelled = false; const active = recorder;
      active.addEventListener('dataavailable', event => { if (event.data?.size) chunks.push(event.data); });
      active.addEventListener('stop', () => { void finish(active.mimeType || wanted || 'audio/webm'); });
      active.addEventListener('error', () => { cancelled = true; tell('The recording stopped unexpectedly.'); });
      active.start(); startWave(); timer = setTimeout(() => stop(), model.MAX_SECONDS * 1000); state = 'recording'; paint();
      if (focused && document.activeElement === document.body) button.focus({preventScroll: true});
    }
    function stop(discard = false) {
      if (state !== 'recording' || !recorder) return;
      cancelled = discard; if (discard) after = null;
      clearTimeout(timer);
      if (recorder.state !== 'inactive') recorder.stop();
    }
    const toggle = () => { if (state === 'recording') stop(); else void start(); };
    function sendWhenDone(send) {
      if (state === 'recording') {
        after = send; stop();
      } else if (transcribing) after = send;
      else send();
    }
    const onClick = () => toggle();
    const onKey = event => {
      if (event.key !== 'Escape' || state !== 'recording') return;
      event.preventDefault(); event.stopPropagation(); stop(true);
    };
    button.addEventListener('click', onClick); form.addEventListener('keydown', onKey);
    const controller = {
      paint, toggle,
      fallback: options.hotkeyFallback !== false,
      get input() { return input; },
      get usable() { return !disposed && !button.hidden && form.isConnected && form.getClientRects().length > 0; },
      get busy() { return state !== 'idle'; },
    };
    controllers.add(controller); if (status) paint(); else void readStatus();
    return {
      button, wave, sendWhenDone,
      get busy() { return state === 'recording' || transcribing; },
      setLocked(value, why = '') { locked = !!value; lockedWhy = locked ? String(why || '') : ''; paint(); },
      dispose() {
        clearWords(); disposed = true; controllers.delete(controller); after = null;
        stop(true); release(); button.removeEventListener('click', onClick); form.removeEventListener('keydown', onKey);
        button.remove(); wave.remove();
      },
    };
  }

  // The hotkey's composer: the one recording, else the one being typed in, else the last chat on screen.
  function target() {
    const usable = [...controllers].filter(controller => controller.usable);
    return usable.find(c => c.busy) || usable.find(c => c.input === document.activeElement) || usable.filter(c => c.fallback).at(-1);
  }
  if (typeof document !== 'undefined') {
    document.addEventListener('keydown', event => {
      if (!voiceInputModel.isHotkey(event)) return;
      if (event.target instanceof Element && event.target.closest('[role="dialog"]')) return;
      const controller = target();
      if (!controller) return;
      event.preventDefault(); event.stopImmediatePropagation();
      if (!controller.busy && document.activeElement !== controller.input && !controller.input.disabled) controller.input.focus();
      controller.toggle();
    }, true);
    for (const name of ['connectors-painted', 'extension-sign-in-finished']) document.addEventListener(name, () => { void refresh(); });
  }
  return {attach, refresh};
})();
