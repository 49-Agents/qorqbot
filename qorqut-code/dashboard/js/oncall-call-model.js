const onCallCallModel = (() => {
  const SPEECH_MAX = 1000, HEARD_MAX = 300; // characters: one `/speech` request, and `heard` on a message
  const ABBREVIATION = /^(?:(?:\p{L}\.)*\p{L}|mrs?|ms|dr|prof|sr|jr|st|vs|etc|approx|dept|fig|inc|ltd|co|corp|jan|feb|apr|aug|sept|oct|nov|dec|mon|tue|thu|fri|mt|ft)$/iu;
  const WORDLY = /[\p{L}\p{N}]/u;

  function abbreviated(text, dot, next) {
    const line = text.slice(text.lastIndexOf('\n', dot - 1) + 1, dot);
    const word = /[\p{L}\p{N}.]*$/u.exec(line)[0], before = line.slice(0, line.length - word.length);
    if (!word || /[^\s("'“*_]$/.test(before)) return false; // the end of an address or file name is no short form
    if (/^\d+$/.test(word)) return /^[\s>#*+-]*$/.test(before); // "1." opening a line is a list number
    return word.toLowerCase() === 'no' ? /\d/.test(next) : ABBREVIATION.test(word);
  }
  // A cut inside a link would leave its address to be read out.
  const inLink = piece => piece.split('[').length > piece.split(']').length || /\]\([^)]*$/.test(piece);
  // Where a long first sentence can be begun early, after its first comma or dash; 0 for nowhere.
  function clause(piece) {
    const found = piece.length > 80 && /,(?=\s)|\s[-–](?=\s)|—/.exec(piece); if (!found) return 0;
    const end = found.index + found[0].length;
    return !inLink(piece.slice(0, end)) && WORDLY.test(piece.slice(0, found.index)) ? end : 0;
  }

  // `next` is where the following call starts in the same, longer `text`; fenced code is never spoken.
  function cut(text, from = 0, done = false) {
    const pieces = [], marks = /[.!?…]+[)\]}"'”’»*_`]*/y; let start = from, i = from;
    const early = piece => {
      const at = from || pieces.length ? 0 : clause(piece); if (!at) return;
      pieces.push(piece.slice(0, at)); start += at;
    };
    const take = end => {
      early(text.slice(start, end)); const piece = text.slice(start, end); if (piece.trim()) pieces.push(piece);
      start = end;
    };
    while (i < text.length) {
      const fence = (!i || text[i - 1] === '\n') && /^[ \t]*(```|~~~)/.exec(text.slice(i, i + 40));
      if (fence) {
        take(i);
        const opened = text.indexOf('\n', i);
        const close = opened >= 0 && new RegExp(`\\n[ \\t]*${fence[1]}[^\\n]*(\\n|$)`).exec(text.slice(opened));
        if (!close) {
          if (done) start = text.length;
          break;
        }
        start = i = opened + close.index + close[0].length;
        continue;
      }
      marks.lastIndex = i;
      const run = marks.exec(text)?.[0];
      if (!run) {
        if (text[i++] === '\n') take(i);
        continue;
      }
      const end = i + run.length;
      if (end >= text.length) break;
      let ends = /\s/.test(text[end]) && !inLink(text.slice(start, end));
      if (ends && run === '.') {
        const next = text.slice(end).match(/[^ \t]/)?.[0];
        if (!next) break;
        ends = !/\p{Ll}/u.test(next) && !abbreviated(text, i, next); // a small letter means the sentence goes on
      }
      if (ends) take(end);
      i = end;
    }
    if (done) take(text.length);
    else early(text.slice(start).split(/```|~~~/)[0]);
    return {pieces, next: start};
  }

  function speakable(piece) {
    const unlinked = String(piece ?? '').replace(/<!--[\s\S]*?-->/g, ' ').replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
      .replace(/\[([^\]]+)\]\((?:[^()]|\([^)]*\))*\)/g, '$1').replace(/\[([^\]]+)\]\[[^\]]*\]/g, '$1')
      .replace(/^[ \t]*\[[^\]]+\]:[ \t]+\S+.*$/gm, ' ').replace(/<(?:https?:\/\/|mailto:)[^>]*>/g, 'link')
      .replace(/(?:\bhttps?:\/\/|\bwww\.)[^\s<>()\]]+/gi, url => 'link' + url.match(/[.,;:!?]*$/)[0])
      .replace(/<\/?[a-z][^>\n]*>/gi, ' ');
    const lines = unlinked.split('\n').map(line => {
      if (/^[\s|:-]*-{2,}[\s|:-]*$|^\s*([*_])(\s*\1){2,}\s*$/.test(line)) return '';
      if (/^\s*\|.*\|\s*$/.test(line)) return line.split('|').map(cell => cell.trim()).filter(Boolean).join(', ') + '.';
      return line.replace(/^\s*(?:>\s*)+/, '').replace(/^\s*#{1,6}\s+/, '').replace(/^\s*[-*+]\s+(?:\[[ xX]\]\s+)?/, '');
    });
    return lines.join(' ').replace(/`/g, '').replace(/(\*\*|__|~~)(?=\S)([\s\S]*?\S)\1/g, '$2')
      .replace(/(^|[\s("'“])([*_])(?=\S)([^*_\n]*[^\s*_])\2(?=$|[\s.,;:!?)"'”])/g, '$1$3')
      // half of a mark whose other half was cut away with the next sentence
      .replace(/\*\*|~~|(?<![\p{N} ])\*|\*(?![\p{N} ])/gu, '').replace(/\s+/g, ' ').trim();
  }

  function fit(text, max = SPEECH_MAX) {
    const parts = []; let rest = String(text || '').trim();
    while (rest.length > max) {
      const head = rest.slice(0, max), space = head.lastIndexOf(' ');
      const comma = Math.max(...[', ', '; ', ': '].map(mark => head.lastIndexOf(mark)));
      const at = comma > max / 2 ? comma + 1 : space > 0 ? space : max; parts.push(rest.slice(0, at).trim());
      rest = rest.slice(at).trim();
    }
    return rest ? [...parts, rest] : parts;
  }
  // `text` is shown, `say` is what the voice is asked for; they differ only where `spell` rewrites.
  function sentences(piece, spell) {
    const text = speakable(piece); if (!WORDLY.test(text)) return [];
    return fit(text).flatMap(part => {
      const say = spell ? spell(part) : part;
      return say.length <= SPEECH_MAX ? [{text: part, say}] : fit(say).map(half => ({text: half, say: half}));
    });
  }

  const words = text => String(text ?? '').toLowerCase().replace(/’/g, '\'').match(/[\p{L}\p{N}]+(?:'\p{L}+)*/gu) || [];
  function isEcho(heard, spoken) {
    const said = words(heard), left = (spoken || []).flatMap(words);
    const found = said.filter(word => { const at = left.indexOf(word); return at >= 0 && left.splice(at, 1); });
    return said.length >= 4 && found.length / said.length >= 0.8;
  }
  function isTail(heard, said) {
    const got = words(heard);
    return got.length > 0 && (said || []).some(text => words(text).slice(-got.length).join(' ') === got.join(' '));
  }
  const isQuestion = text => /\?["'”’)\]]*$/.test(String(text ?? '').trim());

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

  // Times are milliseconds on one clock. A reply's `closed` is when it stopped counting as unheard, else null.
  function replyLedger() {
    const replies = new Map(); let gap = false, voiceless = false;
    const open = () => [...replies.values()].filter(reply => reply.closed === null);
    const close = (reply, now) => {
      if (reply.closed !== null || !reply.done || reply.unspoken) return;
      if (voiceless) reply.closed = 0; // written without a voice: it was never waiting to be heard
      else if (!reply.waiting) reply.closed = now;
    };
    return {
      written(key, {text = '', done = false, sentences = 0, muted = false}, now) {
        if (!replies.has(key)) replies.set(key, {done: false, length: 0, waiting: 0, played: [], unspoken: false, closed: null});
        const reply = replies.get(key);
        if (text.length > reply.length) { reply.length = text.length; reply.closed = null; reply.unspoken ||= muted; }
        reply.done ||= done; reply.waiting += sentences; close(reply, now);
      },
      played(key, text, now) {
        const reply = replies.get(key); if (!reply) return;
        reply.waiting--; reply.played.push(text); close(reply, now);
      },
      unspeakable() { for (const reply of open()) reply.unspoken = true; voiceless = true; },
      missed() { gap = true; }, // the stream dropped, so a reply may never have arrived
      unheard: began => gap || [...replies.values()].some(reply => reply.closed === null || reply.closed > began),
      partly: () => open().flatMap(reply => reply.played),
      // The returned call closes the replies open now, unless more of one has been written meanwhile.
      pending(now) {
        const known = open().map(reply => [reply, reply.length]), dropped = gap;
        return () => {
          for (const [reply, length] of known) if (reply.closed === null && reply.length === length) reply.closed = now;
          if (dropped) gap = false;
        };
      },
    };
  }

  // frame() answers 'take' (transcribe so far), 'drop' (the owner goes on), 'end' (the text ends a sentence) or null.
  function pauses({take, finished}) {
    let silent = 0, more = 0, taken = false;
    return {
      frame(probability, {positiveSpeechThreshold: high, negativeSpeechThreshold: low}, ms, text = '') {
        // four voice-like frames after a take also mean the owner goes on
        if (probability >= high || (probability >= low && taken && ++more >= 4)) {
          const dropped = taken; silent = more = 0; taken = false; return dropped ? 'drop' : null;
        }
        if (probability >= low) return null;
        silent += ms;
        if (!taken && silent >= take) { taken = true; more = 0; return 'take'; }
        return taken && silent >= finished && /[.?!]["'”’)\]]*$/.test(text) ? 'end' : null;
      },
      untaken() { taken = false; },
    };
  }

  const phase = ({on, ending, connecting, hearing, speaking, thinking}) => !on ? 'off' : ending ? 'ending'
    : connecting ? 'connecting' : hearing ? 'hearing' : speaking ? 'speaking' : thinking ? 'thinking' : 'listening';
  function level(samples) {
    if (!samples?.length) return 0;
    const sum = samples.reduce((total, sample) => total + sample * sample, 0);
    return Math.min(1, Math.sqrt(Math.max(0, Math.sqrt(sum / samples.length) - 0.01) * 5));
  }

  return {SPEECH_MAX, HEARD_MAX, cut, speakable, fit, sentences, words, isEcho, isTail, isQuestion, lastHeard, replyLedger,
    pauses, phase, level};
})();
if (typeof module !== 'undefined') module.exports = onCallCallModel;
