// The pure part of On-call's live call (js/oncall-call.js loads this when a call starts): where a reply can be cut into
// sentences while it is still being written, what of it is spoken, which replies the owner has heard, whether what the
// microphone heard was On-call's own voice, and which phase the call is in. Unit tested with `node --test dashboard/tests/oncall-call.test.js`.
const onCallCallModel = (() => {
  const SPEECH_MAX = 1000;        // one `/speech` request (HTTP.md)
  const HEARD_MAX = 300;          // `heard` on a message
  const FIRST_LONG = 80;          // a reply's first sentence longer than this is begun at its first comma or dash
  const CLAUSE = /,(?=\s)|\s[-–](?=\s)|—/;
  const ENDED = /[.?!]["'”’)\]]*$/;   // a transcript that has come to an end
  const GOING_ON = 4;             // frames of something voice-like, not clearly a voice, that mean the owner goes on
  const CLOSERS = ')]}"\'”’»*_`';
  const ENDS = '.!?…';
  // A dot after one of these does not end a sentence. "no" counts only before a number: "No." is also a whole answer.
  const ABBREVIATIONS = new Set(['mr', 'mrs', 'ms', 'dr', 'prof', 'sr', 'jr', 'st', 'vs', 'etc', 'approx', 'dept', 'fig',
    'inc', 'ltd', 'co', 'corp', 'jan', 'feb', 'apr', 'aug', 'sept', 'oct', 'nov', 'dec', 'mon', 'tue', 'thu', 'fri', 'mt', 'ft']);

  // Whether the dot at `dot` belongs to the word before it rather than ending the sentence. `next` is what follows.
  function abbreviated(text, dot, next) {
    const line = text.slice(text.lastIndexOf('\n', dot - 1) + 1, dot);
    const word = (/[\p{L}\p{N}.]+$/u.exec(line) || [''])[0];
    // The end of an address or a file name ("example.com/y.") is not a short form.
    if (!word || /[^\s("'“*_]$/.test(line.slice(0, -word.length))) return false;
    // "1." opening a line is a list number.
    if (/^\d+$/.test(word)) return /^[\s>#*+-]*$/.test(line.slice(0, -word.length));
    const lower = word.toLowerCase();
    if (lower === 'no') return /\d/.test(next);
    // Initials and dotted short forms: "J.", "e.g.", "U.S.", "a.m.".
    return ABBREVIATIONS.has(lower) || /^\p{L}$/u.test(word) || /^(?:\p{L}\.)+\p{L}$/u.test(word);
  }
  // Inside a link's words or address, where a cut would leave the address to be read out.
  const inLink = piece => piece.split('[').length > piece.split(']').length || /\]\([^)]*$/.test(piece);

  // Where a long first sentence can be begun early: after its first comma or dash. 0 for nowhere.
  function clause(piece) {
    const found = piece.length > FIRST_LONG && CLAUSE.exec(piece);
    if (!found) return 0;
    const end = found.index + found[0].length;
    return inLink(piece.slice(0, end)) || !/[\p{L}\p{N}]/u.test(piece.slice(0, found.index)) ? 0 : end;
  }

  // The pieces of `text` from `from` that are safe to speak now, and `next`, where the following call starts. `text` is
  // everything written of one reply so far; with `done` nothing is held back. Code fences are left out whole.
  function cut(text, from = 0, done = false) {
    const pieces = [];
    let start = from, i = from;
    // Nothing of this reply has been said yet: a long first sentence is not waited for.
    const early = piece => {
      const at = !from && !pieces.length ? clause(piece) : 0;
      if (at) { pieces.push(piece.slice(0, at)); start += at; }
    };
    const take = end => {
      early(text.slice(start, end));
      const piece = text.slice(start, end);
      if (piece.trim()) pieces.push(piece);
      start = end;
    };
    while (i < text.length) {
      if (i === 0 || text[i - 1] === '\n') {
        const fence = /^[ \t]*(```|~~~)/.exec(text.slice(i, i + 40));
        if (fence) {
          take(i);
          const opened = text.indexOf('\n', i);
          const close = opened < 0 ? null : new RegExp(`\\n[ \\t]*${fence[1]}[^\\n]*(\\n|$)`).exec(text.slice(opened));
          if (!close) {
            if (done) start = text.length;
            break;
          }
          start = i = opened + close.index + close[0].length;
          continue;
        }
      }
      const char = text[i];
      if (char === '\n') { take(i + 1); i += 1; continue; }
      if (!ENDS.includes(char)) { i += 1; continue; }
      let end = i + 1;
      while (end < text.length && ENDS.includes(text[end])) end += 1;
      while (end < text.length && CLOSERS.includes(text[end])) end += 1;
      if (end >= text.length) break;
      if (!/\s/.test(text[end]) || inLink(text.slice(start, end))) { i = end; continue; }
      if (char === '.' && end === i + 1) {
        // What follows decides: a small letter means the sentence goes on.
        let after = end;
        while (after < text.length && (text[after] === ' ' || text[after] === '\t')) after += 1;
        if (after >= text.length) break;
        if (/\p{Ll}/u.test(text[after]) || abbreviated(text, i, text[after])) { i = end; continue; }
      }
      take(end);
      i = end;
    }
    if (done) take(text.length);
    // Still being written: up to a fence, which is left to the loop above.
    else early(text.slice(start).split(/```|~~~/)[0]);
    return {pieces, next: start};
  }

  // A piece of markdown as it is said: no marks, no addresses of links.
  function speakable(piece) {
    let text = String(piece ?? '')
      .replace(/<!--[\s\S]*?-->/g, ' ')
      .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
      .replace(/\[([^\]]+)\]\((?:[^()]|\([^)]*\))*\)/g, '$1')
      .replace(/\[([^\]]+)\]\[[^\]]*\]/g, '$1')
      .replace(/^[ \t]*\[[^\]]+\]:[ \t]+\S+.*$/gm, ' ')
      .replace(/<(?:https?:\/\/|mailto:)[^>]*>/g, 'link')
      .replace(/(?:\bhttps?:\/\/|\bwww\.)[^\s<>()\]]+/gi, url => 'link' + (/[.,;:!?]+$/.exec(url)?.[0] || ''))
      .replace(/<\/?[a-z][^>\n]*>/gi, ' ');
    text = text.split('\n').map(line => {
      // A table's ruling and a horizontal rule are nothing to say.
      if (/^[\s|:-]*-{2,}[\s|:-]*$/.test(line) || /^\s*([*_])(\s*\1){2,}\s*$/.test(line)) return '';
      if (/^\s*\|.*\|\s*$/.test(line)) return line.split('|').map(cell => cell.trim()).filter(Boolean).join(', ') + '.';
      return line.replace(/^\s*(?:>\s*)+/, '').replace(/^\s*#{1,6}\s+/, '').replace(/^\s*[-*+]\s+(?:\[[ xX]\]\s+)?/, '');
    }).join(' ');
    return text
      .replace(/`/g, '')
      .replace(/(\*\*|__|~~)(?=\S)([\s\S]*?\S)\1/g, '$2')
      .replace(/(^|[\s("'“])([*_])(?=\S)([^*_\n]*[^\s*_])\2(?=$|[\s.,;:!?)"'”])/g, '$1$3')
      // Half of a mark whose other half was cut away with the next sentence.
      .replace(/\*\*|~~|(?<![\p{N} ])\*|\*(?![\p{N} ])/gu, '')
      .replace(/\s+/g, ' ')
      .trim();
  }
  // Text no longer than one request may be, cut at a clause or a word.
  function fit(text, max = SPEECH_MAX) {
    const parts = [];
    let rest = String(text || '').trim();
    while (rest.length > max) {
      const head = rest.slice(0, max);
      const clause = Math.max(head.lastIndexOf(', '), head.lastIndexOf('; '), head.lastIndexOf(': '));
      const at = clause > max / 2 ? clause + 1 : head.lastIndexOf(' ') > 0 ? head.lastIndexOf(' ') : max;
      parts.push(rest.slice(0, at).trim());
      rest = rest.slice(at).trim();
    }
    if (rest) parts.push(rest);
    return parts;
  }
  // What one piece is in a call: `text` as written without its marks, `say` what `/speech` is asked for, which is the same
  // unless `spell` rewrites what the voice gets wrong. Nothing for a piece without a letter or a digit.
  function sentences(piece, spell) {
    const text = speakable(piece);
    if (!/[\p{L}\p{N}]/u.test(text)) return [];
    return fit(text).flatMap(part => {
      const say = spell ? spell(part) : part;
      return say.length <= SPEECH_MAX ? [{text: part, say}] : fit(say).map(half => ({text: half, say: half}));
    });
  }

  const words = text => String(text ?? '').toLowerCase().replace(/’/g, '\'').match(/[\p{L}\p{N}]+(?:'\p{L}+)*/gu) || [];
  // On-call's own voice coming back through the microphone: four words or more, nearly all of them words it just said.
  function isEcho(heard, spoken) {
    const said = words(heard);
    if (said.length < 4) return false;
    const left = new Map();
    for (const word of (spoken || []).flatMap(words)) left.set(word, (left.get(word) || 0) + 1);
    let found = 0;
    for (const word of said) {
      const count = left.get(word) || 0;
      if (count) { found += 1; left.set(word, count - 1); }
    }
    return found / said.length >= 0.8;
  }

  // Just after the sound stops, the end of the last sentence can still come back through the microphone, too short for
  // `isEcho`: words that are the last words of `said` (that sentence, in the forms it has).
  function isTail(heard, said) {
    const got = words(heard);
    return got.length > 0 && (said || []).some(text => {
      const all = words(text);
      return got.length <= all.length && got.every((word, i) => word === all[all.length - got.length + i]);
    });
  }

  // Whether a sentence, as written, asks something.
  const isQuestion = text => /\?["'”’)\]]*$/.test(String(text ?? '').trim());

  // The last words the owner heard. `spoken` is in the order it was said, each with the fraction of it that was played.
  function lastHeard(spoken, max = HEARD_MAX) {
    const text = (spoken || []).map(({text, fraction}) => {
      if (fraction >= 1) return text;
      const all = String(text).split(/\s+/);
      return all.slice(0, Math.floor(all.length * Math.max(0, fraction))).join(' ');
    }).filter(Boolean).join(' ');
    if (text.length <= max) return text;
    const tail = text.slice(-max);
    return /\s/.test(text[text.length - max - 1]) ? tail : tail.slice(tail.indexOf(' ') + 1);
  }

  // Which of On-call's replies the owner has heard. A message they began before every reply written so far had been
  // played to its end says so (`heard`), and then never answers a signoff's read-back. A reply stops counting once it is
  // written in full and played to its end, or once a message has told On-call that it was not. `now` and `began` are
  // milliseconds on one clock.
  function replyLedger() {
    // key -> {done, length, waiting: sentences not yet played to the end, played: those that were, unspoken: some of it
    // will never be said, closed: when it stopped counting, or null}
    const replies = new Map();
    let gap = false;              // the stream dropped: a reply may have been written that never arrived
    let voiceless = false;
    const open = () => [...replies.values()].filter(reply => reply.closed === null);
    function close(reply, now) {
      if (reply.closed !== null || !reply.done || reply.unspoken) return;
      // What is written while there is no voice was never waiting to be heard.
      if (voiceless) reply.closed = 0;
      else if (!reply.waiting) reply.closed = now;
    }
    return {
      // More of a reply arrived: `text` is all of it so far, `sentences` how many more are to be spoken; `muted` when
      // none of it is.
      written(key, {text = '', done = false, sentences = 0, muted = false}, now) {
        let reply = replies.get(key);
        if (!reply) replies.set(key, reply = {done: false, length: 0, waiting: 0, played: [], unspoken: false, closed: null});
        if (text.length > reply.length) {
          reply.length = text.length;
          reply.closed = null;
          reply.unspoken = reply.unspoken || muted;
        }
        reply.done = reply.done || done;
        reply.waiting += sentences;
        close(reply, now);
      },
      // One sentence of it was played to its end.
      played(key, text, now) {
        const reply = replies.get(key);
        if (!reply) return;
        reply.waiting -= 1;
        reply.played.push(text);
        close(reply, now);
      },
      // The voice is gone. What is open now was not heard, and stays open until a message has said so.
      unspeakable() {
        for (const reply of open()) reply.unspoken = true;
        voiceless = true;
      },
      missed() { gap = true; },
      // Whether a message begun at `began` came before all of the replies known now had been heard.
      unheard: began => gap || [...replies.values()].some(reply => reply.closed === null || reply.closed > began),
      // What has been heard of the replies that still count, in order.
      partly: () => open().flatMap(reply => reply.played),
      // Call what this returns once On-call knows that the replies open now were not heard: they count no longer, unless
      // more of one has been written meanwhile.
      pending(now) {
        const known = open().map(reply => [reply, reply.length]), dropped = gap;
        return () => {
          for (const [reply, length] of known) if (reply.closed === null && reply.length === length) reply.closed = now;
          if (dropped) gap = false;
        };
      },
    };
  }

  // What the silences inside an utterance call for, frame by frame: 'take' (send what was said so far to be transcribed),
  // 'drop' (the owner goes on: that was not all of it), 'end' (it is over: the text so far ends a sentence) or nothing.
  // The detector itself ends an utterance after the longer silence.
  function pauses({take, finished}) {
    let silent = 0, more = 0, taken = false;
    return {
      // `probability` of a voice in a frame of `ms`, against the detector's thresholds; `text` of the part taken, once known.
      frame(probability, {positiveSpeechThreshold: high, negativeSpeechThreshold: low}, ms, text = '') {
        if (probability >= high || (probability >= low && taken && ++more >= GOING_ON)) {
          const dropped = taken;
          silent = 0; more = 0; taken = false;
          return dropped ? 'drop' : null;
        }
        if (probability >= low) return null;
        silent += ms;
        if (!taken && silent >= take) { taken = true; more = 0; return 'take'; }
        return taken && silent >= finished && ENDED.test(text) ? 'end' : null;
      },
      // There was nothing to transcribe yet.
      untaken() { taken = false; },
    };
  }

  // `onCallCall.state.phase` out of what is going on. `speaking` is a reply that has begun to sound and is not over.
  function phase({on, ending, connecting, hearing, speaking, thinking}) {
    if (!on) return 'off';
    if (ending) return 'ending';
    if (connecting) return 'connecting';
    if (hearing) return 'hearing';
    if (speaking) return 'speaking';
    return thinking ? 'thinking' : 'listening';
  }

  // Loudness 0..1 of one frame of samples, on the scale of the recording waveform (js/voice-input.js).
  function level(samples) {
    if (!samples?.length) return 0;
    let sum = 0;
    for (const sample of samples) sum += sample * sample;
    return Math.min(1, Math.sqrt(Math.max(0, Math.sqrt(sum / samples.length) - 0.01) * 5));
  }

  return {SPEECH_MAX, HEARD_MAX, cut, speakable, fit, sentences, words, isEcho, isTail, isQuestion, lastHeard, replyLedger,
    pauses, phase, level};
})();
if (typeof module !== 'undefined') module.exports = onCallCallModel;
