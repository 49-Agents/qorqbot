// The views whose answers the change stream (js/events.js) keeps up to date: it sends what changed in each (js/differences.js). A
// difference is an optimisation: the polls go on, and a view that the stream does not feed is read after a change as ever.
// The answer a message led to is what the next readers of its path get (`pageStart.give`), so a view reads and paints in one way only.
const liveViews = (() => {
  const NAMES = ['attention-queue', 'signoffs', 'reply-notifications', 'reminders-due'];   // as in js/start.js
  const held = new Map();      // view -> {tag, data, keys}: what the start or the stream last brought, also while there is no stream
  const readers = new Map();   // view -> what runs when it changed
  let streaming = false;
  const tell = name => { for (const read of readers.get(name) || []) read(); };
  return {
    // While it is true the stream says what changed in the view, and nobody reads it because of a change event.
    fed: name => streaming && held.has(name),
    hold(views) { for (const [name, answer] of Object.entries(views)) held.set(name, answer); },
    on(name, read) { readers.set(name, [...readers.get(name) || [], read]); },
    query: () => `views=${NAMES.join(',')}&tags=${NAMES.map(name => encodeURIComponent(held.get(name)?.tag || '')).join(',')}`,
    stream(open) { streaming = open; },
    // False when the message starts from an answer that is not held: the stream has to begin again.
    receive(message) {
      const {view} = message;
      if (!NAMES.includes(view)) return true;
      const before = held.get(view), keys = message.keys || before?.keys;
      const next = message.void ? null : applyDifference(before, message, keys);
      if (next) { held.set(view, {...next, keys}); pageStart.give(view, next.data); } else held.delete(view);
      tell(view);
      return !!next || !!message.void;
    },
  };
})();
// The shared read of the due reminders is old before anybody reads what came.
liveViews.on('reminders-due', () => uiReads.invalidate('reminders-due'));
