// Bounded snapshots for read-only queries (never writes): a snapshot paints at once while a read refreshes it.
const uiReads = (() => {
  const slots = new Map();
  const clone = value => value == null ? value : structuredClone(value);
  const tell = slot => slot.listeners.forEach(listener => listener(clone(slot.data)));
  // Most recently used last; above 200 the oldest idle, unwatched one goes.
  function touch(key) {
    const slot = slots.get(key) || {data: null, at: 0, generation: 0, pending: null, listeners: new Set()};
    slots.delete(key);
    slots.set(key, slot);
    if (slots.size > 200) {
      for (const [other, {pending, listeners}] of slots) {
        if (pending || listeners.size || other === key) continue;
        slots.delete(other);
        break;
      }
    }
    return slot;
  }
  async function refresh(slot, loader) {
    const generation = slot.generation;
    try {
      await null; // the loader starts only after `pending` is set
      const data = await loader();
      if (generation !== slot.generation) throw Object.assign(new Error('Read superseded'), {name: 'AbortError'});
      Object.assign(slot, {data: clone(data), at: Date.now()});
      tell(slot);
      return data;
    } catch (error) {
      if (generation === slot.generation && (accessLost(error) || error.code === 'not_found')) {
        Object.assign(slot, {data: null, at: 0});
        tell(slot);
      }
      throw error;
    }
  }
  return {
    peek: key => clone(slots.get(key)?.data),
    subscribe(key, listener) {
      const {listeners} = touch(key);
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    read(key, loader, {maxAge = 12000, force = false} = {}) {
      const slot = touch(key);
      if (slot.pending) return slot.pending.then(clone);
      if (!force && slot.data !== null && Date.now() - slot.at < maxAge) return Promise.resolve(clone(slot.data));
      const run = slot.pending = refresh(slot, loader);
      const done = () => { if (slot.pending === run) slot.pending = null; };
      run.then(done, done);
      return run.then(clone);
    },
    invalidate(prefix = '', {drop = false} = {}) {
      slots.forEach((slot, key) => {
        if (!key.startsWith(prefix)) return;
        slot.generation++;
        Object.assign(slot, {at: 0, pending: null});
        if (!drop) return;
        slot.data = null;
        tell(slot);
      });
    },
  };
})();
onChange(['agents'], null, () => uiReads.invalidate('agent-roster'));
onChange(['jobs_routines'], null, () => uiReads.invalidate('reminders-due'), {now: true});
