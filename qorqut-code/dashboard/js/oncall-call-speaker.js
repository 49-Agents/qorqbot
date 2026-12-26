const onCallSpeaker = (() => {
  // `request(text, signal)` answers a fetch Response of signed 16-bit mono PCM; context times are seconds, now() ms.
  function create({context, request, onSound = () => {}, onChange = () => {}, onSpoke = () => {}, onError = () => {},
    now = () => Date.now()}) {
    let queue = [], run = [], recent = [], arrivals = [], lengths = [], last = null; // queue: unfinished, playing first
    let next = 0, sounded = false, paused = false, closed = false; // next: context time for the next piece of sound
    const ratio = (all, top, bottom) => all.reduce((sum, one) => sum + one[top], 0) / all.reduce((sum, one) => sum + one[bottom], 0);
    // Letters a second (14) stands in until sentences have been heard.
    const expected = item => Math.max(item.arrived, item.asked.length / (lengths.length ? ratio(lengths, 'letters', 'sound') : 14));
    const forms = item => item.asked === item.text ? [item.text] : [item.text, item.asked];
    const keep = item => recent.push(...forms(item).map(text => ({text, at: now()})));
    const stopped = item => last = {texts: forms(item), at: now()};

    function say({text, say: asked = text, of}, onPlayed = () => {}) {
      if (closed || !asked) return;
      queue.push({text, asked, of, onPlayed, chunks: [], sources: new Set(), start: null, seconds: 0, arrived: 0}); pump();
      onChange();
    }
    function pump() {
      for (const item of queue.slice(0, 2)) if (!item.controller) void receive(item);
    }
    async function receive(item) {
      item.controller = new AbortController();
      try {
        const response = await request(item.asked, item.controller.signal);
        item.rate = Number(response.headers.get('X-Sample-Rate')) || 24000; const reader = response.body.getReader();
        let odd = null;
        for (;;) {
          const {value, done} = await reader.read(); if (done || !queue.includes(item)) break;
          let bytes = value;
          if (odd !== null) { bytes = new Uint8Array(value.length + 1); bytes[0] = odd; bytes.set(value, 1); }
          odd = bytes.length % 2 ? bytes[bytes.length - 1] : null;
          const samples = new Float32Array(bytes.length >> 1), view = new DataView(bytes.buffer, bytes.byteOffset);
          if (!samples.length) continue;
          for (let i = 0; i < samples.length; i++) samples[i] = view.getInt16(i * 2, true) / 32768;
          item.chunks.push(samples); item.arrived += samples.length / item.rate;
          item.first ??= {at: now(), sound: item.arrived}; schedule();
        }
        if (queue.includes(item) && item.first) {
          const sound = item.arrived - item.first.sound;
          // under 0.2 s after the first piece says nothing of the speed
          if (sound >= 0.2) arrivals = [...arrivals, {sound, time: Math.max(0.02, (now() - item.first.at) / 1000)}].slice(-3);
          lengths = [...lengths, {letters: item.asked.length, sound: item.arrived}].slice(-3); onSpoke(item.of);
        }
      } catch (error) { if (!queue.includes(item)) return; item.failed = true; onError(error, item.of); }
      if (!queue.includes(item)) return;
      item.received = true; schedule();
    }
    // A voice slower than it plays starts a sentence only once it can reach its end without running dry.
    function ready(item) {
      if (item.received || item.start !== null) return true;
      const length = expected(item), wait = Math.max(0, next - context.currentTime);
      const speed = arrivals.length ? ratio(arrivals, 'sound', 'time') : 1;
      return item.arrived > 0 && item.arrived + speed / 1.2 * (length + wait) >= length;
    }
    function schedule() {
      for (const item of queue) {
        if (!ready(item)) break;
        for (const samples of item.chunks.splice(0)) {
          const buffer = context.createBuffer(1, samples.length, item.rate); buffer.getChannelData(0).set(samples);
          const source = context.createBufferSource(); source.buffer = buffer; source.connect(context.destination);
          // 0.5 s of quiet between sentences, 40 ms of lead
          const at = Math.max(item.start === null && sounded ? next + 0.5 : next, context.currentTime + 0.04);
          if (item.start === null) {
            item.start = at; sounded = true; onSound(Math.max(0, at - context.currentTime) * 1000);
          } else if (at > next) item.start += at - next; // a wait for a piece is not part of the sentence
          next = at + buffer.duration; item.seconds += buffer.duration; item.sources.add(source);
          source.onended = () => { item.sources.delete(source); settle(); }; source.start(at); onChange();
        }
        if (!item.received) break;
      }
      settle();
    }
    function settle() {
      let moved = false; // not a length check: onPlayed may say more
      while (queue[0]?.received && !queue[0].sources.size && !queue[0].chunks.length) {
        const item = queue.shift(); moved = true; if (item.start === null) continue;
        run.push(item);
        keep(item); stopped(item); if (!item.failed) item.onPlayed();
      }
      if (!moved) return;
      if (!queue.length) { run = []; sounded = false; }
      pump(); onChange();
    }
    function fraction(item) {
      if (item.start === null) return 0;
      const length = item.received ? item.seconds : Math.max(item.seconds, expected(item));
      return Math.max(0, Math.min(1, (context.currentTime - item.start) / (length || 1)));
    }
    const played = () => [...run.map(({text}) => ({text, fraction: 1})),
      ...queue.map(item => ({text: item.text, fraction: fraction(item)})).filter(part => part.fraction > 0)];
    function spoken() { // what the microphone could have picked up in the last 15 s
      recent = recent.filter(part => now() - part.at < 15000);
      return [...recent.map(part => part.text), ...queue.filter(item => item.start !== null).flatMap(forms)];
    }
    function pause() { if (paused || closed) return Promise.resolve(); paused = true; return context.suspend().catch(() => {}); }
    function resume() { if (!paused || closed) return; paused = false; context.resume().catch(() => {}); }
    function drop() {
      const sounding = !paused && queue.find(item => item.start !== null); if (sounding) stopped(sounding);
      for (const item of queue) {
        item.controller?.abort(); if (item.start !== null) keep(item);
        for (const source of item.sources) {
          source.onended = null;
          try { source.stop(); } catch { /* already over */ }
        }
      }
      queue = []; run = []; sounded = false; next = 0; onChange();
    }
    function close() { drop(); closed = true; }
    const tail = () => last && now() - last.at < (context.outputLatency || 0) * 1000 + 400 ? last.texts : null;

    return {say, pause, resume, drop, close, played, spoken, tail,
      busy: () => queue.length > 0,
      speaking: () => sounded && queue.length > 0,
      get paused() { return paused; }};
  }
  return {create};
})();
if (typeof module !== 'undefined') module.exports = onCallSpeaker;
