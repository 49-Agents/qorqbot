const agentStart = (() => {
  const ROUTE = '/root/agent-trust';
  const read = async () => coreData(await api(ROUTE));
  const grant = async () => coreData(await post(ROUTE, {granted: true}));
  const consent = () => new Promise(resolve => {
    modal({
      title: 'Trust Qorqbot’s agent folders',
      width: 520,
      body: `<p>Claude Code asks before it works in a new folder. Allow this once, and it can open straight into the
          session in the folders Qorqbot prepares for its agents.</p>
          <p>Qorqbot will mark each agent’s own folder as trusted in Claude Code.</p>
          <p class="muted">Nothing else is trusted. Claude Code can still ask you about a larger folder around an agent,
          such as the git repository its folder sits in: Qorqbot does not answer that for you, and you decide in the terminal.
          Your other projects are not changed, and claude runs as usual anywhere outside an agent’s own folder.
          You can turn this off in Settings.</p>
          <div class="ferr" role="alert" hidden></div>`,
      onClose: () => resolve(null),
      actions: [
        {label: 'Not now', quiet: true, onClick: close => close()},
        {label: 'Allow', primary: true, async onClick(close, el) {
          const problem = el.querySelector('.ferr');
          try { resolve(await grant()); close(); }
          catch (failure) { problem.textContent = failure.message; problem.hidden = false; }
        }},
      ],
    });
  });
  return {read, consent};
})();
