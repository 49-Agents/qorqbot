// Voice input for the Chat composer and the Focus notes. OpenRouter is a contract extension: its card in Settings,
// Connections (js/extension-cards.js) signs the owner in or takes a pasted key, and this file only reads whether the
// extension is ready, from the same list (`GET /root/connectors`).
// `voiceInputModel` is pure (unit tested with `node --test dashboard/tests/*.test.js`). `voiceInput.attach` adds the
// microphone button to one composer; the recording goes to the OpenRouter extension's own route and its text is inserted
// where the cursor is.
// The hotkey is Ctrl+Shift+Space: it starts and stops a recording in the composer being typed in, or the one on screen.
// While recording, a small waveform (a loudness history read from the same microphone stream) and the elapsed time sit
// between the text field and the buttons; they go when the recording stops, and the microphone button shows a spinner
// while the words are turned into text. Sending while recording stops the recording, waits for its text and then sends (`sendWhenDone`).
const voiceInputModel = (() => {
  // What a browser can record, most compatible first; the service accepts each by its plain media type.
  const RECORDINGS = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus'];
  const MAX_SECONDS = 900;
  // Speech needs little; this keeps a full 15-minute recording near 4 MB, far under what the service accepts.
  const BITS_PER_SECOND = 32000;
  const isHotkey = event => !!event && event.code === 'Space' && event.ctrlKey && event.shiftKey && !event.altKey && !event.metaKey
    && !event.repeat && !event.isComposing;
  const hotkeyLabel = platform => /mac|iphone|ipad/i.test(platform || '') ? '⌃⇧Space' : 'Ctrl+Shift+Space';
  // The plain media type of a recording, without its codec parameters.
  const mediaType = type => String(type || '').split(';', 1)[0].trim().toLowerCase();
  // The first recording format this browser supports, or '' to let the browser choose its own.
  const pickRecording = supports => RECORDINGS.find(type => { try { return supports(type); } catch (_) { return false; } }) || '';
  // Put spoken text where the selection is, with one space between it and the words around it.
  // Returns the new draft and where the cursor goes; text beyond `maxLength` is not inserted.
  function insert(draft, start, end, spoken, maxLength = Infinity) {
    const value = String(draft ?? ''), text = String(spoken ?? '').trim();
    const from = Math.max(0, Math.min(start ?? value.length, value.length)), to = Math.max(from, Math.min(end ?? from, value.length));
    if (!text) return {value, cursor: to, inserted: ''};
    const before = value.slice(0, from), after = value.slice(to);
    const lead = before && !/\s$/.test(before) ? ' ' : '', tail = after && !/^[\s.,;:!?)]/.test(after) ? ' ' : '';
    const room = Math.max(0, maxLength - before.length - after.length);
    const inserted = (lead + text + tail).slice(0, room);
    return {value: before + inserted + after, cursor: before.length + inserted.length, inserted};
  }
  // What to tell the owner when the microphone cannot be used.
  function microphoneProblem(error) {
    const name = error?.name || '';
    if (name === 'NotAllowedError' || name === 'SecurityError') return 'Allow the microphone for this page to use voice input.';
    if (name === 'NotFoundError' || name === 'OverconstrainedError') return 'No microphone was found.';
    if (name === 'NotReadableError') return 'The microphone is in use by another app.';
    return 'The microphone could not be started.';
  }
  // The recording waveform: WAVE_BARS bars, one new loudness bar every WAVE_TICK_MS, BAR_MIN px (a dot) to BAR_MAX px.
  const WAVE_BARS = 20, WAVE_TICK_MS = 80, BAR_MIN = 2, BAR_MAX = 24;
  // Loudness 0..1 from byte time-domain samples (128 is silence). The floor hides room noise; the square root lifts
  // ordinary speech, which is far quieter than full scale, into clearly visible bars.
  function level(samples) {
    const count = samples?.length || 0;
    if (!count) return 0;
    let sum = 0;
    for (let i = 0; i < count; i++) { const v = (samples[i] - 128) / 128; sum += v * v; }
    return Math.min(1, Math.sqrt(Math.max(0, Math.sqrt(sum / count) - 0.01) * 5));
  }
  const barHeight = value => Math.round(BAR_MIN + (BAR_MAX - BAR_MIN) * Math.max(0, Math.min(1, Number(value) || 0)));
  // Elapsed recording time as m:ss.
  function elapsedLabel(ms) {
    const seconds = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
  }
  // The loudness history after one tick: the newest value enters at the end, the oldest leaves the start, silence pads.
  function pushLevel(history, value, size = WAVE_BARS) {
    const kept = (history || []).slice(-(size - 1));
    return [...Array(Math.max(0, size - 1 - kept.length)).fill(0), ...kept, value].slice(-size);
  }
  // OpenRouter's state in the Connections list: the contract entry's own status (`ready`, `not_set_up`, `setting_up`,
  // `needs_attention`), or 'not_installed' when the list has no such entry.
  const statusOf = connectors => (Array.isArray(connectors) ? connectors : []).find(entry => entry?.id === 'openrouter')?.status || 'not_installed';
  // The microphone is offered whenever the extension is part of this Qorqbot; recording needs it ready.
  const showsMicrophone = status => !!status && status !== 'not_installed';
  const canRecord = status => status === 'ready';
  return {RECORDINGS, MAX_SECONDS, BITS_PER_SECOND, WAVE_BARS, WAVE_TICK_MS, BAR_MIN, BAR_MAX, isHotkey, hotkeyLabel, mediaType,
    pickRecording, insert, microphoneProblem, level, barHeight, elapsedLabel, pushLevel, statusOf, showsMicrophone, canRecord};
})();
if (typeof module !== 'undefined') module.exports = voiceInputModel;

const voiceInput = (() => {
  const SPINNER = '<svg class="gchat-mic-spinner" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M12 3a9 9 0 1 0 9 9"/></svg>';
  const ICON = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21M8.5 21h7"/></svg>';
  const controllers = new Set();
  let status = null, reading = null;
  // Whether the OpenRouter extension is part of this Qorqbot and ready: 'ready', another status of its card (`not_set_up`,
  // `setting_up`, `needs_attention`) or 'not_installed'.
  function readStatus() {
    reading ||= api('/root/connectors').then(result => {
      status = voiceInputModel.statusOf(coreData(result).connectors);
    }).catch(() => { status = status || 'not_installed'; }).finally(() => { reading = null; controllers.forEach(c => c.paint()); });
    return reading;
  }
  // Reads again without hiding the button meanwhile; the last known answer stands until the new one arrives.
  const refresh = () => readStatus();
  // Settings, Connections: where OpenRouter is connected. An agent's pane in its own frame asks the page around it.
  async function openConnections() {
    const page = typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane ? window.parent : window;
    ls('qorqbot:settings-section', 'connections');
    await page.selectGlobal('settings');
    if (page === window && typeof settingsShowSection === 'function') settingsShowSection('connections');
  }
  const BESIDE_MS = 9000;

  // options: {form, input, before, maxLength, onChange, insertText, hotkeyFallback, say}. The button is inserted before `before` inside `form`;
  // `onChange` is called whenever the recording state changes. `insertText(text)`, for a field that is not a textarea (the
  // Focus notes), puts the words in itself and returns whether it could. `hotkeyFallback: false` leaves it out of the
  // hotkey's choice unless it has the caret or is recording. `say(text, {error, stay, actions})` shows what went wrong and returns
  // what takes it away (the chat's message line); without it the words stand beside the button.
  function attach(options) {
    const {form, input} = options;
    const button = document.createElement('button');
    // The call reads this class and `data-state="recording"`, and hears nothing meanwhile (js/oncall-call.js, `dictating`).
    button.type = 'button'; button.className = 'gchat-mic quiet'; button.hidden = true; button.innerHTML = ICON;
    form.insertBefore(button, options.before || null);
    // The waveform is its own grid item between the text field and the first button, in the grid only while it is shown.
    const model = voiceInputModel;
    const wave = document.createElement('div');
    wave.className = 'gchat-wave'; wave.hidden = true; wave.setAttribute('aria-hidden', 'true');
    wave.innerHTML = `<span class="gchat-wave-bars">${'<span></span>'.repeat(model.WAVE_BARS)}</span><span class="gchat-wave-time">0:00</span>`;
    form.insertBefore(wave, form.querySelector(':scope > .gchat-attach') || button);
    const bars = [...wave.querySelector('.gchat-wave-bars').children], clock = wave.querySelector('.gchat-wave-time');
    let state = 'idle', recorder = null, stream = null, chunks = [], timer = 0, locked = false, lockedWhy = '', cancelled = false, disposed = false;
    let after = null, transcribing = false, clearWords = () => {};
    let waving = false, audio = null, analyser = null, samples = null, ticker = 0, history = [], startedAt = 0;
    // One message at a time. A recording or words that were not used live only in the buttons of their message: closing it, starting a
    // new recording or leaving the chat lets them go.
    function tell(text, {stay = false, actions = []} = {}) {
      clearWords();
      if (!disposed) clearWords = (options.say || sayBeside)(text, {error: true, stay, actions});
    }
    function sayBeside(text, {stay, actions}) {
      const line = elt('div', 'gchat-voice-note'); line.setAttribute('role', 'alert');
      let timeout = 0;
      const close = () => { clearTimeout(timeout); line.remove(); };
      line.append(elt('span', '', text));
      for (const action of actions) {
        const press = elt('button', 'btn-line btn-sm', action.label); press.type = 'button';
        press.onclick = () => { close(); void action.run(); };
        line.append(press);
      }
      const shut = elt('button', 'gchat-voice-note-close', '×'); shut.type = 'button'; shut.setAttribute('aria-label', 'Close message');
      shut.onclick = close; line.append(shut);
      form.insertBefore(line, wave);
      if (!stay) timeout = setTimeout(close, BESIDE_MS);
      return close;
    }
    const label = () => state === 'recording' ? 'Stop and insert what you said' : state === 'working' ? 'Turning your words into text…'
      : locked && state === 'idle' && lockedWhy ? `Voice input is off. ${lockedWhy}` : `Voice input (${voiceInputModel.hotkeyLabel(navigator.platform)})`;
    function paint() {
      if (disposed) return;
      button.hidden = !voiceInputModel.showsMicrophone(status);
      if (button.dataset.state !== state) button.innerHTML = state === 'working' ? SPINNER : ICON;
      button.dataset.state = state;
      button.disabled = state === 'working' || (state === 'idle' && (locked || input.disabled));
      button.setAttribute('aria-pressed', state === 'recording' ? 'true' : 'false');
      button.setAttribute('aria-label', label()); button.title = label();
      // Shown only while recording; the spinner on the button covers the wait for the text.
      waving = state === 'recording';
      wave.hidden = !waving; wave.dataset.state = state;
      options.onChange?.();
    }
    // Writes bar heights and the clock only; nothing here reads layout.
    function drawWave() {
      history.forEach((value, i) => { bars[i].style.height = model.barHeight(value) + 'px'; });
      const text = model.elapsedLabel(Date.now() - startedAt);
      if (clock.textContent !== text) clock.textContent = text;
    }
    function tick() {
      if (analyser) { try { analyser.getByteTimeDomainData(samples); history = model.pushLevel(history, model.level(samples)); } catch (_) { analyser = null; } }
      drawWave();
    }
    // Loudness comes from the recorder's own stream. Without Web Audio, or with reduced motion, the bars stay dots and
    // only the clock runs; recording works the same either way. The analyser is never connected to the speakers.
    function startWave() {
      history = model.pushLevel([], 0); startedAt = Date.now();
      const still = typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
      const Context = typeof window !== 'undefined' && (window.AudioContext || window.webkitAudioContext);
      if (!still && Context) {
        try {
          audio = new Context();
          analyser = audio.createAnalyser(); analyser.fftSize = 512;
          audio.createMediaStreamSource(stream).connect(analyser);
          samples = new Uint8Array(analyser.fftSize);
          audio.resume?.().catch(() => {});
        } catch (_) { try { audio?.close(); } catch (_) { /* Already closed. */ } audio = analyser = samples = null; }
      }
      drawWave();
      ticker = setInterval(tick, still ? 250 : model.WAVE_TICK_MS);
    }
    function release() {
      clearTimeout(timer); timer = 0;
      clearInterval(ticker); ticker = 0;
      try { audio?.close().catch(() => {}); } catch (_) { /* Already closed. */ }
      audio = analyser = samples = null;
      stream?.getTracks().forEach(track => track.stop());
      stream = recorder = null; chunks = [];
    }
    async function finish(type) {
      const blob = new Blob(chunks, {type});
      release();
      // A send pressed meanwhile goes ahead once the words are in; a discarded recording drops it.
      const then = cancelled ? null : after;
      after = null;
      if (cancelled || !blob.size) { state = 'idle'; paint(); then?.(); return; }
      await transcribe(blob, type, then);
    }
    // Puts the words where the cursor is and answers whether they went in. Words that do not fit stay with their message.
    function place(text) {
      const keep = {stay: true, actions: [{label: 'Try again', run: () => place(text)}, {label: 'Discard', run() {}}]};
      if (options.insertText) {
        if (options.insertText(text)) return true;
        tell('Your words could not be put in.', keep); return false;
      }
      if (input.disabled) { tell('Your words are kept. Put them in when this chat takes text again.', keep); return false; }
      const next = voiceInputModel.insert(input.value, input.selectionStart, input.selectionEnd, text, options.maxLength);
      if (!next.inserted.trim()) { tell('The message is full. Send it or shorten it, then try again.', keep); return false; }
      input.value = next.value; input.setSelectionRange(next.cursor, next.cursor);
      input.dispatchEvent(new Event('input', {bubbles: true}));
      return true;
    }
    async function transcribe(blob, type, then = null) {
      if (disposed || (state !== 'idle' && state !== 'recording')) return;
      state = 'working'; transcribing = true; paint();
      try {
        const data = coreData(await api('/root/extensions/openrouter/transcribe',
          {method: 'POST', headers: {'Content-Type': voiceInputModel.mediaType(type) || 'audio/webm'}, body: blob}));
        if (disposed) return;
        // A send pressed during transcription is taken too.
        then = after || then;
        if (!String(data.text || '').trim()) tell('Nothing was heard. Try again a little closer to the microphone.');
        else if (!place(data.text)) then = null;
      // The service's own sentence (OpenRouter's balance, a refused key) says what to do; the generic wording for a
      // server-side refusal would not. The recording is kept so it need not be said again.
      } catch (failure) {
        then = null;
        tell(failure.serverMessage || failure.message || 'Your words could not be turned into text.',
          {stay: true, actions: [{label: 'Try again', run: () => transcribe(blob, type)}, {label: 'Discard', run() {}}]});
      }
      after = null; transcribing = false;
      state = 'idle'; paint();
      if (!disposed && !input.disabled) input.focus();
      if (!disposed) then?.();
    }
    async function start() {
      if (state !== 'idle' || locked || input.disabled) return;
      clearWords();
      if (!voiceInputModel.canRecord(status)) await refresh();
      if (disposed) return;
      if (!voiceInputModel.canRecord(status)) {
        tell('Voice input needs OpenRouter. Connect it in Settings, Connections.', {stay: true, actions: [{label: 'Open Connections', run: openConnections}]});
        return;
      }
      if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') {
        tell(window.isSecureContext ? 'This browser cannot record audio.' : 'Voice input needs this page opened on this computer or over https.');
        return;
      }
      // Turning the button off while the microphone starts drops its focus, and Escape is only heard from inside the composer.
      const focused = document.activeElement === button;
      state = 'working'; paint();
      try { stream = await navigator.mediaDevices.getUserMedia({audio: true}); }
      catch (failure) { state = 'idle'; paint(); tell(voiceInputModel.microphoneProblem(failure)); return; }
      if (disposed) { release(); return; }
      const wanted = voiceInputModel.pickRecording(type => MediaRecorder.isTypeSupported(type));
      try { recorder = new MediaRecorder(stream, {audioBitsPerSecond: voiceInputModel.BITS_PER_SECOND, ...(wanted ? {mimeType: wanted} : {})}); }
      catch (failure) { release(); state = 'idle'; paint(); tell('This browser cannot record audio.'); return; }
      chunks = []; cancelled = false;
      const active = recorder;
      active.addEventListener('dataavailable', event => { if (event.data?.size) chunks.push(event.data); });
      active.addEventListener('stop', () => { void finish(active.mimeType || wanted || 'audio/webm'); });
      active.addEventListener('error', () => { cancelled = true; tell('The recording stopped unexpectedly.'); });
      active.start();
      startWave();
      timer = setTimeout(() => stop(), voiceInputModel.MAX_SECONDS * 1000);
      state = 'recording'; paint();
      if (focused && document.activeElement === document.body) button.focus({preventScroll: true});
    }
    function stop(discard = false) {
      if (state !== 'recording' || !recorder) return;
      cancelled = discard;
      if (discard) after = null;
      clearTimeout(timer); timer = 0;
      if (recorder.state !== 'inactive') recorder.stop();
    }
    const toggle = () => { if (state === 'recording') stop(); else void start(); };
    // Send pressed while recording: stop, turn the words into text, then `send`. While the words are already being turned
    // into text, `send` waits for them. Otherwise (idle, or the microphone still starting) it runs at once.
    function sendWhenDone(send) {
      if (state === 'recording') { after = send; stop(); }
      else if (transcribing) after = send;
      else send();
    }
    const onClick = () => toggle();
    // Escape discards a recording in progress without touching the draft.
    const onKey = event => { if (event.key === 'Escape' && state === 'recording') { event.preventDefault(); event.stopPropagation(); stop(true); } };
    button.addEventListener('click', onClick);
    form.addEventListener('keydown', onKey);
    const controller = {
      paint, toggle,
      get input() { return input; },
      get usable() { return !disposed && !button.hidden && form.isConnected && form.getClientRects().length > 0; },
      get busy() { return state !== 'idle'; },
      // Whether the hotkey falls back to this one when nothing is being typed in (the chat does; the Focus notes do not).
      fallback: options.hotkeyFallback !== false,
    };
    controllers.add(controller);
    if (status) paint(); else void readStatus();
    return {
      button, wave, sendWhenDone,
      get busy() { return state === 'recording' || transcribing; },
      // The composer's own lock (no session to send to, a send in flight) also locks the microphone.
      setLocked(value, why = '') { locked = !!value; lockedWhy = locked ? String(why || '') : ''; paint(); },
      dispose() {
        clearWords(); disposed = true; controllers.delete(controller); after = null;
        stop(true); release();
        button.removeEventListener('click', onClick); form.removeEventListener('keydown', onKey);
        button.remove(); wave.remove();
      },
    };
  }

  // The field the hotkey acts on: one that is recording, else the one being typed in, else the last chat on screen.
  function target() {
    const usable = [...controllers].filter(c => c.usable);
    return usable.find(c => c.busy) || usable.find(c => c.input === document.activeElement) || usable.filter(c => c.fallback).at(-1) || null;
  }
  if (typeof document !== 'undefined') {
    document.addEventListener('keydown', event => {
      if (!voiceInputModel.isHotkey(event)) return;
      // An open dialog is not a place to dictate into a composer behind it.
      if (event.target instanceof Element && event.target.closest('[role="dialog"]')) return;
      const controller = target();
      if (!controller) return;
      event.preventDefault(); event.stopImmediatePropagation();
      if (!controller.busy && document.activeElement !== controller.input && !controller.input.disabled) controller.input.focus();
      controller.toggle();
    }, true);
    // Connecting or removing OpenRouter in Settings changes whether the button is shown, and so does a sign-in that finishes
    // on the way back to this page (js/extension-cards.js announces it).
    document.addEventListener('connectors-painted', () => { void refresh(); });
    document.addEventListener('extension-sign-in-finished', () => { void refresh(); });
  }
  return {attach, refresh};
})();

