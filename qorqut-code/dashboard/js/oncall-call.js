// On-call's live call in the browser, without any screen (js/oncall.js draws it). `onCallCall` is one per page: the call
// belongs to the page, not to a pane. It holds the microphone, finds where the owner starts and stops speaking (Silero,
// @ricky0123/vad-web, all of it served from our own origin), turns each utterance into text, sends it, and speaks On-call's
// words sentence by sentence as they are written. It also holds the page's only `/events` stream. The routes are in
// app/qorqut/oncall/HTTP.md. No audio leaves the browser outside a call, or before the owner speaks in one.
const onCallCall = (() => {
  const ROUTE = '/root/oncall';
  const VENDOR = '/js/vendor';
  // The pure rules, the playback and voice detection, in the order they are needed. Loaded when the first call starts.
  const LIBRARIES = ['/js/oncall-call-model.js', '/js/oncall-call-speaker.js', `${VENDOR}/vad/bundle.min.js`];
  // What detection fetches by itself when it starts: 14 MB, all but a little of it these.
  const DETECTION = [`${VENDOR}/vad/vad.worklet.bundle.min.js`, `${VENDOR}/vad/silero_vad_v5.onnx`,
    `${VENDOR}/ort/ort-wasm-simd-threaded.mjs`, `${VENDOR}/ort/ort-wasm-simd-threaded.wasm`];
  // Silence inside an utterance: after the first of these, what was said so far is sent to be transcribed; the second ends
  // it, when that text ends a sentence; the third ends it whatever was said.
  const PAUSE_MS = 300;
  const FINISHED_END_MS = 450;
  const END_MS = 900;
  // One short word counts.
  const EAR = {redemptionMs: END_MS, preSpeechPadMs: 320, minSpeechMs: 200, submitUserSpeechOnPause: false};
  const QUIET_ROOM = {positiveSpeechThreshold: 0.5, negativeSpeechThreshold: 0.35};
  // While On-call is heard from the speaker, only something clearly a voice starts an utterance.
  const WHILE_SPEAKING = {positiveSpeechThreshold: 0.8, negativeSpeechThreshold: 0.6};
  const TRANSCRIPTION_LIMIT_MS = 20000;
  const HOLD_EVERY_MS = 10000;          // the server lets a hold lapse 30 s after the last one
  const HOLD_AFTER_MS = 1500;
  const HOLD_ASKED_MS = 8000;           // after a question: no note comes between it and its answer
  const LOST_MS = 20000;                // the server ends a call whose page it has not seen for this long
  const ALIVE_MS = 5000;                // how often the page says it is there
  const UNHEARD_MS = 120000;            // how long a timer says so while detection has not given a frame yet
  const FRAME_MS = 32;                  // one frame of the microphone's audio
  // Sent in place of words whose transcription failed: On-call says it did not get them, and a waiting "yes" decides nothing.
  const NOT_UNDERSTOOD = '(I said something that could not be turned into text.)';
  const TOLD_FAILURES = 3;              // how many failures in a row of the voice, or of transcription, are gone on with

  let call = null;                      // everything one call holds; null when this tab has none
  let problem = '';
  let untilStopped = false;             // `problem` tells about an On-call that is on in text, so goes when that stops
  let published = '';
  const subscribers = new Set();
  const listeners = new Set();
  const loaded = new Map();

  // ----- state ---------------------------------------------------------------------------------------------------

  function snapshot() {
    const c = call;
    const phase = !c ? 'off' : c.ending ? 'ending' : c.connecting ? 'connecting' : onCallCallModel.phase({on: true,
      hearing: c.hearing, speaking: c.speaker.speaking() && !c.speaker.paused,
      thinking: c.utterances.length > 0 || c.sending > 0 || c.working || c.speaker.busy()});
    return {phase, here: !!c, muted: !!c?.muted, startedAt: c?.startedAt ?? null, level: c && !c.muted ? c.level : 0,
      voice: !!c?.speaker?.busy(), problem};      // voice: it speaks, or has sentences waiting
  }
  function publish() {
    const next = snapshot(), seen = JSON.stringify(next);
    if (seen === published) return;
    published = seen;
    for (const fn of [...subscribers]) { try { fn({...next}); } catch (error) { console.error(error); } }
  }

  function loadScript(src) {
    if (!loaded.has(src)) {
      loaded.set(src, new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = src;
        script.onload = () => resolve();
        script.onerror = () => { loaded.delete(src); script.remove(); reject(new Error(`Could not load ${src}`)); };
        document.head.append(script);
      }));
    }
    return loaded.get(src);
  }
  async function loadLibraries() {
    for (const src of LIBRARIES) await loadScript(src);
    // Rewrites words the voice says wrong; the call works without it.
    if (typeof onCallSpoken !== 'function') await loadScript('/js/oncall-spoken.js').catch(() => {});
  }

  // The pane is open: fetch what a call needs into the browser's cache, so that the first one does not wait for it.
  let prefetched = false;
  function prefetch() {
    if (prefetched || !navigator.mediaDevices?.getUserMedia) return;
    prefetched = true;
    for (const src of [...LIBRARIES, ...DETECTION]) {
      void fetch(src, {priority: 'low'}).then(response => response.arrayBuffer()).catch(() => {});
    }
  }

  // ----- the one event stream --------------------------------------------------------------------------------------

  let source = null, sourceUrl = '', retryTimer = null, retryDelay = 1000;

  // Open while there is a listener or a call; a call's stream names its session, which is how the server knows the page
  // is still there.
  function follow() {
    const url = call?.session && !call.dead ? `${ROUTE}/events?call=${encodeURIComponent(call.session)}`
      : listeners.size ? `${ROUTE}/events` : '';
    if (url === sourceUrl) return;
    source?.close();
    clearTimeout(retryTimer);
    source = null;
    sourceUrl = url;
    retryDelay = 1000;
    if (url) connect();
  }
  function emit(type, data) {
    for (const fn of [...listeners]) { try { fn(type, data); } catch (error) { console.error(error); } }
  }
  function connect() {
    const stream = new EventSource(evUrl(sourceUrl));
    source = stream;
    const on = (type, handle) => stream.addEventListener(type, event => {
      if (stream !== source) return;
      let data;
      try { data = JSON.parse(event.data); } catch (_) { return; }
      if (call && !call.dead) handle(call, data);
      else if (type === 'changed' && data.active === false && untilStopped) { problem = ''; untilStopped = false; publish(); }
      emit(type, data);
    });
    stream.addEventListener('open', () => {
      if (stream !== source) return;
      retryDelay = 1000;
      if (call) { clearTimeout(call.lostTimer); call.lostTimer = null; }
      emit('open');
    });
    on('changed', changed);
    on('words', words);
    stream.onerror = () => {
      if (stream !== source) return;
      const c = call;
      if (c?.session) c.ledger?.missed();
      if (c && !c.dead && !c.lostTimer) {
        c.lostTimer = setTimeout(() => end(c, 'The connection to Qorqbot was lost, so the call ended.'), LOST_MS);
      }
      emit('error');
      // The browser retries a dropped stream itself; a closed one needs a fresh connection.
      if (stream !== source || stream.readyState !== EventSource.CLOSED) return;
      source = null;
      retryTimer = setTimeout(connect, retryDelay);
      retryDelay = Math.min(retryDelay * 2, call ? 2000 : 15000);
    };
  }

  // ----- letting go --------------------------------------------------------------------------------------------------

  // Everything the call holds in this tab: microphone, sound, timers, requests. A call that ends otherwise than by the
  // owner's own hang-up says so with a falling tone, which needs no voice.
  function release(c, byOwner = false) {
    if (c.dead) return;
    c.dead = true;
    c.abort.abort();
    clearTimeout(c.lostTimer);
    clearTimeout(c.releaseTimer);
    clearInterval(c.holdTimer);
    clearInterval(c.aliveTimer);
    c.speaker?.close();
    c.vad?.destroy().catch(() => {});
    c.stream?.getTracks().forEach(track => track.stop());
    c.capture?.close().catch(() => {});
    if (byOwner) c.playback?.close().catch(() => {});
    else farewell(c.playback);
  }
  function farewell(context) {
    if (!context) return;
    context.resume().catch(() => {});       // suspended if the owner was speaking
    tone(context, 520, 260);
    setTimeout(() => context.close().catch(() => {}), 600);
  }
  function forget(c) {
    release(c);
    if (call === c) call = null;
    follow();
    publish();
  }
  // The call is over without the owner having hung up here.
  function end(c, reason = '') {
    if (c.dead || call !== c) return;
    problem = reason;
    forget(c);
  }

  // ----- starting ------------------------------------------------------------------------------------------------------

  function start({model} = {}) {
    if (call) return call.started;
    problem = '';
    untilStopped = false;
    const c = call = {connecting: true, ending: false, cancelled: false, dead: false, requested: false, session: null,
      startedAt: null, muted: false, dictating: false, level: 0, levelAt: 0, hearing: false, current: null, utterances: [],
      draining: false, sending: 0, working: false, epoch: 0, replies: new Map(), turn: null, lastVoiceAt: 0, soundFrom: null,
      quiet: 0,
      aliveAt: -Infinity, aliveTimer: null, held: false, speaking: false, holdAfter: HOLD_AFTER_MS, holdTimer: null,
      releaseTimer: null,
      holdChain: Promise.resolve(), ear: Promise.resolve(), strict: false,
      voiceFailures: 0, voiceProblem: '', voiceLost: false, failedReply: null, untranscribed: 0,
      ledger: null, live: null, abort: new AbortController()};
    // What a browser allows only from a click happens here, before anything is waited for.
    let microphone = null, why = '';
    if (!navigator.mediaDevices?.getUserMedia) {
      why = window.isSecureContext ? 'This browser cannot use the microphone.'
        : 'The call needs this page opened on this computer or over https.';
    } else {
      try {
        c.capture = new AudioContext();
        c.playback = new AudioContext({sampleRate: 24000});
        c.capture.resume().catch(() => {});
        c.playback.resume().catch(() => {});
        microphone = openMicrophone();
      } catch (_) { why = 'This browser cannot play or record sound.'; }
    }
    publish();
    c.started = run(c, model, microphone, why);
    return c.started;
  }

  async function run(c, model, microphone, why) {
    try {
      if (microphone) {
        const libraries = loadLibraries().then(() => '', () => 'What the page needs to listen could not be loaded.');
        const ready = api('/root/connectors')
          .then(result => voiceInputModel.canRecord(voiceInputModel.statusOf(coreData(result).connectors)))
          .catch(() => false);
        let stream = null;
        try { stream = await microphone; }
        catch (error) { why = voiceInputModel.microphoneProblem(error); }
        if (c.dead) { stream?.getTracks().forEach(track => track.stop()); return; }
        if (stream) takeMicrophone(c, stream);
        if (!why && !await ready) {
          why = 'The call needs OpenRouter to turn your words into text. Connect it in Settings, Connections.';
        }
        if (!why) why = await libraries;
      }
      if (c.cancelled) return;
      if (why) return await textOnly(c, model, why);
      // The call listens as soon as detection is there; the server takes several seconds to start it, and what is said
      // meanwhile is sent when it has. So what hears and answers exists from here.
      c.ledger = onCallCallModel.replyLedger();
      c.speaker = onCallSpeaker.create({context: c.playback,
        request: (text, signal) => speech(c, text, signal),
        onSound: delay => heard(c, delay),
        onChange: () => { tune(c); hold(c); publish(); },
        onSpoke: key => spoke(c, key),
        onError: (error, key) => cannotSpeak(c, error, key)});
      const detection = openEar(c).then(() => '', error => {
        console.error(error);
        return 'Speech detection could not be started.';
      });
      const started = startCall(c, model);
      c.live = started.catch(() => false);
      // A start that fails is told at once, however long detection still takes.
      why = await Promise.race([detection, started.then(() => detection)]);
      if (c.dead) return;                  // hung up, or ended elsewhere, while it loaded
      if (why) {
        await started;
        if (c.dead) return;
        return await textOnly(c, model, why);
      }
      c.connecting = false;
      c.startedAt = Date.now();
      tone(c.playback);
      publish();
      await started;
    } catch (error) {
      if (c.cancelled) return;
      const unsent = c.current || c.utterances.length;
      forget(c);
      if (unsent) { problem = 'On-call could not be started, so what you said was not sent.'; publish(); }
      throw error;
    }
  }
  // True once the call is on at the server. The page says it is there with its audio frames from then on, and until the
  // first of them by a timer.
  async function startCall(c, model) {
    c.requested = true;
    const data = coreData(await post(`${ROUTE}/start`, {...(model ? {model} : {}), call: true}));
    // Hung up while the start was out: it must not outlive that.
    if (c.cancelled) { if (!call) await stopSession().catch(() => {}); return false; }
    c.session = data.session.id;
    c.working = data.working === true;
    if (!c.dead) aliveUntilHeard(c);
    follow();
    settle(c);
    return true;
  }

  const openMicrophone = () => navigator.mediaDevices.getUserMedia(
    {audio: {channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true}});
  function takeMicrophone(c, stream) {
    c.stream = stream;
    stream.getAudioTracks().forEach(track => {
      track.enabled = !deaf(c);           // muted while the browser was still asking, or before the microphone changed
      track.addEventListener('ended', () => void microphoneGone(c, stream));
    });
  }
  // Unplugged or switched off: the frames would go on as silence, and the call would look alive and be deaf.
  async function microphoneGone(c, lost) {
    if (c.dead || c.stream !== lost) return;
    try {
      const stream = await openMicrophone();
      if (c.dead) { stream.getTracks().forEach(track => track.stop()); return; }
      takeMicrophone(c, stream);
      // Detection lets the old one go, with whatever it was hearing, and listens to the new one.
      abandon(c.current);
      c.current = null; c.hearing = false;
      const ear = c.vad;
      if (ear) c.ear = c.ear.then(() => ear.pause()).then(() => ear.start()).catch(error => console.error(error));
      if (c.speaker) settle(c);
    } catch (_) {
      if (c.dead || call !== c) return;
      release(c);                          // not the owner's hang-up: it is heard to end
      void hangUp().catch(() => {});
      problem = 'The microphone was disconnected, so the call ended.';
      publish();
    }
  }

  // No microphone to talk into: On-call starts as a chat and says why.
  async function textOnly(c, model, why) {
    release(c);
    follow();
    problem = why;
    c.requested = true;
    // The call was on already: a session for text takes its place.
    if (c.session) coreData(await stopSession());
    if (c.cancelled) return;
    coreData(await post(`${ROUTE}/start`, {...(model ? {model} : {}), call: false}));
    if (c.cancelled) { if (!call) await stopSession().catch(() => {}); return; }
    problem = `${why} On-call is on in text.`;
    untilStopped = true;
    forget(c);
  }

  async function openEar(c) {
    const ear = await window.vad.MicVAD.new({
      ...EAR, ...QUIET_ROOM, model: 'v5',
      baseAssetPath: `${VENDOR}/vad/`, onnxWASMBasePath: `${VENDOR}/ort/`,
      // One thread: the page is not cross-origin isolated.
      ortConfig: ort => { ort.env.logLevel = 'error'; ort.env.wasm.numThreads = 1; },
      audioContext: c.capture,
      // Pausing is muting: the microphone stays this call's until it ends.
      getStream: async () => c.stream, pauseStream: async () => {}, resumeStream: async () => c.stream,
      onFrameProcessed: (probabilities, frame) => listen(c, probabilities, frame),
      onSpeechStart: () => speechStart(c),
      onVADMisfire: () => noise(c),
      onSpeechEnd: audio => speechEnd(c, audio),
    });
    if (c.dead) { await ear.destroy(); return; }
    c.vad = ear;
  }

  // A short soft sound: level for "you can talk", falling from `pitch` to `to` for the end of a call.
  function tone(context, pitch = 660, to = pitch, after = 0) {
    const oscillator = context.createOscillator(), gain = context.createGain(), at = context.currentTime + after;
    oscillator.frequency.value = pitch;
    if (to !== pitch) {
      oscillator.frequency.setValueAtTime(pitch, at);
      oscillator.frequency.linearRampToValueAtTime(to, at + 0.18);
    }
    gain.gain.setValueAtTime(0, at);
    gain.gain.linearRampToValueAtTime(0.08, at + 0.02);
    gain.gain.linearRampToValueAtTime(0, at + 0.18);
    oscillator.connect(gain);
    gain.connect(context.destination);
    oscillator.start(at);
    oscillator.stop(at + 0.2);
  }
  // Two short level ones: something stopped working and the call goes on. While playback is paused they wait for it.
  function warn(context) {
    tone(context, 440);
    tone(context, 440, 440, 0.25);
  }

  // ----- hearing ---------------------------------------------------------------------------------------------------

  // A dictation in a composer (js/voice-input.js) is not said to the call: while one records, the call hears nothing.
  const dictating = () => !!document.querySelector?.('.gchat-mic[data-state="recording"]');
  const deaf = c => c.muted || c.dictating;
  // Closes or opens the ear. Closing gives up the utterance in hand; detection goes on, on silence, whose frames are the
  // sign of life.
  function gate(c) {
    c.stream?.getAudioTracks().forEach(track => { track.enabled = !deaf(c); });
    if (deaf(c)) {
      abandon(c.current);
      c.current = null; c.hearing = false; c.level = 0; c.soundFrom = null;
      const ear = c.vad;
      if (ear) c.ear = c.ear.then(() => ear.pause()).then(() => ear.start()).catch(() => {});
    }
    if (c.speaker) settle(c);
    else publish();
  }

  // Every frame of the microphone, muted too (silence then). It drives the sign of life: a browser slows the timers of a
  // hidden tab, not its audio.
  function listen(c, probabilities, frame) {
    if (c.dead) return;
    clearInterval(c.aliveTimer);
    alive(c);
    const recording = dictating();
    if (recording !== c.dictating) { c.dictating = recording; gate(c); }
    if (deaf(c)) return;
    const now = performance.now();
    if (probabilities.isSpeech >= QUIET_ROOM.negativeSpeechThreshold) {
      c.lastVoiceAt = now;
      c.soundFrom ??= now - FRAME_MS;
      c.quiet = 0;
    } else if (++c.quiet > 3) c.soundFrom = null;
    if (c.speaker) tune(c);              // the strictness after a reply ends by time
    if (c.current) pausing(c, probabilities.isSpeech);
    if (now - c.levelAt < 100) return;
    c.levelAt = now;
    c.level = Math.round(onCallCallModel.level(frame) * 100) / 100;
    publish();
  }
  // The owner pauses: transcribing does not wait for the whole silence, and a finished sentence ends sooner.
  function pausing(c, probability) {
    const utterance = c.current, processor = c.vad?.frameProcessor;
    if (!processor) return;
    switch (utterance.pauses.frame(probability, processor.options, FRAME_MS, utterance.early?.text)) {
      case 'take': {
        // Noise so far is not sent.
        if (processor.audioBuffer.filter(part => part.isSpeech).length < processor.minSpeechFrames) {
          utterance.pauses.untaken();
          break;
        }
        const one = new AbortController(), early = utterance.early = {text: '', stop: () => one.abort()};
        early.result = transcribe(c, processor.audioBuffer.map(part => part.frame), one.signal);
        early.result.then(result => { early.text = result.text; }, () => {});
        break;
      }
      case 'drop': abandon(utterance); break;
      // What the detector does itself after `END_MS`, now.
      case 'end': processor.endSegment(c.vad.handleFrameProcessorEvent); break;
    }
  }
  function abandon(utterance) {
    utterance?.early?.stop();
    if (utterance) utterance.early = null;
  }
  // Detection may still be loading long after the start has answered, and the server ends a call whose page it does not see.
  function aliveUntilHeard(c) {
    const until = performance.now() + UNHEARD_MS;
    alive(c);
    c.aliveTimer = setInterval(() => {
      if (performance.now() < until) alive(c);
      else clearInterval(c.aliveTimer);
    }, 1000);                           // `alive` itself keeps to `ALIVE_MS`
  }
  function alive(c) {
    const now = performance.now();
    if (!c.session || now - c.aliveAt < ALIVE_MS) return;
    c.aliveAt = now;
    post(`${ROUTE}/alive`, {session: c.session}, {signal: c.abort.signal}).then(coreData)
      .catch(error => { if (error.code === 'session_closed') end(c); });
  }
  // Detection is stricter only while On-call can actually be heard.
  function tune(c) {
    if (!c.vad || c.dead) return;
    const strict = !c.speaker.paused && (c.speaker.speaking() || !!c.speaker.tail());
    if (strict === c.strict) return;
    c.strict = strict;
    c.vad.setOptions(strict ? WHILE_SPEAKING : QUIET_ROOM);
  }
  // Whether the owner began this utterance before every reply written by now had been played to its end: they talked over
  // one, or it was waiting, being made, or written after they began, or the answer to what they said before is on its way.
  function unheard(c, utterance) {
    const answering = !utterance.unstarted && (utterance.busy || utterance.ahead.some(earlier => earlier.sent));
    return utterance.over || answering || c.ledger.unheard(utterance.began);
  }
  // Playback goes on once the owner is silent and nothing still to be judged would drop it.
  function settle(c) {
    if (c.dead) return;
    if (!c.hearing && !c.utterances.some(utterance => unheard(c, utterance))) c.speaker.resume();
    tune(c);
    hold(c);
    publish();
  }
  // What an utterance holds, as things stood when it began.
  function begun(c) {
    const speaker = c.speaker, over = speaker.speaking();
    const played = over ? speaker.played() : c.ledger.partly().map(text => ({text, fraction: 1}));
    return {over, unstarted: !c.session, epoch: c.epoch, began: performance.now(), busy: c.working, ahead: [...c.utterances],
      sent: false,
      cut_ms: null, heard: onCallCallModel.lastHeard(played), spoken: over ? speaker.spoken() : [],
      tail: over ? null : speaker.tail(), early: null,
      pauses: onCallCallModel.pauses({take: PAUSE_MS, finished: FINISHED_END_MS})};
  }
  function speechStart(c) {
    if (c.dead || deaf(c) || c.connecting) return;
    const speaker = c.speaker, wasPaused = speaker.paused, from = c.soundFrom ?? performance.now();
    const utterance = c.current = begun(c);
    c.hearing = true;
    // Whatever it is, nothing is said over the owner.
    speaker.pause().then(() => {
      if (utterance.over && !wasPaused) utterance.cut_ms = Math.round(performance.now() - from);
    });
    settle(c);
  }
  // Too short to be speech.
  function noise(c) {
    if (c.dead || c.connecting) return;
    abandon(c.current);
    c.current = null;
    c.hearing = false;
    settle(c);
  }
  function speechEnd(c, audio) {
    if (c.dead || deaf(c) || c.connecting) return;
    const utterance = c.current || begun(c);
    c.current = null;
    c.hearing = false;
    const sentAt = performance.now();
    utterance.endedAt = c.lastVoiceAt || sentAt;
    // What was taken at the last pause holds all that was said; if that failed, the whole is transcribed again.
    const whole = () => transcribe(c, [audio]);
    utterance.text = (utterance.early ? utterance.early.result.catch(whole) : whole()).then(({text, ms}) => {
      utterance.transcribed_ms = ms;
      problem = c.voiceProblem;
      return text;
    }, error => {
      if (!c.dead) problem = error.serverMessage || 'Your words could not be turned into text. Say them again.';
      utterance.failed = true;
      utterance.heard = '';
      return NOT_UNDERSTOOD;
    });
    c.utterances.push(utterance);
    settle(c);
    void drain(c);
  }
  // `frames` of 16 kHz samples as text, and how long that took. Nothing is transcribed after the call.
  async function transcribe(c, frames, signal) {
    if (c.dead) throw new Error('The call is over.');
    const samples = new Float32Array(frames.reduce((sum, frame) => sum + frame.length, 0));
    frames.reduce((at, frame) => { samples.set(frame, at); return at + frame.length; }, 0);
    const wav = new Blob([window.vad.utils.encodeWAV(samples, 1, 16000, 1, 16)], {type: 'audio/wav'});
    const one = new AbortController(), stop = () => one.abort(), sentAt = performance.now();
    const timer = setTimeout(stop, TRANSCRIPTION_LIMIT_MS);
    const ends = [c.abort.signal, signal].filter(Boolean);
    ends.forEach(end => end.addEventListener('abort', stop));
    try {
      const data = coreData(await api('/root/extensions/openrouter/transcribe',
        {method: 'POST', headers: {'Content-Type': 'audio/wav'}, body: wav, signal: one.signal}));
      return {text: String(data.text || '').trim(), ms: Math.round(performance.now() - sentAt)};
    } finally {
      clearTimeout(timer);
      ends.forEach(end => end.removeEventListener('abort', stop));
    }
  }
  // Utterances are acted on in the order they were spoken, however long each takes to become text.
  async function drain(c) {
    if (c.draining) return;
    c.draining = true;
    try {
      while (!c.dead && c.utterances.length) {
        const utterance = c.utterances[0];
        try {
          const text = await utterance.text;
          if (!c.dead) await take(c, utterance, text);
        } catch (error) {
          console.error(error);
        } finally {
          c.utterances.shift();
          if (!c.dead) settle(c);
        }
      }
    } finally { c.draining = false; }
  }
  async function take(c, utterance, text) {
    // Transcription that keeps failing: On-call is told of three in a row. The ones after are only shown, with a sound the
    // first time, and cut nothing off.
    c.untranscribed = utterance.failed ? c.untranscribed + 1 : 0;
    if (c.untranscribed > TOLD_FAILURES) {
      if (c.untranscribed === TOLD_FAILURES + 1) warn(c.playback);
      return;
    }
    // Nothing in it, or On-call's own voice: playback goes on where it paused.
    if (!text || (!utterance.failed && utterance.over && onCallCallModel.isEcho(text, utterance.spoken))) return;
    // Just after the sound stopped, the end of the last sentence can still come back. Words that repeat the end of a
    // statement are dropped as that. A question is often answered in its own last words ("now or later?" "Later."), so
    // those are sent, as not having heard it: they arrive and decide nothing by themselves.
    if (!utterance.failed && utterance.tail && onCallCallModel.isTail(text, utterance.tail)) {
      if (!onCallCallModel.isQuestion(utterance.tail[0])) return;
      utterance.doubtful = true;
      utterance.heard ||= onCallCallModel.lastHeard([{text: utterance.tail[0], fraction: 1}]);
    }
    // Said while the call was still being started: it is sent, in order, once that is done.
    if (!c.session && (!await c.live || c.dead)) return;
    // The first utterance over a reply stops it; one that follows finds it stopped already.
    if (utterance.over && utterance.epoch === c.epoch) {
      hush(c);
      try { coreData(await post(`${ROUTE}/interrupt`, {spare_acts: true}, {signal: c.abort.signal})); }
      catch (_) { /* The words below still reach On-call, in the running turn. */ }
      if (c.dead) return;
      hush(c);
    }
    await send(c, utterance, text);
  }
  // What is being said, and the rest of those replies, is not said.
  function drop(c) {
    for (const reply of c.replies.values()) reply.muted = true;
    c.speaker.drop();
  }
  // As `drop`, and whatever was begun over it finds it stopped already.
  function hush(c) {
    c.epoch += 1;
    drop(c);
  }
  async function send(c, utterance, text) {
    report(c);
    c.turn = {endedAt: utterance.endedAt, transcribed_ms: utterance.transcribed_ms, words_ms: null, sound_ms: null,
      cut_ms: utterance.cut_ms, before: new Set(c.replies.keys()), key: null};
    // `heard` says the owner had not heard what was written: such a message never answers a signoff's read-back.
    let told = null;
    if (unheard(c, utterance)) {
      told = c.ledger.pending(performance.now());
      // Spoken into silence while On-call works, it joins the running turn: the reply is dropped, the work is not stopped.
      if (!utterance.over) drop(c);
    }
    utterance.sent = true;
    answered(c);
    const marked = told || utterance.doubtful || utterance.failed;
    const body = {text, idempotency_key: newRequestId(), ...(marked ? {heard: utterance.heard} : {}),
      ...(utterance.failed ? {unclear: true} : {})};
    c.sending += 1;
    try { await deliver(c, body, told); }
    finally { c.sending -= 1; }
  }
  async function deliver(c, body, told) {
    publish();
    for (let attempt = 0; !c.dead; attempt++) {
      try {
        c.working = coreData(await post(`${ROUTE}/messages`, body, {signal: c.abort.signal})).working === true;
        told?.();
        break;
      } catch (error) {
        if (c.dead) break;
        if (error.code === 'session_closed') { end(c); break; }
        // The same key never makes a second message, so an answer that was lost may be asked for again.
        if (!attempt && ['network_unavailable', 'invalid_response'].includes(error.code)) {
          await new Promise(resolve => setTimeout(resolve, 500));
          continue;
        }
        problem = `Your words did not reach On-call. ${error.serverMessage || 'Say them again.'}`;
        break;
      }
    }
  }

  // ----- speaking ----------------------------------------------------------------------------------------------------

  function changed(c, data) {
    // What a stream said before this call had its session is not about this call.
    if (!c.session) return;
    c.working = data.working === true;
    // Ended elsewhere: hung up in another tab, or by the server.
    if (data.active === false) end(c, c.connecting ? 'The call ended before it was ready. Call again.' : '');
    else publish();
  }
  function words(c, data) {
    if (!c.speaker) return;
    const key = String(data.key);
    let reply = c.replies.get(key);
    if (!reply) { reply = {offset: 0, muted: false}; c.replies.set(key, reply); }
    const turn = c.turn;
    if (turn && turn.words_ms === null && !turn.before.has(key)) {
      turn.words_ms = Math.round(performance.now() - turn.endedAt);
      turn.key = key;
    }
    const text = String(data.text || ''), done = data.done === true;
    let said = [];
    if (!reply.muted) {
      const {pieces, next} = onCallCallModel.cut(text, reply.offset, done);
      reply.offset = next;
      if (!c.voiceLost) said = pieces.flatMap(piece => onCallCallModel.sentences(piece, spell));
      else if (done && turn?.key === key) report(c);
    }
    c.ledger.written(key, {text, done, sentences: said.length, muted: reply.muted}, performance.now());
    for (const sentence of said) {
      c.speaker.say({...sentence, of: key}, () => {
        c.holdAfter = onCallCallModel.isQuestion(sentence.text) ? HOLD_ASKED_MS : HOLD_AFTER_MS;
        c.ledger.played(key, sentence.text, performance.now());
      });
    }
  }
  // A rewrite that fails leaves the sentence as written.
  function spell(text) {
    try { return typeof onCallSpoken === 'function' ? onCallSpoken(text) : text; }
    catch (error) { console.error(error); return text; }
  }
  async function speech(c, text, signal) {
    const response = await fetch(`/api${ROUTE}/speech`,
      {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({session: c.session, text}), signal});
    if (response.ok && String(response.headers.get('Content-Type')).startsWith('audio/pcm')) return response;
    coreData(await response.json());
    throw new Error('No sound was answered.');
  }
  function cannotSpeak(c, error, key) {
    if (c.dead || c.voiceLost) return;
    if (error.code === 'session_closed') { end(c); return; }
    // The first sentence that fails is told on screen. One or two can fail and the voice go on; what was not spoken stays
    // unheard. After three in a row the call is text only.
    problem = c.voiceProblem = `On-call cannot speak and answers in text. ${error.serverMessage || ''}`.trim();
    c.failedReply = key;
    c.voiceFailures += 1;
    if (c.voiceFailures >= TOLD_FAILURES) {
      c.voiceLost = true;
      c.ledger.unspeakable();
      c.speaker.drop();
      warn(c.playback);
      if (c.turn && c.turn.words_ms !== null) report(c);    // no sound is coming to be timed
    }
    publish();
  }
  // The voice made a sentence, so the count starts over. The line about one that failed stays with its reply and goes
  // when the voice speaks a later one.
  function spoke(c, key) {
    c.voiceFailures = 0;
    if (c.voiceLost || !c.voiceProblem || key === c.failedReply) return;
    if (problem === c.voiceProblem) problem = '';
    c.voiceProblem = '';
    publish();
  }
  // The first sound of the answer to the last thing said.
  function heard(c, delay) {
    const turn = c.turn;
    if (!turn || turn.words_ms === null) return;
    turn.sound_ms = Math.round(performance.now() + delay - turn.endedAt);
    report(c);
  }
  // One line of times for a turn: transcription's own delay, then from the end of speech to the first words and to the
  // first sound, and from hearing the owner talk over a reply to silence.
  function report(c) {
    const turn = c.turn;
    if (!turn || c.dead) return;
    c.turn = null;
    const whole = value => Number.isFinite(value) ? Math.max(0, Math.round(value)) : null;
    void post(`${ROUTE}/times`, {transcribed_ms: whole(turn.transcribed_ms), words_ms: whole(turn.words_ms),
      sound_ms: whole(turn.sound_ms), cut_ms: whole(turn.cut_ms)}, {signal: c.abort.signal}).catch(() => {});
  }

  // What the server waits for. `held`: notes are spoken, never over the owner, so it starts no turn for them while the
  // owner speaks or a reply is playing, and for a moment after. `speaking`: from the start of an utterance until its
  // message has been sent or it was dropped, nothing is decided, because "Yes." may be followed by "but change the date".
  function hold(c) {
    if (c.dead || !c.session) return;
    const speaking = c.hearing || c.utterances.length > 0;
    if (speaking || c.speaker.busy()) {
      clearTimeout(c.releaseTimer);
      c.releaseTimer = null;
      if (c.held && speaking === c.speaking) return;
      c.held = true;
      c.speaking = speaking;
      c.holdTimer ??= setInterval(() => tellHold(c), HOLD_EVERY_MS);
      tellHold(c);
    } else if (c.held) {
      if (c.speaking) {
        c.speaking = false;
        tellHold(c);
      }
      c.releaseTimer ??= setTimeout(() => {
        c.held = false;
        c.releaseTimer = null;
        clearInterval(c.holdTimer);
        c.holdTimer = null;
        tellHold(c);
      }, c.holdAfter);
    }
  }
  // The owner answered a question: notes need not wait for that any longer.
  function answered(c) {
    if (c.holdAfter !== HOLD_ASKED_MS) return;
    c.holdAfter = 0;
    clearTimeout(c.releaseTimer);
    c.releaseTimer = null;
  }
  // One request after the other, so that the server hears the changes in their order.
  function tellHold(c) {
    const body = {held: c.held, speaking: c.speaking};
    c.holdChain = c.holdChain.then(() => c.dead ? null
      : post(`${ROUTE}/hold`, body, {signal: c.abort.signal}).catch(() => {}));
  }

  // ----- what the pane calls -------------------------------------------------------------------------------------------

  // Kept alive, so that closing the tab right after still delivers it.
  const stopSession = () => post(`${ROUTE}/stop`, {}, {keepalive: true});
  // Closing or reloading the tab ends its call at once; the server would otherwise notice only after 20 s.
  window.addEventListener('pagehide', () => {
    const c = call;
    if (!c || c.dead || !c.requested) return;
    c.cancelled = true;                   // a start still out is stopped when it answers
    void stopSession().catch(() => {});
    release(c, true);
    forget(c);
  });

  // Also ends a call of another tab, or a text session.
  function hangUp() {
    const c = call;
    if (!c) {
      problem = '';
      publish();
      return stopSession().then(result => { coreData(result); });
    }
    if (c.ending) return c.ended;
    c.ending = true;
    c.cancelled = true;
    problem = '';
    release(c, true);
    follow();
    publish();
    c.ended = (async () => {
      try { if (c.requested) coreData(await stopSession()); }
      finally { forget(c); }
    })();
    return c.ended;
  }
  function setMuted(value) {
    const c = call;
    if (!c || c.dead || c.muted === !!value) return;
    c.muted = !!value;
    gate(c);
  }
  // The pane sent a typed message, or its Stop was pressed (no text): stop speaking. An answer is spoken like any other.
  function said(text) {
    const c = call;
    if (!c || c.dead || !c.speaker) return;
    hush(c);
    // After a typed message the owner is at the screen, and what is dropped here does not mark their next spoken words.
    // After a Stop it was not heard, and they do.
    if (text) {
      c.ledger.pending(performance.now())();
      answered(c);
    }
    settle(c);
  }

  return {
    get state() { return snapshot(); },
    subscribe(fn) { subscribers.add(fn); return () => { subscribers.delete(fn); }; },
    events(fn) {
      listeners.add(fn);
      follow();
      prefetch();
      return () => { listeners.delete(fn); follow(); };
    },
    start, hangUp, setMuted, said,
  };
})();
