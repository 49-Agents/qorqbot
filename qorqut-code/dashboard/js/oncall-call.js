// The page's one On-call call, without a screen (oncall.js draws it). Routes: app/qorqut/oncall/HTTP.md.
// Audio is sent only for speech inside a call.
const onCallCall = (() => {
  const ROUTE = '/root/oncall', VENDOR = '/js/vendor';
  const LIBRARIES = ['/js/oncall-call-model.js', '/js/oncall-call-speaker.js', `${VENDOR}/vad/bundle.min.js`];
  const QUIET_ROOM = {positiveSpeechThreshold: 0.5, negativeSpeechThreshold: 0.35};
  const WHILE_SPEAKING = {positiveSpeechThreshold: 0.8, negativeSpeechThreshold: 0.6};
  // ms; the longer one follows a question, so no note comes between it and its answer.
  const HOLD_AFTER_MS = 1500, HOLD_ASKED_MS = 8000;

  // untilStopped: `problem` is about an On-call that is on in text.
  let call = null, problem = '', untilStopped = false, published = '';
  const subscribers = new Set(), listeners = new Set(), scripts = new Map();

  const each = (set, tell) => {
    for (const fn of [...set]) {
      try { tell(fn); } catch (error) { console.error(error); }
    }
  };
  const emit = (type, data) => each(listeners, fn => fn(type, data));
  function snapshot() {
    const c = call, muted = !!c?.muted;
    const phase = !c ? 'off' : c.ending ? 'ending' : c.connecting ? 'connecting' : onCallCallModel.phase({on: true,
      hearing: c.hearing, speaking: c.speaker.speaking() && !c.speaker.paused,
      thinking: c.utterances.length > 0 || c.sending > 0 || c.working || c.speaker.busy()});
    return {phase, here: !!c, muted, startedAt: c?.startedAt ?? null, level: c && !muted ? c.level : 0, voice: !!c?.speaker?.busy(), problem};
  }
  function publish() {
    const next = snapshot(), seen = JSON.stringify(next);
    if (seen === published) return;
    published = seen;
    each(subscribers, fn => fn({...next}));
  }

  function loadScript(src) {
    if (!scripts.has(src)) {
      scripts.set(src, new Promise((resolve, reject) => {
        const tag = document.createElement('script');
        tag.src = src;
        tag.onload = () => resolve();
        tag.onerror = () => {
          scripts.delete(src);
          tag.remove();
          reject(new Error(`Could not load ${src}`));
        };
        document.head.append(tag);
      }));
    }
    return scripts.get(src);
  }
  async function loadLibraries() {
    for (const src of LIBRARIES) await loadScript(src);
    if (typeof onCallSpoken !== 'function') await loadScript('/js/oncall-spoken.js').catch(() => {});
  }
  let prefetched = false;
  function prefetch() {
    if (prefetched || !navigator.mediaDevices?.getUserMedia) return;
    prefetched = true;
    for (const src of [...LIBRARIES, `${VENDOR}/vad/vad.worklet.bundle.min.js`, `${VENDOR}/vad/silero_vad_v5.onnx`,
      `${VENDOR}/ort/ort-wasm-simd-threaded.mjs`, `${VENDOR}/ort/ort-wasm-simd-threaded.wasm`]) {
      void fetch(src, {priority: 'low'}).then(response => response.arrayBuffer()).catch(() => {});
    }
  }

  let source = null, sourceUrl = '', retryTimer = null, retryDelay = 1000;
  // The session in the URL keeps the call alive on the server.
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
  function connect() {
    const stream = source = new EventSource(evUrl(sourceUrl));
    const on = (type, handle) => stream.addEventListener(type, event => { if (stream === source) handle(event); });
    const receive = (type, handle) => on(type, event => {
      let data;
      try { data = JSON.parse(event.data); } catch (_) { return; }
      if (call && !call.dead) handle(call, data);
      else if (type === 'changed' && data.active === false && untilStopped) {
        problem = '';
        untilStopped = false;
        publish();
      }
      emit(type, data);
    });
    on('open', () => {
      retryDelay = 1000;
      if (call) {
        clearTimeout(call.lostTimer);
        call.lostTimer = null;
      }
      emit('open');
    });
    receive('changed', changed);
    receive('words', words);
    stream.onerror = () => {
      if (stream !== source) return;
      const c = call;
      if (c?.session) c.ledger?.missed();
      if (c && !c.dead && !c.lostTimer) c.lostTimer = setTimeout(() => end(c, 'The connection to Qorqbot was lost, so the call ended.'), 20000);
      emit('error');
      if (stream !== source || stream.readyState !== EventSource.CLOSED) return;
      source = null;
      retryTimer = setTimeout(connect, retryDelay);
      retryDelay = Math.min(retryDelay * 2, call ? 2000 : 15000);
    };
  }

  const stopTracks = stream => stream?.getTracks().forEach(track => track.stop());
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
    stopTracks(c.stream);
    c.capture?.close().catch(() => {});
    const {playback} = c;
    if (byOwner) playback?.close().catch(() => {});
    else if (playback) {
      playback.resume().catch(() => {});
      tone(playback, 520, 260);
      setTimeout(() => playback.close().catch(() => {}), 600);
    }
  }
  function forget(c) {
    release(c);
    if (call === c) call = null;
    follow();
    publish();
  }
  function end(c, reason = '') {
    if (c.dead || call !== c) return;
    problem = reason;
    forget(c);
  }

  function start({model} = {}) {
    if (call) return call.started;
    problem = '';
    untilStopped = false;
    const c = call = {connecting: true, ending: false, cancelled: false, dead: false, requested: false, session: null,
      startedAt: null, muted: false, dictating: false, level: 0, levelAt: 0, hearing: false, current: null, utterances: [],
      draining: false, sending: 0, working: false, epoch: 0, replies: new Map(), turn: null, lastVoiceAt: 0, soundFrom: null,
      quiet: 0, aliveAt: -Infinity, aliveTimer: null, held: false, speaking: false, holdAfter: HOLD_AFTER_MS, holdTimer: null,
      releaseTimer: null, holdChain: Promise.resolve(), ear: Promise.resolve(), strict: false, voiceFailures: 0,
      voiceProblem: '', voiceLost: false, failedReply: null, untranscribed: 0, ledger: null, live: null, abort: new AbortController()};
    // Browsers allow audio and the microphone only straight from the click: open them before any await.
    let microphone = null, why = '';
    if (!navigator.mediaDevices?.getUserMedia) {
      why = window.isSecureContext ? 'This browser cannot use the microphone.' : 'The call needs this page opened on this computer or over https.';
    } else {
      try {
        c.capture = new AudioContext();
        c.playback = new AudioContext({sampleRate: 24000});
        for (const context of [c.capture, c.playback]) context.resume().catch(() => {});
        microphone = openMicrophone();
      } catch (_) { why = 'This browser cannot play or record sound.'; }
    }
    publish();
    return c.started = run(c, model, microphone, why);
  }
  async function run(c, model, microphone, why) {
    try {
      if (microphone) {
        const libraries = loadLibraries().then(() => '', () => 'What the page needs to listen could not be loaded.');
        const ready = openRouterStatus().then(voiceInputModel.canRecord).catch(() => false);
        let stream = null;
        try { stream = await microphone; }
        catch (error) { why = voiceInputModel.microphoneProblem(error); }
        if (c.dead) return stopTracks(stream);
        if (stream) takeMicrophone(c, stream);
        if (!why && !await ready) why = 'The call needs OpenRouter to turn your words into text. Connect it in Settings, Connections.';
        why ||= await libraries;
      }
      if (c.cancelled) return;
      if (why) return await textOnly(c, model, why);
      c.ledger = onCallCallModel.replyLedger();
      c.speaker = onCallSpeaker.create({context: c.playback,
        request: (text, signal) => speech(c, text, signal),
        onSound: delay => heard(c, delay),
        onChange: () => {
          tune(c);
          hold(c);
          publish();
        },
        onSpoke: key => spoke(c, key),
        onError: (error, key) => cannotSpeak(c, error, key)});
      const detection = openEar(c).then(() => '', error => {
        console.error(error);
        return 'Speech detection could not be started.';
      });
      const started = startCall(c, model);
      c.live = started.catch(() => false);
      why = await Promise.race([detection, started.then(() => detection)]);
      if (c.dead) return;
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
      if (unsent) {
        problem = 'On-call could not be started, so what you said was not sent.';
        publish();
      }
      throw error;
    }
  }
  // Kept alive, so closing the tab right after still delivers it.
  const stopSession = () => post(`${ROUTE}/stop`, {}, {keepalive: true});
  const startSession = async (model, live) => coreData(await post(`${ROUTE}/start`, {...(model ? {model} : {}), call: live}));
  const stopLateStart = async () => { if (!call) await stopSession().catch(() => {}); };
  async function startCall(c, model) {
    c.requested = true;
    const data = await startSession(model, true);
    if (c.cancelled) {
      await stopLateStart();
      return false;
    }
    c.session = data.session.id;
    c.working = data.working === true;
    if (!c.dead) aliveUntilHeard(c);
    follow();
    settle(c);
    return true;
  }
  async function textOnly(c, model, why) {
    release(c);
    follow();
    problem = why;
    c.requested = true;
    if (c.session) coreData(await stopSession());
    if (c.cancelled) return;
    await startSession(model, false);
    if (c.cancelled) return stopLateStart();
    problem = `${why} On-call is on in text.`;
    untilStopped = true;
    forget(c);
  }

  const openMicrophone = () => navigator.mediaDevices.getUserMedia(
    {audio: {channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true}});
  function takeMicrophone(c, stream) {
    c.stream = stream;
    stream.getAudioTracks().forEach(track => {
      track.enabled = !deaf(c);
      // An unplugged microphone would go on as silence, leaving a call that looks alive and is deaf.
      track.addEventListener('ended', () => void microphoneGone(c, stream));
    });
  }
  async function microphoneGone(c, lost) {
    if (c.dead || c.stream !== lost) return;
    try {
      const stream = await openMicrophone();
      if (c.dead) return stopTracks(stream);
      takeMicrophone(c, stream);
      dropCurrent(c);
      restartEar(c, error => console.error(error));
      if (c.speaker) settle(c);
    } catch (_) {
      if (c.dead || call !== c) return;
      release(c);
      void hangUp().catch(() => {});
      problem = 'The microphone was disconnected, so the call ended.';
      publish();
    }
  }
  async function openEar(c) {
    const ear = await window.vad.MicVAD.new({
      // ms of silence that ends an utterance; one short word counts.
      redemptionMs: 900, preSpeechPadMs: 320, minSpeechMs: 200, submitUserSpeechOnPause: false,
      ...QUIET_ROOM, model: 'v5', baseAssetPath: `${VENDOR}/vad/`, onnxWASMBasePath: `${VENDOR}/ort/`,
      // One thread: the page is not cross-origin isolated.
      ortConfig: ort => {
        ort.env.logLevel = 'error';
        ort.env.wasm.numThreads = 1;
      },
      audioContext: c.capture,
      getStream: async () => c.stream, pauseStream: async () => {}, resumeStream: async () => c.stream,
      onFrameProcessed: (probabilities, frame) => listen(c, probabilities, frame),
      onSpeechStart: () => speechStart(c),
      onVADMisfire: () => {
        if (c.dead || c.connecting) return;
        dropCurrent(c);
        settle(c);
      },
      onSpeechEnd: audio => speechEnd(c, audio),
    });
    if (c.dead) return void await ear.destroy();
    c.vad = ear;
  }

  // Soft, 0.2 s, gliding from `pitch` to `to` Hz, `after` seconds from now.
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
  function warn(context) {
    tone(context, 440);
    tone(context, 440, 440, 0.25);
  }

  const dictating = () => !!document.querySelector?.('.gchat-mic[data-state="recording"]');
  const deaf = c => c.muted || c.dictating;
  const abandon = utterance => {
    utterance?.early?.stop();
    if (utterance) utterance.early = null;
  };
  const dropCurrent = c => {
    abandon(c.current);
    c.current = null;
    c.hearing = false;
  };
  function restartEar(c, failed) {
    const ear = c.vad;
    if (ear) c.ear = c.ear.then(() => ear.pause()).then(() => ear.start()).catch(failed);
  }
  function gate(c) {
    c.stream?.getAudioTracks().forEach(track => { track.enabled = !deaf(c); });
    if (deaf(c)) {
      dropCurrent(c);
      c.level = 0;
      c.soundFrom = null;
      restartEar(c, () => {});
    }
    if (c.speaker) settle(c);
    else publish();
  }
  // Frames are 32 ms.
  function listen(c, probabilities, frame) {
    if (c.dead) return;
    clearInterval(c.aliveTimer);
    alive(c);
    const recording = dictating();
    if (recording !== c.dictating) {
      c.dictating = recording;
      gate(c);
    }
    if (deaf(c)) return;
    const now = performance.now();
    if (probabilities.isSpeech >= QUIET_ROOM.negativeSpeechThreshold) {
      c.lastVoiceAt = now;
      c.soundFrom ??= now - 32;
      c.quiet = 0;
    } else if (++c.quiet > 3) c.soundFrom = null;
    if (c.speaker) tune(c);
    if (c.current) pausing(c, probabilities.isSpeech);
    if (now - c.levelAt < 100) return;
    c.levelAt = now;
    c.level = Math.round(onCallCallModel.level(frame) * 100) / 100;
    publish();
  }
  function pausing(c, probability) {
    const utterance = c.current, processor = c.vad?.frameProcessor;
    if (!processor) return;
    const verdict = utterance.pauses.frame(probability, processor.options, 32, utterance.early?.text);
    if (verdict === 'drop') abandon(utterance);
    else if (verdict === 'end') processor.endSegment(c.vad.handleFrameProcessorEvent);
    else if (verdict === 'take') {
      if (processor.audioBuffer.filter(part => part.isSpeech).length < processor.minSpeechFrames) return utterance.pauses.untaken();
      const stopper = new AbortController(), early = utterance.early = {text: '', stop: () => stopper.abort()};
      early.result = transcribe(c, processor.audioBuffer.map(part => part.frame), stopper.signal);
      early.result.then(result => { early.text = result.text; }, () => {});
    }
  }
  function aliveUntilHeard(c) {
    const until = performance.now() + 120000;
    alive(c);
    c.aliveTimer = setInterval(() => {
      if (performance.now() < until) alive(c);
      else clearInterval(c.aliveTimer);
    }, 1000);
  }
  function alive(c) {
    const now = performance.now();
    if (!c.session || now - c.aliveAt < 5000) return;
    c.aliveAt = now;
    post(`${ROUTE}/alive`, {session: c.session}, {signal: c.abort.signal}).then(coreData)
      .catch(error => { if (error.code === 'session_closed') end(c); });
  }
  function tune(c) {
    if (!c.vad || c.dead) return;
    const strict = !c.speaker.paused && (c.speaker.speaking() || !!c.speaker.tail());
    if (strict === c.strict) return;
    c.strict = strict;
    c.vad.setOptions(strict ? WHILE_SPEAKING : QUIET_ROOM);
  }
  // True: the owner had not heard every reply written by now.
  function unheard(c, utterance) {
    const answering = !utterance.unstarted && (utterance.busy || utterance.ahead.some(earlier => earlier.sent));
    return utterance.over || answering || c.ledger.unheard(utterance.began);
  }
  function settle(c) {
    if (c.dead) return;
    if (!c.hearing && !c.utterances.some(utterance => unheard(c, utterance))) c.speaker.resume();
    tune(c);
    hold(c);
    publish();
  }
  function begun(c) {
    const {speaker} = c, over = speaker.speaking();
    const played = over ? speaker.played() : c.ledger.partly().map(text => ({text, fraction: 1}));
    return {over, unstarted: !c.session, epoch: c.epoch, began: performance.now(), busy: c.working, ahead: [...c.utterances],
      sent: false, cut_ms: null, heard: onCallCallModel.lastHeard(played), spoken: over ? speaker.spoken() : [],
      tail: over ? null : speaker.tail(), early: null, pauses: onCallCallModel.pauses({take: 300, finished: 450})};
  }
  function speechStart(c) {
    if (c.dead || deaf(c) || c.connecting) return;
    const {speaker} = c, wasPaused = speaker.paused, from = c.soundFrom ?? performance.now();
    const utterance = c.current = begun(c);
    c.hearing = true;
    speaker.pause().then(() => {
      if (utterance.over && !wasPaused) utterance.cut_ms = Math.round(performance.now() - from);
    });
    settle(c);
  }
  function speechEnd(c, audio) {
    if (c.dead || deaf(c) || c.connecting) return;
    const utterance = c.current || begun(c);
    c.current = null;
    c.hearing = false;
    const now = performance.now();
    utterance.endedAt = c.lastVoiceAt || now;
    const whole = () => transcribe(c, [audio]);
    utterance.text = (utterance.early ? utterance.early.result.catch(whole) : whole()).then(({text, ms}) => {
      utterance.transcribed_ms = ms;
      problem = c.voiceProblem;
      return text;
    }, error => {
      if (!c.dead) problem = error.serverMessage || 'Your words could not be turned into text. Say them again.';
      utterance.failed = true;
      utterance.heard = '';
      return '(I said something that could not be turned into text.)';
    });
    c.utterances.push(utterance);
    settle(c);
    void drain(c);
  }
  // `frames` hold 16 kHz samples.
  async function transcribe(c, frames, signal) {
    if (c.dead) throw new Error('The call is over.');
    const samples = new Float32Array(frames.reduce((sum, frame) => sum + frame.length, 0));
    let offset = 0;
    for (const frame of frames) {
      samples.set(frame, offset);
      offset += frame.length;
    }
    const wav = new Blob([window.vad.utils.encodeWAV(samples, 1, 16000, 1, 16)], {type: 'audio/wav'});
    const stopper = new AbortController(), stop = () => stopper.abort(), sentAt = performance.now();
    const timer = setTimeout(stop, 20000), signals = [c.abort.signal, signal].filter(Boolean);
    signals.forEach(one => one.addEventListener('abort', stop));
    try {
      const data = coreData(await api('/root/extensions/openrouter/transcribe',
        {method: 'POST', headers: {'Content-Type': 'audio/wav'}, body: wav, signal: stopper.signal}));
      return {text: String(data.text || '').trim(), ms: Math.round(performance.now() - sentAt)};
    } finally {
      clearTimeout(timer);
      signals.forEach(one => one.removeEventListener('abort', stop));
    }
  }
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
  const drop = c => {
    for (const reply of c.replies.values()) reply.muted = true;
    c.speaker.drop();
  };
  const hush = c => {
    c.epoch += 1;
    drop(c);
  };
  async function take(c, utterance, text) {
    c.untranscribed = utterance.failed ? c.untranscribed + 1 : 0;
    if (c.untranscribed > 3) {
      if (c.untranscribed === 4) warn(c.playback);
      return;
    }
    if (!text || (!utterance.failed && utterance.over && onCallCallModel.isEcho(text, utterance.spoken))) return;
    // A sentence's end can echo back just after the sound stopped. A repeated statement is dropped; a question is often
    // answered in its own last words, so that is sent, marked as not heard.
    if (!utterance.failed && utterance.tail && onCallCallModel.isTail(text, utterance.tail)) {
      if (!onCallCallModel.isQuestion(utterance.tail[0])) return;
      utterance.doubtful = true;
      utterance.heard ||= onCallCallModel.lastHeard([{text: utterance.tail[0], fraction: 1}]);
    }
    if (!c.session && (!await c.live || c.dead)) return;
    if (utterance.over && utterance.epoch === c.epoch) {
      hush(c);
      try { coreData(await post(`${ROUTE}/interrupt`, {spare_acts: true}, {signal: c.abort.signal})); }
      catch (_) {}
      if (c.dead) return;
      hush(c);
    }
    await send(c, utterance, text);
  }
  async function send(c, utterance, text) {
    report(c);
    c.turn = {endedAt: utterance.endedAt, transcribed_ms: utterance.transcribed_ms, words_ms: null, sound_ms: null,
      cut_ms: utterance.cut_ms, before: new Set(c.replies.keys()), key: null};
    let told = null;
    if (unheard(c, utterance)) {
      told = c.ledger.pending(performance.now());
      if (!utterance.over) drop(c);
    }
    utterance.sent = true;
    answered(c);
    // A message with `heard` never answers a signoff's read-back.
    const body = {text, idempotency_key: newRequestId(),
      ...(told || utterance.doubtful || utterance.failed ? {heard: utterance.heard} : {}),
      ...(utterance.failed ? {unclear: true} : {})};
    c.sending += 1;
    try {
      publish();
      for (let retried = false; !c.dead; retried = true) {
        try {
          c.working = coreData(await post(`${ROUTE}/messages`, body, {signal: c.abort.signal})).working === true;
          told?.();
          break;
        } catch (error) {
          if (c.dead) break;
          if (error.code === 'session_closed') {
            end(c);
            break;
          }
          // The key never makes a second message, so a lost answer may be asked for again.
          if (!retried && ['network_unavailable', 'invalid_response'].includes(error.code)) {
            await new Promise(resolve => setTimeout(resolve, 500));
            continue;
          }
          problem = `Your words did not reach On-call. ${error.serverMessage || 'Say them again.'}`;
          break;
        }
      }
    } finally { c.sending -= 1; }
  }

  function changed(c, data) {
    if (!c.session) return;
    c.working = data.working === true;
    if (data.active === false) end(c, c.connecting ? 'The call ended before it was ready. Call again.' : '');
    else publish();
  }
  function words(c, data) {
    if (!c.speaker) return;
    const key = String(data.key), {turn} = c;
    if (!c.replies.has(key)) c.replies.set(key, {offset: 0, muted: false});
    const reply = c.replies.get(key);
    if (turn && turn.words_ms === null && !turn.before.has(key)) {
      turn.words_ms = Math.round(performance.now() - turn.endedAt);
      turn.key = key;
    }
    const text = String(data.text || ''), done = data.done === true;
    let sentences = [];
    if (!reply.muted) {
      const {pieces, next} = onCallCallModel.cut(text, reply.offset, done);
      reply.offset = next;
      if (!c.voiceLost) sentences = pieces.flatMap(piece => onCallCallModel.sentences(piece, spell));
      else if (done && turn?.key === key) report(c);
    }
    c.ledger.written(key, {text, done, sentences: sentences.length, muted: reply.muted}, performance.now());
    for (const sentence of sentences) {
      c.speaker.say({...sentence, of: key}, () => {
        c.holdAfter = onCallCallModel.isQuestion(sentence.text) ? HOLD_ASKED_MS : HOLD_AFTER_MS;
        c.ledger.played(key, sentence.text, performance.now());
      });
    }
  }
  function spell(text) {
    try { return typeof onCallSpoken === 'function' ? onCallSpoken(text) : text; }
    catch (error) {
      console.error(error);
      return text;
    }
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
    if (error.code === 'session_closed') return end(c);
    problem = c.voiceProblem = `On-call cannot speak and answers in text. ${error.serverMessage || ''}`.trim();
    c.failedReply = key;
    if (++c.voiceFailures >= 3) {
      c.voiceLost = true;
      c.ledger.unspeakable();
      c.speaker.drop();
      warn(c.playback);
      if (c.turn && c.turn.words_ms !== null) report(c);
    }
    publish();
  }
  function spoke(c, key) {
    c.voiceFailures = 0;
    if (c.voiceLost || !c.voiceProblem || key === c.failedReply) return;
    if (problem === c.voiceProblem) problem = '';
    c.voiceProblem = '';
    publish();
  }
  function heard(c, delay) {
    const {turn} = c;
    if (!turn || turn.words_ms === null) return;
    turn.sound_ms = Math.round(performance.now() + delay - turn.endedAt);
    report(c);
  }
  function report(c) {
    const {turn} = c;
    if (!turn || c.dead) return;
    c.turn = null;
    const times = Object.fromEntries(['transcribed_ms', 'words_ms', 'sound_ms', 'cut_ms']
      .map(name => [name, Number.isFinite(turn[name]) ? Math.max(0, Math.round(turn[name])) : null]));
    void post(`${ROUTE}/times`, times, {signal: c.abort.signal}).catch(() => {});
  }
  // held: the server starts no turn for notes, so they are not spoken over the owner or a reply, nor just after.
  // speaking: until the utterance is sent or dropped nothing is decided ("Yes." may go on "but change the date").
  function hold(c) {
    if (c.dead || !c.session) return;
    const speaking = c.hearing || c.utterances.length > 0;
    if (speaking || c.speaker.busy()) {
      clearTimeout(c.releaseTimer);
      c.releaseTimer = null;
      if (c.held && speaking === c.speaking) return;
      c.held = true;
      c.speaking = speaking;
      c.holdTimer ??= setInterval(() => tellHold(c), 10000);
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
  function answered(c) {
    if (c.holdAfter !== HOLD_ASKED_MS) return;
    c.holdAfter = 0;
    clearTimeout(c.releaseTimer);
    c.releaseTimer = null;
  }
  function tellHold(c) {
    const body = {held: c.held, speaking: c.speaking};
    c.holdChain = c.holdChain.then(() => c.dead ? null : post(`${ROUTE}/hold`, body, {signal: c.abort.signal}).catch(() => {}));
  }

  window.addEventListener('pagehide', () => {
    const c = call;
    if (!c || c.dead || !c.requested) return;
    c.cancelled = true;
    void stopSession().catch(() => {});
    release(c, true);
    forget(c);
  });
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
    return c.ended = (async () => {
      try { if (c.requested) coreData(await stopSession()); }
      finally { forget(c); }
    })();
  }
  function setMuted(value) {
    const c = call;
    if (!c || c.dead || c.muted === !!value) return;
    c.muted = !!value;
    gate(c);
  }
  // The pane sent a typed message, or (no text) its Stop was pressed: stop speaking.
  function said(text) {
    const c = call;
    if (!c || c.dead || !c.speaker) return;
    hush(c);
    // Only a typed message shows that the owner saw what is dropped.
    if (text) {
      c.ledger.pending(performance.now())();
      answered(c);
    }
    settle(c);
  }

  return {
    get state() { return snapshot(); },
    subscribe(fn) {
      subscribers.add(fn);
      return () => { subscribers.delete(fn); };
    },
    events(fn) {
      listeners.add(fn);
      follow();
      prefetch();
      return () => {
        listeners.delete(fn);
        follow();
      };
    },
    start, hangUp, setMuted, said,
  };
})();
