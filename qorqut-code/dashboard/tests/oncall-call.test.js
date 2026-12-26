const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const model = require('../js/oncall-call-model.js');
const speakers = require('../js/oncall-call-speaker.js');

// What would be asked of `/speech` for one finished reply.
const spoken = pieces => pieces.flatMap(piece => model.sentences(piece)).map(sentence => sentence.say);
const said = text => spoken(model.cut(text, 0, true).pieces);
// The same reply arriving a few characters at a time: what gets said, and how much of the text each sentence had to wait for.
function written(text, step = 3) {
  const out = [];
  let from = 0;
  for (let length = step; from < text.length; length += step) {
    const done = length >= text.length;
    const {pieces, next} = model.cut(text.slice(0, length), from, done);
    from = next;
    out.push(...spoken(pieces).map(sentence => ({sentence, at: Math.min(length, text.length)})));
    if (done) break;
  }
  return out;
}

test('a reply is cut at sentence ends, not at abbreviations, decimals, times or addresses', () => {
  const text = 'Dr. Smith moved it to 3.5 hours, e.g. the call at 9:30 a.m. tomorrow. Write to ana.cruz@example.com. '
    + 'The U.S. office agreed. No. 5 is done? Yes! J. Doe will check… The rest waits.';
  const expected = ['Dr. Smith moved it to 3.5 hours, e.g. the call at 9:30 a.m. tomorrow.', 'Write to ana.cruz@example.com.',
    'The U.S. office agreed.', 'No. 5 is done?', 'Yes!', 'J. Doe will check…', 'The rest waits.'];
  assert.deepStrictEqual(said(text), expected);
  for (const step of [1, 2, 7]) assert.deepStrictEqual(written(text, step).map(item => item.sentence), expected, `step ${step}`);
  assert.deepStrictEqual(said('No. The task is still open.'), ['No.', 'The task is still open.']);
});

test('the first short sentence is ready as soon as the next word shows that it has ended', () => {
  const text = 'Yes. Ordubashy is working on the report now.';
  assert.deepStrictEqual(written(text, 1)[0], {sentence: 'Yes.', at: 'Yes. O'.length});
  // A question needs no look ahead.
  assert.deepStrictEqual(written('Send it? Say yes or no.', 1)[0], {sentence: 'Send it?', at: 'Send it? '.length});
});

test('list items are said one by one, without their marks and without cutting after the number', () => {
  const text = 'Three things:\n\n- **Invoice** is late\n- `report.py` failed\n\n1. Call the bank.\n2. Reply to Ana\n';
  const expected = ['Three things:', 'Invoice is late', 'report.py failed', '1. Call the bank.', '2. Reply to Ana'];
  assert.deepStrictEqual(said(text), expected);
  assert.deepStrictEqual(written(text, 2).map(item => item.sentence), expected);
});

test('markdown marks, addresses of links and code fences are not spoken', () => {
  const text = '## Status\nSee [the report. Final](https://example.com/a.b?x=1) or https://example.com/y. '
    + 'Run this:\n```sh\nrm -rf build. Now.\n```\n> Done, *mostly*. It costs 2*3 dollars.\n| Name | State |\n|---|---|\n| Ana | done |\n';
  const expected = ['Status', 'See the report. Final or link.', 'Run this:', 'Done, mostly.', 'It costs 2*3 dollars.', 'Name, State.', 'Ana, done.'];
  assert.deepStrictEqual(said(text), expected);
  assert.deepStrictEqual(written(text, 1).map(item => item.sentence), expected);
  // A fence that is still being written is waited for, and one never closed is left out.
  assert.deepStrictEqual(model.cut('Here.\n```\ncode. More.', 0, false).pieces, ['Here.']);
  assert.deepStrictEqual(said('Here.\n```\ncode. More.'), ['Here.']);
});

test('one request never carries more than 1000 characters, and nothing without a word is asked for', () => {
  const parts = said('word, '.repeat(600));
  assert.ok(parts.length >= 4 && parts.every(part => part.length <= model.SPEECH_MAX), parts.map(part => part.length).join());
  assert.strictEqual(parts.join(' '), 'word, '.repeat(600).trim());
  assert.deepStrictEqual(said('---\n\n**\n:)\n'), []);
});

test('an utterance is an echo only when it is four words or more and nearly all just said', () => {
  const spoken = ['I will send the invoice to Ana tomorrow.', 'Shall I send it?'];
  assert.strictEqual(model.isEcho('send the invoice to Ana tomorrow', spoken), true);
  assert.strictEqual(model.isEcho('I will send the invoice, to Anna tomorrow.', spoken), true);   // one word misheard
  assert.strictEqual(model.isEcho('Send it', spoken), false);                                     // too short to judge
  assert.strictEqual(model.isEcho('no, send it to Bob instead', spoken), false);
  assert.strictEqual(model.isEcho('the the the the', spoken), false);                             // said once, counted once
  assert.strictEqual(model.isEcho('send the invoice to Ana', []), false);
});

test('heard is the last words that were played, at most 300 characters and never half a word', () => {
  assert.strictEqual(model.lastHeard([{text: 'Shall I approve it?', fraction: 1}, {text: 'It goes to Ana Cruz today.', fraction: 0.5}]),
    'Shall I approve it? It goes to');
  assert.strictEqual(model.lastHeard([{text: 'Not one word of this.', fraction: 0}]), '');
  const long = model.lastHeard([{text: 'alpha bravo charlie delta '.repeat(30).trim(), fraction: 1}]);
  assert.ok(long.length <= 300 && /^(alpha|bravo|charlie|delta) /.test(long) && long.endsWith('delta'), long);
});

test('the phase follows what matters most', () => {
  const on = {on: true};
  assert.strictEqual(model.phase({}), 'off');
  assert.strictEqual(model.phase({...on, ending: true, connecting: true}), 'ending');
  assert.strictEqual(model.phase({...on, connecting: true, hearing: true}), 'connecting');
  assert.strictEqual(model.phase({...on, hearing: true, speaking: true}), 'hearing');
  assert.strictEqual(model.phase({...on, speaking: true, thinking: true}), 'speaking');
  assert.strictEqual(model.phase({...on, thinking: true}), 'thinking');
  assert.strictEqual(model.phase(on), 'listening');
});

test('loudness is 0 for silence and grows with the voice', () => {
  assert.strictEqual(model.level(new Float32Array(512)), 0);
  assert.strictEqual(model.level(null), 0);
  const tone = size => Float32Array.from({length: 512}, (_, i) => size * Math.sin(i / 3));
  assert.ok(model.level(tone(0.05)) > 0 && model.level(tone(0.05)) < model.level(tone(0.5)));
  assert.ok(model.level(tone(1)) <= 1);
});

// A sound output with a clock the test moves, and sentences that arrive when the test says so.
function rig() {
  const context = {currentTime: 0, destination: {}, state: 'running', sources: [],
    createBuffer: (_, length, rate) => ({duration: length / rate, getChannelData: () => ({set() {}})}),
    createBufferSource() {
      const source = {connect() {}, start(at) { this.at = at; }, stop() { this.stopped = true; }};
      context.sources.push(source);
      return source;
    },
    suspend: () => { context.state = 'suspended'; return Promise.resolve(); },
    resume: () => { context.state = 'running'; return Promise.resolve(); }};
  const asked = [];
  const request = (text, signal) => {
    let push;
    const body = new ReadableStream({start: controller => { push = controller; }});
    asked.push({text, signal, send: seconds => push.enqueue(new Uint8Array(Math.round(seconds * 24000) * 2)), end: () => push.close(),
      fail: () => push.error(new Error('The sound broke off.'))});
    return Promise.resolve({headers: new Headers({'X-Sample-Rate': '24000'}), body});
  };
  const sounds = [];
  const clock = {ms: 0};
  const speaker = speakers.create({context, request, onSound: () => sounds.push(context.currentTime), now: () => clock.ms});
  const tick = () => new Promise(resolve => setImmediate(resolve));
  // Move the clock and end what has finished playing by then.
  const at = async time => {
    context.currentTime = time;
    for (const source of context.sources) {
      if (!source.over && source.at + source.buffer.duration <= time) { source.over = true; source.onended?.(); }
    }
    await tick();
  };
  return {context, speaker, asked, sounds, tick, at, clock};
}

test('sentences are asked for one ahead and played in order', async () => {
  const {context, speaker, asked, sounds, tick, at} = rig();
  speaker.say({text: 'One.'}); speaker.say({text: 'Two.'}); speaker.say({text: 'Three.'});
  await tick();
  assert.deepStrictEqual(asked.map(item => item.text), ['One.', 'Two.']);
  assert.deepStrictEqual([speaker.busy(), speaker.speaking()], [true, false]);
  // The second arrives first: it waits for the first.
  asked[1].send(1); asked[1].end();
  await tick();
  assert.strictEqual(context.sources.length, 0);
  asked[0].send(0.5); await tick();
  assert.strictEqual(speaker.speaking(), true);
  asked[0].send(0.5); asked[0].end(); await tick();
  assert.deepStrictEqual(context.sources.map(source => Math.round(source.at * 100) / 100), [0.04, 0.54, 1.54]);  // a pause before the second sentence
  await at(1.1);
  assert.deepStrictEqual(asked.map(item => item.text), ['One.', 'Two.', 'Three.']);
  assert.strictEqual(sounds.length, 2);
  asked[2].send(0.5); asked[2].end(); await tick();
  await at(4);
  assert.deepStrictEqual([speaker.busy(), speaker.speaking()], [false, false]);
  assert.deepStrictEqual(speaker.spoken(), ['One.', 'Two.', 'Three.']);
});

test('pausing keeps the place; dropping stops the sound and the requests', async () => {
  const {context, speaker, asked, tick, at} = rig();
  speaker.say({text: 'Shall I approve the offer?'}); speaker.say({text: 'It goes to Ana today.'});
  await tick();
  asked[0].send(2); asked[0].end(); asked[1].send(2);
  await tick();
  await at(2.04 + 1);                                     // half way through the second sentence
  await speaker.pause();
  assert.strictEqual(context.state, 'suspended');
  const heard = model.lastHeard(speaker.played());
  assert.ok(heard.startsWith('Shall I approve the offer? It'), heard);
  assert.ok(!heard.includes('today'), heard);
  speaker.resume();
  assert.strictEqual(context.state, 'running');
  speaker.drop();
  assert.strictEqual(asked[1].signal.aborted, true);
  assert.strictEqual(context.sources.at(-1).stopped, true);
  assert.deepStrictEqual([speaker.busy(), speaker.speaking(), speaker.played()], [false, false, []]);
  // What was playing when it stopped can still come back as an echo.
  assert.deepStrictEqual(speaker.spoken(), ['Shall I approve the offer?', 'It goes to Ana today.']);
  speaker.say({text: 'Right.'});
  await tick();
  assert.strictEqual(asked.at(-1).text, 'Right.');
  speaker.close();
  speaker.say({text: 'Nothing after hang up.'});
  assert.strictEqual(speaker.busy(), false);
});

test('sentences that fail are not counted as played, and the ones behind them are still asked for', async () => {
  const {context, speaker, asked, tick, at} = rig(), played = [];
  for (const text of ['One.', 'Two.', 'Three.', 'Four.']) speaker.say({text}, () => played.push(text));
  await tick();
  asked[0].fail(); await tick();
  asked[1].send(0.5); await tick();
  asked[1].fail(); await tick();
  await at(1);                                            // what had arrived of the second is over
  assert.deepStrictEqual(asked.map(item => item.text), ['One.', 'Two.', 'Three.', 'Four.']);
  asked[2].fail(); await tick();
  asked[3].send(0.5); asked[3].end(); await tick();
  await at(context.currentTime + 1);
  assert.deepStrictEqual([played, speaker.busy()], [['Four.'], false]);

  // Both of those being made fail before either sounded.
  const second = rig();
  for (const text of ['One.', 'Two.', 'Three.']) second.speaker.say({text});
  await second.tick();
  second.asked[0].fail(); await second.tick();
  second.asked[1].fail(); await second.tick();
  assert.strictEqual(second.asked.length, 3);
});

test('the voice is asked for the rewritten sentence; a sentence counts as played only when all of it was', async () => {
  const sentence = model.sentences('It costs **$1,200**.', text => text.replace('$1,200', 'twelve hundred dollars'))[0];
  assert.deepStrictEqual(sentence, {text: 'It costs $1,200.', say: 'It costs twelve hundred dollars.'});
  const {speaker, asked, tick, at} = rig(), played = [];
  speaker.say(sentence, () => played.push('first'));
  speaker.say({text: 'Then this.'}, () => played.push('second'));
  await tick();
  assert.strictEqual(asked[0].text, sentence.say);
  asked[0].send(1); asked[0].end(); asked[1].send(1); asked[1].end();
  await tick();
  await at(0.5);
  assert.deepStrictEqual(played, []);
  await at(1.1);
  assert.deepStrictEqual(played, ['first']);
  speaker.drop();
  assert.deepStrictEqual(played, ['first']);
  // Either form of it can come back through the microphone.
  assert.ok(speaker.spoken().includes(sentence.text) && speaker.spoken().includes(sentence.say));
});

// The owner begins to speak at `began`; the message is sent later, against what has been written by then.
const reply = (ledger, key, at, {sentences = 1, done = true, text = 'Shall I approve it?'} = {}) =>
  ledger.written(key, {text, done, sentences}, at);

test('a reply counts as heard only once it is written in full and played to its end', () => {
  const ledger = model.replyLedger();
  assert.strictEqual(ledger.unheard(10), false);
  reply(ledger, 'a', 100);
  assert.strictEqual(ledger.unheard(200), true, 'waiting to be played, or being made into speech');
  ledger.played('a', 'Shall I approve it?', 300);
  assert.strictEqual(ledger.unheard(250), true, 'they began before its end');
  assert.strictEqual(ledger.unheard(350), false, 'they began after it');
  reply(ledger, 'b', 400, {done: false, text: 'I will read it.'});
  ledger.played('b', 'I will read it.', 500);
  assert.strictEqual(ledger.unheard(600), true, 'still being written, though all of it so far was played');
  assert.deepStrictEqual(ledger.partly(), ['I will read it.']);
  reply(ledger, 'b', 700, {done: true, sentences: 0, text: 'I will read it.'});
  assert.strictEqual(ledger.unheard(800), false);
});

test('a reply written only after they began counts against that message and not the next', () => {
  const ledger = model.replyLedger(), began = 100;
  reply(ledger, 'late', 200);
  ledger.played('late', 'Shall I approve it?', 300);
  assert.strictEqual(ledger.unheard(began), true);
  assert.strictEqual(ledger.unheard(400), false);
});

test('once a message has said so a reply counts no longer, unless more of it is written', () => {
  const ledger = model.replyLedger();
  reply(ledger, 'a', 100, {done: false, text: 'Let me'});
  const told = ledger.pending(150);
  assert.strictEqual(ledger.unheard(160), true, 'not before the message has arrived');
  told();
  assert.strictEqual(ledger.unheard(160), false);
  assert.strictEqual(ledger.unheard(120), true, 'an utterance begun before that still came too early');
  ledger.written('a', {text: 'Let me read it back.', done: true, muted: true}, 200);
  assert.strictEqual(ledger.unheard(300), true, 'written but never to be said');
  ledger.pending(300)();
  assert.strictEqual(ledger.unheard(400), false);
});

test('when the voice goes, what was open stays unheard until a message has said so; what follows waits for no sound', () => {
  const ledger = model.replyLedger();
  reply(ledger, 'a', 100);
  reply(ledger, 'b', 100, {done: false});
  ledger.unspeakable();
  reply(ledger, 'b', 300, {done: true, sentences: 0});
  assert.strictEqual(ledger.unheard(350), true, 'neither was heard');
  ledger.pending(360)();
  assert.strictEqual(ledger.unheard(400), false);
  reply(ledger, 'c', 500, {sentences: 0});
  assert.strictEqual(ledger.unheard(450), false, 'written without a voice');
});

test('after a dropped stream the next message says the owner may not have heard', () => {
  const ledger = model.replyLedger();
  ledger.missed();
  assert.strictEqual(ledger.unheard(100), true);
  ledger.pending(100)();
  assert.strictEqual(ledger.unheard(200), false);
});

// One sentence arriving in pieces of a tenth of a second, `speed` seconds of sound per second; answers how much of its
// sound had arrived when it started to play.
async function arrive(rigged, index, seconds, speed) {
  const {asked, context, tick, at, clock} = rigged, before = context.sources.length;
  let arrived = 0, startedWith = null;
  while (arrived < seconds - 1e-9) {
    asked[index].send(0.1); arrived += 0.1;
    await tick();
    if (startedWith === null && context.sources.length > before) startedWith = Math.round(arrived * 10) / 10;
    clock.ms += 100 / speed;
    await at(context.currentTime + 0.1 / speed);
  }
  asked[index].end();
  await tick();
  return startedWith;
}

test('a voice slower than it speaks is buffered so that a sentence has no gap inside it', async () => {
  const fast = rig();
  fast.speaker.say({text: 'x'.repeat(42)});                              // about 3 seconds
  await fast.tick();
  assert.strictEqual(await arrive(fast, 0, 3, 2), 0.5, 'the first sentence assumes real time: a sixth of it');
  await fast.at(10);
  fast.speaker.say({text: 'x'.repeat(42)});
  await fast.tick();
  assert.strictEqual(await arrive(fast, 1, 3, 2), 0.1, 'fast enough: with the first piece');

  const slow = rig();
  slow.speaker.say({text: 'x'.repeat(42)});
  await slow.tick();
  await arrive(slow, 0, 3, 0.5);
  await slow.at(30);
  const before = slow.context.sources.length;
  slow.speaker.say({text: 'x'.repeat(42)});
  await slow.tick();
  assert.strictEqual(await arrive(slow, 1, 3, 0.5), 1.8, 'half speed: more than half of it first');
  // From its start every piece follows the one before without a gap.
  const sources = slow.context.sources.slice(before);
  for (let i = 1; i < sources.length; i++) {
    assert.ok(Math.abs(sources[i].at - sources[i - 1].at - sources[i - 1].buffer.duration) < 1e-6, `gap before piece ${i}`);
  }
});

test('a question ends in a question mark, whatever closes after it', () => {
  for (const text of ['Now or later?', 'Say "yes or no?"', 'Send it (today?)']) assert.strictEqual(model.isQuestion(text), true, text);
  for (const text of ['Say yes or no.', 'Why? Because it is due.', '']) assert.strictEqual(model.isQuestion(text), false, text);
});

test('the tail of a read-back coming back is its own voice; a quick yes is not', () => {
  const said = ['Shall I approve it?'];
  for (const echo of ['approve it', 'It.', 'I approve it', 'shall I approve it?']) assert.strictEqual(model.isTail(echo, said), true, echo);
  for (const owner of ['yes', 'Yes, approve it.', 'no, wait', 'approve', '']) assert.strictEqual(model.isTail(owner, said), false, owner);
});

test('the sentence that just stopped counts as its tail for the output delay and 400 ms more', async () => {
  const {context, speaker, asked, tick, at, clock} = rig();
  context.outputLatency = 0.2;
  speaker.say({text: 'Shall I approve it?'});
  await tick();
  asked[0].send(1); asked[0].end(); await tick();
  assert.strictEqual(speaker.tail(), null);
  clock.ms = 1000; await at(1.1);
  assert.deepStrictEqual([speaker.speaking(), speaker.tail()], [false, ['Shall I approve it?']]);
  clock.ms = 1590;
  assert.ok(speaker.tail());
  clock.ms = 1610;
  assert.strictEqual(speaker.tail(), null);
});

test('a long first sentence is begun at its first comma or dash, while it is still being written', () => {
  const long = 'I looked at the two decisions waiting for you, one about the invoice and one about the offer, and both can wait. '
    + 'The second sentence, which is also long enough to be cut if it came first, is said as one piece.';
  const expected = ['I looked at the two decisions waiting for you,', 'one about the invoice and one about the offer, and both can wait.',
    'The second sentence, which is also long enough to be cut if it came first, is said as one piece.'];
  assert.deepStrictEqual(said(long), expected);
  const heard = written(long, 1);
  assert.deepStrictEqual(heard.map(item => item.sentence), expected);
  assert.strictEqual(heard[0].at, 81, 'as soon as it is known to be long');
  assert.deepStrictEqual(said('Yes, I will send it.'), ['Yes, I will send it.']);
  const dash = 'Ordubashy has finished the quarterly report for Ana Cruz — the numbers were checked twice against the accounts.';
  assert.strictEqual(said(dash)[0], 'Ordubashy has finished the quarterly report for Ana Cruz —');
  // A number's comma is no place to cut.
  assert.strictEqual(said('The total for the whole of the last quarter across every account came to 1,200,000 dollars in the end.').length, 1);
});

test('a pause is transcribed early, dropped when the owner goes on, and ends sooner after a finished sentence', () => {
  const at = {positiveSpeechThreshold: 0.5, negativeSpeechThreshold: 0.35};
  const run = (watch, probability, frames, text) => Array.from({length: frames}, () => watch.frame(probability, at, 32, text));
  const watch = model.pauses({take: 300, finished: 450});
  assert.deepStrictEqual(run(watch, 0.9, 20).filter(Boolean), []);
  assert.strictEqual(run(watch, 0.1, 10).indexOf('take'), 9, 'after 300 ms');
  assert.deepStrictEqual(run(watch, 0.9, 1), ['drop']);
  assert.strictEqual(run(watch, 0.1, 10).indexOf('take'), 9, 'and again at the next pause');
  assert.deepStrictEqual(run(watch, 0.1, 10, 'send it to').filter(Boolean), [], 'not finished: the detector ends it later');
  assert.strictEqual(watch.frame(0.1, at, 32, 'Send it to Ana.'), 'end');
  // A finished sentence known early ends at 450 ms of silence, not before.
  const soon = model.pauses({take: 300, finished: 450});
  run(soon, 0.9, 5);
  assert.strictEqual(run(soon, 0.1, 20, 'Yes.').indexOf('end'), 14);
  // Something voice-like that goes on means there is more to it.
  const mumble = model.pauses({take: 300, finished: 450});
  run(mumble, 0.1, 10);
  assert.deepStrictEqual(run(mumble, 0.4, 4), [null, null, null, 'drop']);
});

test('the call knows a recording composer by the names voice-input.js gives its button', () => {
  const read = file => fs.readFileSync(path.join(__dirname, '..', 'js', file), 'utf8');
  const [, name, state] = /querySelector\?\.\('\.([\w-]+)\[data-state="(\w+)"\]'\)/.exec(read('oncall-call.js'));
  const composer = read('voice-input.js');
  assert.match(composer, new RegExp(`button\\.className = '${name}[ ']`));
  assert.match(composer, /button\.dataset\.state = state;/);
  assert.match(composer, new RegExp(`state = '${state}'; paint\\(\\)`));
});

// The page's call (`oncall-call.js`) on stand-ins for the browser and the server, with a clock the test moves. Detection
// loads when the test says so.
function callPage() {
  let now = 0, timers = 0, ear = null, loaded = null;
  const intervals = new Map(), posts = [];
  const ok = data => ({status: 'ok', data});
  const track = {enabled: true, addEventListener() {}, stop() {}};
  const media = {getTracks: () => [track], getAudioTracks: () => [track]};
  class Context {
    constructor() { Object.assign(this, {currentTime: 0, destination: {}, outputLatency: 0}); }
    resume() { return Promise.resolve(); }
    close() { return Promise.resolve(); }
    createOscillator() { return {frequency: {}, connect() {}, start() {}, stop() {}}; }
    createGain() { return {gain: {setValueAtTime() {}, linearRampToValueAtTime() {}}, connect() {}}; }
  }
  const sandbox = {
    console, setTimeout, clearTimeout, AbortController, Math, performance: {now: () => now},
    setInterval: run => { intervals.set(++timers, run); return timers; }, clearInterval: id => intervals.delete(id),
    onCallCallModel: model, onCallSpeaker: speakers, onCallSpoken: text => text,
    AudioContext: Context, EventSource: class { addEventListener() {} close() {} },
    navigator: {mediaDevices: {getUserMedia: async () => media}},
    document: {createElement: () => ({}), head: {append: script => setImmediate(() => script.onload())}},
    window: {isSecureContext: true, addEventListener() {}, vad: {MicVAD: {new: options => new Promise(resolve => {
      loaded = () => {
        ear = options;
        resolve({frameProcessor: {options: {}}, setOptions() {}, pause: async () => {}, start: async () => {},
          destroy: async () => {}});
      };
    })}}},
    voiceInputModel: {canRecord: () => true, microphoneProblem: () => ''}, openRouterStatus: async () => 'ready',
    api: async () => ok({}),
    post: async path => { posts.push(path); return ok(path.endsWith('/start') ? {session: {id: 's1'}} : {}); },
    coreData: result => result.data, evUrl: path => path,
  };
  vm.createContext(sandbox);
  vm.runInContext(`${fs.readFileSync(path.join(__dirname, '../js/oncall-call.js'), 'utf8')}\n;globalThis.call = onCallCall;`, sandbox);
  const settled = () => new Promise(resolve => setTimeout(resolve, 20));
  return {
    call: sandbox.call, settled,
    alive: () => posts.filter(one => one.endsWith('/alive')).length,
    // The start takes several turns of the event loop, which a fixed wait does not cover on a loaded machine.
    async started() {
      for (let i = 0; i < 500 && !(loaded && posts.some(one => one.endsWith('/alive'))); i++) await settled();
    },
    timers: () => intervals.size,
    async pass(seconds) { for (let i = 0; i < seconds; i++) { now += 1000; for (const run of [...intervals.values()]) run(); } await settled(); },
    async detection() { loaded(); await settled(); },
    async frame() { ear.onFrameProcessed({isSpeech: 0}, new Float32Array(512)); await settled(); },
  };
}

test('the page says it is there while detection still loads, until the first frame and for two minutes at most', async () => {
  const page = callPage();
  void page.call.start({});
  await page.started();
  assert.strictEqual(page.alive(), 1);                 // as soon as the start has answered
  await page.pass(30);
  assert.strictEqual(page.alive(), 7);                 // every 5 seconds
  await page.pass(200);
  assert.strictEqual(page.alive(), 24);                // the last before two minutes were over
  assert.strictEqual(page.timers(), 0);
  await page.call.hangUp();

  const heard = callPage();
  void heard.call.start({});
  await heard.started();
  await heard.detection();
  await heard.pass(10);
  assert.strictEqual(heard.alive(), 3);
  await heard.frame();
  const sent = heard.alive();
  assert.strictEqual(heard.timers(), 0);               // from here on the frames say it
  await heard.pass(20);
  assert.strictEqual(heard.alive(), sent);
  await heard.frame();
  assert.strictEqual(heard.alive(), sent + 1);
  await heard.call.hangUp();

  const left = callPage();
  void left.call.start({});
  await left.started();
  await left.call.hangUp();
  assert.strictEqual(left.timers(), 0);
});
