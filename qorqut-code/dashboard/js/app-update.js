// The update view and actions use the same owner-only route.
const appUpdate = (() => {
  const POLL_MS = 1000, STALLED_MS = 15 * 60 * 1000;
  const read = async () => coreData(await api('/root/app-update'));
  const act = async action => coreData(await post('/root/app-update', {action}));
  const needsPoll = view => !!view?.supported && ['downloading', 'verifying', 'restarting', 'installing'].includes(view.phase);

  // Holds the update view without a DOM, and ignores answers older than a later request.
  function controller({read: get = read, act: send = act, onChange = () => {}, reload = () => location.reload(),
    now = Date.now, schedule = setTimeout, cancel = clearTimeout, delay = POLL_MS} = {}) {
    const state = {view: null, loading: false, pending: null, error: '', updating: false, stalled: false, version: ''};
    let timer = null, seq = 0, stopped = false, changedAt = 0, signature = null, reloaded = false;
    const emit = () => { if (!stopped) onChange(state); };
    const settle = () => {
      cancel(timer); timer = null;
      if (!stopped && !reloaded && !state.pending && (state.updating || needsPoll(state.view)))
        timer = schedule(() => refresh(), delay);
    };
    function begin(version) {
      if (!state.updating) { state.updating = true; state.stalled = false; changedAt = now(); signature = null; }
      if (version) state.version = version;
    }
    function update(next) {
      state.view = next;
      if (!next?.supported) { state.updating = false; state.stalled = false; return; }
      if (next.phase === 'restarting' || next.phase === 'installing')
        begin(next.install?.version || next.available?.version);
      if (!state.updating) return;
      const current = JSON.stringify(next);
      if (signature !== current) { signature = current; changedAt = now(); state.stalled = false; }
      if (!['restarting', 'installing'].includes(next.phase)) {
        if (next.last) {
          if (next.last.ok && !reloaded) { reloaded = true; reload(); }
          else if (!next.last.ok) { state.updating = false; state.stalled = false; }
        } else if (next.phase === 'idle' || next.phase === 'ready') {
          state.updating = false; state.stalled = false;
        }
      }
    }
    async function refresh() {
      if (stopped) return state.view;
      const mine = ++seq;
      state.loading = !state.view; emit();
      try {
        const next = await get();
        if (stopped || mine !== seq) return state.view;
        state.loading = false; update(next);
      } catch (_) {
        if (stopped || mine !== seq) return state.view;
        state.loading = false;
      }
      if (state.updating && now() - changedAt >= STALLED_MS) state.stalled = true;
      emit(); settle();
      return state.view;
    }
    async function run(action) {
      if (stopped || state.pending || !state.view?.supported) return state.view;
      ++seq; cancel(timer); timer = null;
      state.pending = action; state.error = '';
      if (action === 'restart') begin(state.view.available?.version);
      emit();
      try {
        const next = await send(action);
        ++seq;
        if (!stopped) update(next);
      } catch (error) {
        if (!stopped) {
          state.error = error?.serverMessage || error?.message || 'That did not work. Try again.';
          if (action === 'restart') { state.updating = false; state.stalled = false; }
        }
      } finally { state.pending = null; }
      emit(); settle();
      return state.view;
    }
    const stop = () => { stopped = true; ++seq; cancel(timer); timer = null; };
    return {state, refresh, run, stop};
  }

  let shared = null;
  const sharedController = () => shared || (shared = controller());
  const view = () => sharedController().state.view;

  return {read, act, needsPoll, controller, view};
})();
if (typeof module !== 'undefined') module.exports = appUpdate;
