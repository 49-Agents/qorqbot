// What On-call says in a call: sentences in order, each asked of `/speech` one ahead of the one playing and played as it
// arrives (signed 16-bit mono). A voice slower than it speaks would leave gaps inside words, so a sentence then starts only
// once what has arrived and what will arrive last to its end. Pausing suspends the audio context, so playback goes on
// exactly where it stopped. Loaded by js/oncall-call.js, which gives it the context and the request.
const onCallSpeaker = (() => {
  const LEAD = 0.04;              // how far ahead a piece of sound is put, in seconds
  const LETTERS_A_SECOND = 14;    // how long a sentence still arriving will probably be, until some have been heard
  const MARGIN = 1.2;             // sound arriving this many times faster than it plays starts with its first piece
  const KEPT = 3;                 // the sentences that speed and length are taken from
  const RECENT_MS = 15000;        // how long after playing a sentence can still come back as an echo
  const TAIL_MS = 400;            // and how long after the sound stopped, on top of the output's own delay
  const BETWEEN = 0.5;            // seconds before a sentence that follows another: the voice leaves its own quiet out

  // `request(text, signal)` answers with a fetch Response or throws. `onSound(delayMs)`: a sentence starts to sound.
  // `onChange()`: `busy()` or `speaking()` may have changed. `onSpoke(of)`: the voice made a whole sentence.
  // `onError(error, of)`: it could not. `of` is what `say` was given to name the sentence's reply.
  function create({context, request, onSound = () => {}, onChange = () => {}, onSpoke = () => {}, onError = () => {},
    now = () => Date.now()}) {
    let queue = [];               // sentences not over yet, the playing one first
    let run = [];                 // those of this stretch of talking that are over
    let recent = [];              // {text, at}: over, for the echo check
    let next = 0;                 // context time at which the next piece of sound starts
    let sounded = false;          // something of this stretch has been put out
    let paused = false, closed = false;
    let last = null;              // {texts, at}: the sentence whose sound stopped last, and when
    let arrivals = [];            // {sound, time} in seconds: how fast the last sentences arrived after their first piece
    let lengths = [];             // {letters, sound}: how long they were
    const ratio = (all, top, bottom) => all.reduce((sum, one) => sum + one[top], 0) / all.reduce((sum, one) => sum + one[bottom], 0);
    // Seconds of sound per second of waiting. Before anything has been measured, as fast as it plays.
    const speed = () => arrivals.length ? ratio(arrivals, 'sound', 'time') : 1;
    const expected = item => Math.max(item.arrived,
      item.asked.length / (lengths.length ? ratio(lengths, 'letters', 'sound') : LETTERS_A_SECOND));

    // `text` is the sentence as written, `say` what the voice is asked for; `onPlayed` once all of it has been heard.
    function say({text, say: asked = text, of}, onPlayed = () => {}) {
      if (closed || !asked) return;
      queue.push({text, asked, of, onPlayed, chunks: [], sources: new Set(), start: null, seconds: 0, arrived: 0, first: null,
        received: false, failed: false, controller: null});
      pump();
      onChange();
    }
    // Ask for the playing sentence and the one after it.
    function pump() {
      for (const item of queue.slice(0, 2)) if (!item.controller) void receive(item);
    }
    async function receive(item) {
      item.controller = new AbortController();
      try {
        const response = await request(item.asked, item.controller.signal);
        item.rate = Number(response.headers.get('X-Sample-Rate')) || 24000;
        const reader = response.body.getReader();
        let odd = null;
        for (;;) {
          const {value, done} = await reader.read();
          if (done || !queue.includes(item)) break;
          let bytes = value;
          if (odd !== null) { bytes = new Uint8Array(value.length + 1); bytes[0] = odd; bytes.set(value, 1); }
          odd = bytes.length % 2 ? bytes[bytes.length - 1] : null;
          const samples = new Float32Array(bytes.length >> 1);
          const view = new DataView(bytes.buffer, bytes.byteOffset, samples.length * 2);
          for (let i = 0; i < samples.length; i++) samples[i] = view.getInt16(i * 2, true) / 32768;
          if (!samples.length) continue;
          item.chunks.push(samples);
          item.arrived += samples.length / item.rate;
          item.first ??= {at: now(), sound: item.arrived};
          schedule();
        }
        if (queue.includes(item)) {
          measure(item);
          if (item.first) onSpoke(item.of);
        }
      } catch (error) {
        if (!queue.includes(item)) return;
        item.failed = true;
        onError(error, item.of);
      }
      if (!queue.includes(item)) return;
      item.received = true;
      schedule();
    }
    function measure(item) {
      if (!item.first) return;
      const sound = item.arrived - item.first.sound;
      // Too little after the first piece says nothing of the speed.
      if (sound >= 0.2) arrivals = [...arrivals, {sound, time: Math.max(0.02, (now() - item.first.at) / 1000)}].slice(-KEPT);
      lengths = [...lengths, {letters: item.asked.length, sound: item.arrived}].slice(-KEPT);
    }
    // Whether a sentence can start and reach its end without running dry.
    function ready(item) {
      if (item.received || item.start !== null) return true;
      const length = expected(item), wait = Math.max(0, next - context.currentTime);
      return item.arrived > 0 && item.arrived + speed() / MARGIN * (length + wait) >= length;
    }
    // Sound is put out strictly in order: a later sentence waits until all of the ones before it has arrived.
    function schedule() {
      for (const item of queue) {
        if (!ready(item)) break;
        for (const samples of item.chunks.splice(0)) {
          const buffer = context.createBuffer(1, samples.length, item.rate);
          buffer.getChannelData(0).set(samples);
          const source = context.createBufferSource();
          source.buffer = buffer;
          source.connect(context.destination);
          const at = Math.max(item.start === null && sounded ? next + BETWEEN : next, context.currentTime + LEAD);
          if (item.start === null) {
            item.start = at;
            sounded = true;
            onSound(Math.max(0, at - context.currentTime) * 1000);
          }
          // A wait for the next piece is not part of the sentence.
          else if (at > next) item.start += at - next;
          next = at + buffer.duration;
          item.seconds += buffer.duration;
          item.sources.add(source);
          source.onended = () => { item.sources.delete(source); settle(); };
          source.start(at);
          onChange();
        }
        if (!item.received) break;
      }
      // Whatever waits: a sentence that failed leaves the head here, and only then are those behind it asked for.
      settle();
    }
    // Either form of a sentence can be what comes back through the microphone.
    const forms = item => item.asked === item.text ? [item.text] : [item.text, item.asked];
    function settle() {
      let moved = false;
      while (queue.length && queue[0].received && !queue[0].sources.size && !queue[0].chunks.length) {
        const item = queue.shift();
        moved = true;
        if (item.start === null) continue;
        run.push(item);
        recent.push(...forms(item).map(text => ({text, at: now()})));
        last = {texts: forms(item), at: now()};
        if (!item.failed) item.onPlayed();
      }
      if (!moved) return;
      if (!queue.length) { run = []; sounded = false; }
      pump();
      onChange();
    }

    // How much of a sentence has been played, 0 to 1.
    function fraction(item) {
      if (item.start === null) return 0;
      const length = item.received ? item.seconds : Math.max(item.seconds, expected(item));
      return Math.max(0, Math.min(1, (context.currentTime - item.start) / (length || 1)));
    }
    // What has been heard of this stretch of talking, for `heard`.
    const played = () => [...run.map(item => ({text: item.text, fraction: 1})),
      ...queue.map(item => ({text: item.text, fraction: fraction(item)})).filter(part => part.fraction > 0)];
    // The sentences the microphone could have picked up lately.
    function spoken() {
      recent = recent.filter(part => now() - part.at < RECENT_MS);
      return [...recent.map(part => part.text), ...queue.filter(item => item.start !== null).flatMap(forms)];
    }
    function pause() {
      if (paused || closed) return Promise.resolve();
      paused = true;
      return context.suspend().catch(() => {});
    }
    function resume() {
      if (!paused || closed) return;
      paused = false;
      context.resume().catch(() => {});
    }
    // Stop for good what is playing and waiting. Sentences said after this are spoken as usual.
    function drop() {
      const sounding = !paused && queue.find(item => item.start !== null);
      if (sounding) last = {texts: forms(sounding), at: now()};
      for (const item of queue) {
        item.controller?.abort();
        if (item.start !== null) recent.push(...forms(item).map(text => ({text, at: now()})));
        for (const source of item.sources) { source.onended = null; try { source.stop(); } catch (_) { /* Already over. */ } }
      }
      queue = []; run = []; sounded = false; next = 0;
      onChange();
    }
    function close() { drop(); closed = true; }
    // The sentence that stopped just now, while its sound can still be on its way out of the loudspeaker. Else null.
    const tail = () => last && now() - last.at < (context.outputLatency || 0) * 1000 + TAIL_MS ? last.texts : null;

    return {say, pause, resume, drop, close, played, spoken, tail,
      busy: () => queue.length > 0,
      speaking: () => sounded && queue.length > 0,
      get paused() { return paused; }};
  }
  return {create};
})();
if (typeof module !== 'undefined') module.exports = onCallSpeaker;
