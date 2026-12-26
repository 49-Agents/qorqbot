const $ = (s, el = document) => el.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const embeddedAgentPane = new URLSearchParams(location.search).has('agent-pane-embed');
const ls = (k, v) => {
  try {
    // An embedded page must not replace the surrounding app's last route.
    if (embeddedAgentPane && ['workspace-route', 'global-tab', 'tab', 'context-tab', 'tasks', 'tview'].includes(k)) k = 'agent-pane:' + k;
    return v === undefined ? localStorage.getItem(k) : localStorage.setItem(k, v);
  } catch (_) { return null; }
};
const COLORS = { red: "#b5482b", amber: "#c8912a", green: "#4d6b53", teal: "#3f7f7a", blue: "#3d5a80", plum: "#7a4f7a", ink: "#f5f0e8" };
// lucide-style icons an agent can pick; inner markup of a 24x24 stroke viewBox. Key order is the picker's order.
const AICONS = {
  list: '<path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/>',
  mail: '<rect width="20" height="16" x="2" y="4" rx="2"/><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/>',
  flag: '<path d="M5 21V3m0 1c5-4 9 4 14 0v10c-5 4-9-4-14 0"/>',
  triangle: '<path d="M12 3 22 21H2Z"/>',
  circle: '<circle cx="12" cy="12" r="9"/>',
  square: '<rect x="3" y="3" width="18" height="18" rx="1"/>',
  lightbulb: '<path d="M9 18h6M10 21h4M8.5 14.5a6 6 0 1 1 7 0c-.9.7-1.5 1.5-1.5 3.5h-4c0-2-.6-2.8-1.5-3.5Z"/>',
  archive: '<rect x="3" y="3" width="18" height="4" rx="1"/><path d="M5 7v13h14V7M10 11h4"/>',
  paperclip: '<path d="m21 11-9 9a6 6 0 0 1-8-8L14 2a4 4 0 0 1 6 6L10 18a2 2 0 0 1-3-3l9-9"/>',
  "share-2": '<circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><path d="m8.6 10.5 6.8-4M8.6 13.5l6.8 4"/>',
  "refresh-cw": '<path d="M3 12a9 9 0 0 1 15.36-6.36L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-15.36 6.36L3 16"/><path d="M8 16H3v5"/>',
  "arrow-left": '<path d="m12 19-7-7 7-7"/><path d="M5 12h14"/>',
  bot: '<path d="M12 8V4H8"/><rect width="16" height="12" x="4" y="8" rx="2"/><path d="M2 14h2"/><path d="M20 14h2"/><path d="M15 13v2"/><path d="M9 13v2"/>',
  hand: '<path d="M18 11V6a2 2 0 0 0-4 0v5"/><path d="M14 10V4a2 2 0 0 0-4 0v6"/><path d="M10 10V5a2 2 0 0 0-4 0v8"/><path d="M6 9a2 2 0 0 0-4 0v5c0 4.4 3.6 8 8 8h2c4.4 0 8-3.6 8-8v-3a2 2 0 0 0-4 0Z"/>',
  brain: '<path d="M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.77 4 4 0 0 0 .556 6.588A4 4 0 1 0 12 18Z"/><path d="M12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.77 4 4 0 0 1-.556 6.588A4 4 0 1 1 12 18Z"/><path d="M15 13a4.5 4.5 0 0 1-3-4 4.5 4.5 0 0 1-3 4"/><path d="M17.599 6.5a3 3 0 0 0 .399-1.375"/><path d="M6.003 5.125A3 3 0 0 0 6.401 6.5"/><path d="M3.477 10.896a4 4 0 0 1 .585-.396"/><path d="M19.938 10.5a4 4 0 0 1 .585.396"/><path d="M6 18a4 4 0 0 1-1.967-.516"/><path d="M19.967 17.484A4 4 0 0 1 18 18"/>',
  sparkles: '<path d="M9.937 15.5A2 2 0 0 0 8.5 14.063l-6.135-1.582a.5.5 0 0 1 0-.962L8.5 9.936A2 2 0 0 0 9.937 8.5l1.582-6.135a.5.5 0 0 1 .963 0L14.063 8.5A2 2 0 0 0 15.5 9.937l6.135 1.581a.5.5 0 0 1 0 .964L15.5 14.063a2 2 0 0 0-1.437 1.437l-1.582 6.135a.5.5 0 0 1-.963 0z"/><path d="M20 3v4"/><path d="M22 5h-4"/><path d="M4 17v2"/><path d="M5 18H3"/>',
  zap: '<path d="M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02A1 1 0 0 0 11 14z"/>',
  rocket: '<path d="M4.5 16.5c-1.5 1.26-2 5-2 5s3.74-.5 5-2c.71-.84.7-2.13-.09-2.91a2.18 2.18 0 0 0-2.91-.09z"/><path d="m12 15-3-3a22 22 0 0 1 2-3.95A12.88 12.88 0 0 1 22 2c0 2.72-.78 7.5-6 11a22.35 22.35 0 0 1-4 2z"/><path d="M9 12H4s.55-3.03 2-4c1.62-1.08 5 0 5 0"/><path d="M12 15v5s3.03-.55 4-2c1.08-1.62 0-5 0-5"/>',
  flame: '<path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z"/>',
  ghost: '<path d="M9 10h.01"/><path d="M15 10h.01"/><path d="M12 2a8 8 0 0 0-8 8v12l3-3 2.5 2.5L12 19l2.5 2.5L17 19l3 3V10a8 8 0 0 0-8-8z"/>',
  cat: '<path d="M12 5c.67 0 1.35.09 2 .26 1.78-2 5.03-2.84 6.42-2.26 1.4.58-.42 7-.42 7 .57 1.07 1 2.24 1 3.44C21 17.9 16.97 21 12 21s-9-3-9-7.56c0-1.25.5-2.4 1-3.44 0 0-1.89-6.42-.5-7 1.39-.58 4.72.23 6.5 2.23A9.04 9.04 0 0 1 12 5z"/><path d="M8 14v.5"/><path d="M16 14v.5"/><path d="M11.25 16.25h1.5L12 17Z"/>',
  dog: '<path d="M11.25 16.25h1.5L12 17Z"/><path d="M16 14v.5"/><path d="M4.42 11.247A13.152 13.152 0 0 0 4 14.556C4 18.728 7.582 21 12 21s8-2.272 8-6.444c0-1.061-.162-2.2-.493-3.309"/><path d="M8 14v.5"/><path d="M15.997 12.44a3 3 0 0 1 2.526 3.026"/><path d="M8.003 12.44A3 3 0 0 0 5.477 15.466"/><path d="M18.5 8a2.5 2.5 0 0 0-2.5-2.5V4a2 2 0 0 0-2-2h-4a2 2 0 0 0-2 2v1.5A2.5 2.5 0 0 0 5.5 8"/>',
  bird: '<path d="M16 7h.01"/><path d="M3.4 18H12a8 8 0 0 0 8-8V7a4 4 0 0 0-7.28-2.3L2 20"/><path d="m20 7 2 .5-2 .5"/><path d="M10 18v3"/><path d="M14 17.75V21"/><path d="M7 18a6 6 0 0 0 3.84-10.61"/>',
  fish: '<path d="M6.5 12c.94-3.46 4.94-6 8.5-6 3.56 0 6.06 2.54 7 6-.94 3.47-3.44 6-7 6s-7.56-2.53-8.5-6Z"/><path d="M18 12v.5"/><path d="M16 17.93a9.77 9.77 0 0 1 0-11.86"/><path d="M7 10.67C7 8 5.58 5.97 2.73 5.5c-1 1.5-1 5 .23 6.5-1.24 1.5-1.24 5-.23 6.5C5.58 18.03 7 16 7 13.33"/><path d="M10.46 7.26C10.2 5.88 9.17 4.24 8 3h5.8a2 2 0 0 1 1.98 1.67l.23 1.4"/><path d="m16.01 17.93-.23 1.4A2 2 0 0 1 13.8 21H9.5a5.96 5.96 0 0 0 1.49-3.98"/>',
  bug: '<rect width="8" height="14" x="8" y="6" rx="4"/><path d="m19 7-3 2"/><path d="m5 7 3 2"/><path d="m19 19-3-2"/><path d="m5 19 3-2"/><path d="M20 13h-4"/><path d="M4 13h4"/><path d="m10 4 1 2"/><path d="m14 4-1 2"/>',
  cpu: '<rect width="16" height="16" x="4" y="4" rx="2"/><rect width="6" height="6" x="9" y="9" rx="1"/><path d="M15 2v2"/><path d="M15 20v2"/><path d="M2 15h2"/><path d="M2 9h2"/><path d="M20 15h2"/><path d="M20 9h2"/><path d="M9 2v2"/><path d="M9 20v2"/>',
  terminal: '<polyline points="4 17 10 11 4 5"/><line x1="12" x2="20" y1="19" y2="19"/>',
  code: '<polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/>',
  "pen-tool": '<path d="M15.707 21.293a1 1 0 0 1-1.414 0l-1.586-1.586a1 1 0 0 1 0-1.414l5.586-5.586a1 1 0 0 1 1.414 0l1.586 1.586a1 1 0 0 1 0 1.414z"/><path d="m18 13-1.375-6.874a1 1 0 0 0-.746-.776L3.235 2.028a1 1 0 0 0-1.207 1.207L5.35 15.879a1 1 0 0 0 .776.746L13 18"/><path d="m2.3 2.3 7.286 7.286"/><circle cx="11" cy="11" r="2"/>',
  megaphone: '<path d="m3 11 18-5v12L3 14v-3z"/><path d="M11.6 16.8a3 3 0 1 1-5.8-1.6"/>',
  calculator: '<rect width="16" height="20" x="4" y="2" rx="2"/><line x1="8" x2="16" y1="6" y2="6"/><line x1="16" x2="16" y1="14" y2="18"/><path d="M16 10h.01"/><path d="M12 10h.01"/><path d="M8 10h.01"/><path d="M12 14h.01"/><path d="M8 14h.01"/><path d="M12 18h.01"/><path d="M8 18h.01"/>',
  "chart-column": '<path d="M3 3v16a2 2 0 0 0 2 2h16"/><path d="M18 17V9"/><path d="M13 17V5"/><path d="M8 17v-3"/>',
  database: '<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5V19A9 3 0 0 0 21 19V5"/><path d="M3 12A9 3 0 0 0 21 12"/>',
  search: '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
  globe: '<circle cx="12" cy="12" r="10"/><path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20"/><path d="M2 12h20"/>',
  shield: '<path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z"/>',
  wrench: '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/>',
};
const aicon = (name, colorHex, sizePx) => `<svg class="ai" width="${sizePx}" height="${sizePx}" viewBox="0 0 24 24" fill="none" stroke="${colorHex}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${AICONS[name]}</svg>`;
const QORQBOT_AGENT_COLORS = {ordubashy:'#ffffff', 'learning-applier':'#9063c8'};
const TINY_SPIRIT_PALETTE = ['#448bc6', '#4b9b75', '#ba7253', '#8e70b6', '#529697'];
const TINY_SPIRIT_BODIES = [
  '<path d="M12 2 C6 1 2 6 2 12 C2 18 6 22 12 22 C19 22 22 17 22 11 C22 5 18 1 12 2 Z"/>',
  '<path d="M12 1 C6 1 3 6 3 13 V18 Q3 22 7 22 H17 Q21 22 21 18 V13 C21 6 18 1 12 1 Z"/>',
  '<rect x="1" y="4" width="22" height="16" rx="8"/>'
];
function qorqbotSeedHash(key) {
  let hash = 2166136261;
  for (const char of String(key ?? '')) hash = Math.imul(hash ^ char.charCodeAt(0), 16777619) >>> 0;
  return hash;
}
function qorqbotAgentColor(m) {
  const role = m?.role?.id || m?.role_id || m?.kind, fixed = QORQBOT_AGENT_COLORS[role];
  if (fixed) return fixed;
  if (m?.seed == null && role !== 'session' && role !== 'global-worker') return null;
  const key = m?.seed ?? m?.agent_id ?? m?.id ?? m?.principal_id ?? m?.display_name ?? m?.name ?? 'worker';
  return TINY_SPIRIT_PALETTE[qorqbotSeedHash(key) % TINY_SPIRIT_PALETTE.length];
}
const QORQBOT_BODIES = { round: 'M31 86 C31 60 52 37 79 37 C106 36 129 59 130 86 C131 113 109 136 81 136 C54 137 31 115 31 86 Z' };
const QORQBOT_MUSTACHES = { classic: 'M91 101 C86 96 82 97 75 101 C64 107 54 103 53 90 C46 108 58 120 73 115 C82 113 88 108 91 105 C95 108 101 113 109 114 C123 117 134 106 127 89 C126 102 117 106 107 101 C100 97 96 96 91 101 Z' };
function qorqbotAgentVariant(m) {
  const role = m?.role?.id || m?.role_id || m?.kind, mustache = 'classic';
  if (role === 'ordubashy') return {body: 'round', mustache, eyeOffset: -10, featureColor: '#000'};
  return {body: role === 'learning-applier' ? 'brain' : 'round', mustache};
}
function qorqbotLearningGlyph(color, size) {
  const lens = x => `<g class="qorqbot-eye"><ellipse cx="${x}" cy="85" rx="4" ry="7"/></g>`;
  return `<svg class="ai qorqbot-agent" width="${size}" height="${size}" viewBox="25 30 110 112" aria-hidden="true" focusable="false">
    <path class="qorqbot-brain" fill="${color}" d="M80 45 C66 32 47 39 44 55 C27 56 24 76 35 87 C25 105 40 125 58 123 C67 136 82 134 86 124 C103 134 122 120 121 105 C138 94 132 73 119 67 C119 47 99 34 80 45 Z"/>
    <g fill="none" stroke="#dac4f4" stroke-opacity=".65" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round">
      <path d="M80 45 C74 53 82 60 78 66"/>
    </g>
    <g transform="rotate(-7 81 89)">
      <g fill="#fff">${lens(61)}${lens(103)}</g>
      <g class="qorqbot-glasses" fill="none" stroke="#30233f" stroke-width="4.5" stroke-linecap="round" stroke-linejoin="round">
        <rect x="44" y="72" width="34" height="28" rx="10"/><rect x="86" y="72" width="34" height="28" rx="10"/>
        <path d="M78 82 Q82 78 86 82 M37 77 L44 79 M120 79 L127 76"/>
      </g>
    </g>
  </svg>`;
}
// A wider view box than the other faces, so it draws a little smaller at the same size.
function qorqbotWatcherGlyph(size) {
  return `<svg class="ai qorqbot-agent qorqbot-watcher" width="${size}" height="${size}" viewBox="15.5 20.5 129 131" aria-hidden="true" focusable="false">
    <ellipse cx="80" cy="86" rx="36" ry="51" fill="#fff"/>
    <g fill="#000">
      <g transform="translate(80 65) rotate(-12) scale(1.15)"><g class="qorqbot-eye"><path d="M0 -12 C8 -7 8 7 0 12 C-8 7 -8 -7 0 -12 Z"/></g></g>
      <path transform="translate(80 100) scale(.69) translate(-91 -103)" d="${QORQBOT_MUSTACHES.classic}"/>
    </g>
  </svg>`;
}
function qorqbotAgentGlyph(color, size, variant = {body: 'round', mustache: 'classic'}) {
  const body = variant.body, mustache = variant.mustache;
  if (body === 'brain') return qorqbotLearningGlyph(color, size);
  const eye = (place, d) => `<g transform="translate(${place}) rotate(-12)"><g class="qorqbot-eye"><path d="${d}"/></g></g>`;
  return `<svg class="ai qorqbot-agent" width="${size}" height="${size}" viewBox="25 30 110 112" aria-hidden="true" focusable="false">
    <path fill="${color}" d="${QORQBOT_BODIES[body] || QORQBOT_BODIES.round}"/>
    <g transform="${body === 'round' ? '' : 'translate(79 85) scale(.84) translate(-100 -79)'}">
    <g fill="#000" transform="translate(${variant.eyeOffset || 0} 0) rotate(-22 80 86)">
      ${eye('90 73', 'M0 -12 C8 -7 8 7 0 12 C-8 7 -8 -7 0 -12 Z')}
      ${eye('116.5 72', 'M0 -10.5 C6 -6 6 6 0 10.5 C-6 6 -6 -6 0 -10.5 Z')}
    </g>
    <g fill="#000" transform="translate(5 0) rotate(-22 80 86)"><path transform="translate(91 103) scale(${mustache === 'classic' ? .65 : .58}) translate(-91 -103)" d="${QORQBOT_MUSTACHES[mustache] || QORQBOT_MUSTACHES.classic}"/></g>
    </g>
  </svg>`;
}
function tinySpiritGlyph(meta, size = 18) {
  const color = qorqbotAgentColor(meta) || '#448bc6';
  const body = TINY_SPIRIT_BODIES[qorqbotSeedHash(meta?.seed ?? meta?.agent_id ?? meta?.id) % TINY_SPIRIT_BODIES.length];
  const px = Number(size) || 18;
  const eye = x => `<g class="qorqbot-eye"><ellipse cx="${x}" cy="12" rx="1.4" ry="2.6"/></g>`;
  return `<svg class="ai qorqbot-agent qorqbot-spirit" width="${px}" height="${px}" viewBox="0 0 24 24" aria-hidden="true" focusable="false">`
    + `<g fill="${color}">${body}</g><g fill="#fff">${eye(8.5)}${eye(15.5)}</g></svg>`;
}
const agentRole = m => m?.role?.id || m?.role_id || m?.kind;
const primaryAgent = m => ['ordubashy', 'learning-applier'].includes(agentRole(m));
const agentGlyph = (m, size, seed) => {
  // The saved profile wins over what the caller carries, which may be only an id or stale activity data.
  const saved = globalAgentProfile(m?.agent_id || m?.principal_id);
  m = {...m, ...m?.presentation, ...saved, ...(seed != null ? {seed} : null)};
  const role = agentRole(m), mascot = QORQBOT_AGENT_COLORS[role];
  if (role === 'watcher') return qorqbotWatcherGlyph(size);
  if (role === 'session' || role === 'global-worker' || (m.seed != null && !mascot)) return tinySpiritGlyph(m, size);
  if (mascot) return qorqbotAgentGlyph(mascot, size, qorqbotAgentVariant(m));
  return aicon(AICONS[m.icon || null] ? m.icon : 'bot', 'currentColor', size);
};

// Global profiles by id, also naming the creators of project tasks: names alone repeat across scopes.
let globalAgentProfiles = [];
let globalAgentProfilesRequest;
function loadGlobalAgentProfiles() {
  globalAgentProfilesRequest ||= uiReads.read('agent-roster', () => api('/root/agents')).then(response => {
    const {agents} = coreData(response);
    if (!Array.isArray(agents)) throw new Error('Global agent profiles unavailable');
    return globalAgentProfiles = agents;
  }).finally(() => { globalAgentProfilesRequest = null; });
  return globalAgentProfilesRequest;
}
function globalAgentProfile(id) {
  const agent = id && globalAgentProfiles.find(a => a.agent_id === id || a.principal_id === id);
  return agent ? {...agent, ...agent.presentation} : null;
}

// An embedded pane adds no history entries: stepping back through them would reload the framed app shell.
function routeTo(hash) {
  const target = hash.startsWith('#') ? hash : '#' + hash;
  if (!embeddedAgentPane) { location.hash = target; return; }
  if (location.hash === target) return;
  history.replaceState(null, '', location.pathname + location.search + target);
  window.dispatchEvent(new HashChangeEvent('hashchange'));
  const context = '#/global/context/';
  if (target.startsWith(context)) agentWorkspaceReportParent({route: target.slice(context.length)});
}

// lazy: renderers come from scripts loaded after this one.
function identityAvatar(kind, name, meta = {}, label = name, tooltip = false) {
  const content = kind === 'agent' ? agentGlyph(meta, 14)
    : kind === 'person' ? '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/></svg>'
    : esc(kind === 'founder' ? 'A' : kind === 'project' ? String(name || '·').charAt(0).toUpperCase() : '?');
  return `<span class="identity-avatar identity-${kind}" role="img" ${tooltip ? `title="${esc(label || name)}"` : ''} aria-label="${esc(label || name || 'Unknown identity')}">${content}</span>`;
}

// Task/signoff scope identity: a project's name, or one globe for Global.
function taskProjectLabel(name, global = false) {
  if (global) return '<span class="identity-avatar identity-global" role="img" aria-label="Global" title="Global"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><circle cx="12" cy="12" r="9"/><ellipse cx="12" cy="12" rx="4" ry="9"/><path d="M3 12h18"/></svg></span>';
  const full = String(name || 'Unknown project'), chars = [...full];
  const text = chars.length > 15 ? chars.slice(0, 14).join('') + '…' : full;
  return `<span class="project-label identity-project" title="${esc(full)}">${esc(text)}</span>`;
}

const NAV_PROGRESS_ICON = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M9 18h6m-5 3h4M9 15c0-2-3-3-3-7a6 6 0 0 1 12 0c0 4-3 5-3 7H9Z"/></svg>';
const NAV_SETTINGS_ICON = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"/><circle cx="12" cy="12" r="3"/></svg>';

const TABS = { tasks: c => renderProjectTasks(c), context: c => renderContext(c),
  progress: c => renderProjectProgress(c), settings: c => renderSettings(c) };
let tab0 = ls("tab");
const contextTab0 = {tables: "_tables"}[tab0];
if (contextTab0) tab0 = "context";
const state = { scope: "project", globalTab: "agents", project: null, projects: [], tab: TABS[tab0] ? tab0 : "tasks", ctx: contextTab0 || null };
// url -> {etag, body} of GET reads, LRU; emptied on a change of project or scope.
const ETAG_CACHE_MAX = 200;
const etagCache = new Map();
// Concurrent GETs without options share one wire response, never the parsed JSON.
const apiReadFlights = new Map();
let apiReadGeneration = 0;
// Re-inserting keeps the Map in use order.
function etagCacheTouch(key, entry) {
  etagCache.delete(key);
  etagCache.set(key, entry);
  if (etagCache.size > ETAG_CACHE_MAX) etagCache.delete(etagCache.keys().next().value);
}
function clearEtagCache() { etagCache.clear(); apiReadFlights.clear(); apiReadGeneration++; }
// The changes this page knows of: every change event (js/events.js) and every write of its own, as it leaves and as it returns.
// A read made ahead of its use is void after a change of a kind it shows (`dataChangedSince` the count at which it began), and a
// read that began before a change is not shared with one that begins after it.
// `kinds`, `project` (an id) and `scopes` (kind -> where it changed: ids of projects, 'global') are those of the change event; without
// kinds, or with '*', anything may have changed.
let dataChanges = 0;
const dataChangedAt = new Map();   // kind, and kind + project -> the count at its last change
function dataChanged(kinds = null, project = null, scopes = null) {
  const all = !kinds?.length || kinds.includes('*');
  dataChanges++;
  for (const kind of all ? ['*'] : kinds) {
    dataChangedAt.set(kind, dataChanges);
    for (const where of scopes?.[kind] || [project]) dataChangedAt.set(`${kind} ${where === 'global' ? '' : where ?? ''}`, dataChanges);
  }
  apiReadFlights.clear();
  if (typeof pageStart !== 'undefined') pageStart.drop(all ? null : kinds);
}
// Whether one of `kinds` changed after the count `began`, in `project` or without a project (null: only without; undefined: in any).
function dataChangedSince(began, kinds, project) {
  const after = key => (dataChangedAt.get(key) || 0) > began;
  return after('*') || kinds.some(kind => project === undefined ? after(kind) : after(`${kind} `) || after(`${kind} ${project ?? ''}`));
}
// Operations are asked by POST; these only read.
const API_READS = /\/operations\/\w+_(list|get|search|types|view|history|overview)$/;
// The kinds that a write of this page changes, where its name says so. A chat's read mark moves only what the replies show. Any
// other write may change anything, but the size of a terminal is no data.
const API_WRITES = [[/\/operations\/tasks_\w+$/, ['tasks', 'signoffs', 'timeline']], [/\/operations\/timeline_\w+$/, ['timeline']],
  [/\/operations\/schedules_\w+$/, ['jobs_routines', 'schedules']], [/\/agents\/[^/]+\/chat\/read$/, ['attention']]];
const cloneJson = x => typeof structuredClone === "function" ? structuredClone(x) : JSON.parse(JSON.stringify(x));
// A read may find its answer among the parts of the page's start (js/start.js), by its path or by the name of the `part`.
const api = async (p, opt = {}, part = null) => {
  const url = "/api" + p;
  const method = (opt.method || "GET").toUpperCase(), isGet = method === "GET";
  const cached = isGet ? etagCache.get(url) : null;
  const generation = apiReadGeneration;
  // A read older than clearEtagCache stores nothing.
  const remember = entry => { if (generation === apiReadGeneration) etagCacheTouch(url, entry); };
  const writes = !isGet && !API_READS.test(url) && !/\/resize$/.test(url), changes = writes ? API_WRITES.find(([name]) => name.test(url))?.[1] : null;
  if (writes) dataChanged(changes);
  const request = cached ? {...opt, headers: {...opt.headers, "If-None-Match": cached.etag}} : opt;
  const ask = async () => {
    if (!isGet || Object.keys(opt).length) return fetch(url, request);
    let flight = apiReadFlights.get(url);
    if (!flight) {
      apiReadFlights.set(url, flight = fetch(url, request));
      const clear = () => { if (apiReadFlights.get(url) === flight) apiReadFlights.delete(url); };
      flight.then(clear, clear);
    }
    return (await flight).clone();
  };
  const plain = isGet && Object.keys(opt).every(name => name === 'signal' || name === 'cache');
  let r;
  try {
    r = await ((part || plain) && typeof pageStart !== 'undefined' ? pageStart.read(part || p, ask) : ask());
    if (plain) opt.signal?.throwIfAborted();   // it may have waited for a part, which knows no signal
  } catch (error) {
    // Other errors are the caller's own abort or timeout.
    throw error?.name === 'TypeError' ? failureError('network_unavailable') : error;
  } finally { if (writes) dataChanged(changes); }
  let body;
  if (cached && r.status === 304) {
    remember(cached);
    // A copy: callers may mutate what they get.
    body = cloneJson(cached.body);
  } else {
    try { body = await r.json(); }
    catch (error) { throw error?.name === 'SyntaxError' ? failureError('invalid_response', r.status) : error; }
    const etag = isGet && r.ok && r.headers.get("etag");
    if (etag) remember({etag, body});
  }
  // `error` becomes the owner's sentence; the structured failure stays readable as `coreError`.
  if (body && typeof body === "object") {
    Object.defineProperty(body, "httpStatus", {value: r.status, enumerable: false});
    const failure = body.error;
    if (body.status === "error" && failure && typeof failure === "object") {
      Object.defineProperty(body, "coreError", {value: failure, enumerable: false});
      body.error = explainFailure(failure.code, failure.message, r.status, failure.details);
    }
  }
  return body;
};
// `options` goes to fetch as it is (keepalive, signal).
const post = (p, body, options = {}, part = null) => api(p, {...options, method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }, part);

// ---- failure wording
const FAILURE_RESTART = "If it keeps happening, restart Qorqbot.";
const FAILURE_EXPLANATIONS = {
  network_unavailable: "Qorqbot isn't responding. Make sure it's still running on this computer, then try again.",
  invalid_response: `Qorqbot sent a reply this page couldn't read, so the result is unknown. Refresh the page and check before trying again. ${FAILURE_RESTART}`,
  unauthenticated: "This dashboard session has ended. Refresh the page to continue.",
  forbidden: "You don't have permission to do this. Only the owner of this Qorqbot, or an agent given access, can.",
  policy_denied: "You don't have permission to do this. Only the owner of this Qorqbot, or an agent given access, can.",
  not_found: "This no longer exists. It may have been moved or deleted. Refresh to see the latest.",
  busy: "Qorqbot is finishing another change. Wait a few seconds, then try again.",
  maintenance: "Qorqbot is paused for maintenance. Try again in a minute.",
  operation_unavailable: "This isn't available in this version of Qorqbot or on this computer.",
  payload_too_large: "This is too large for Qorqbot to handle. Try a smaller file or less text.",
  result_too_large: "This is too large for Qorqbot to show. Try narrowing what you asked for.",
};
const FAILURE_CHANGED = "This changed after you opened it, possibly because an agent updated it. Refresh to see the latest version, then try again.";
const FAILURE_INTERNAL = `Something went wrong inside Qorqbot, so this may not have finished. Refresh to check, then try again. ${FAILURE_RESTART}`;
const FAILURE_UNKNOWN = `Qorqbot couldn't finish this. Refresh the page and try again. ${FAILURE_RESTART}`;
// Server messages with internal vocabulary never reach the owner.
const FAILURE_TECHNICAL = /\b[a-z]+_[a-z_]+\b|[a-z]+=|[\/\\][\w.-]+[\/\\]|traceback|exception|endpoint|principal|idempotency|schema|operator|operational|runtime|payload|failed to fetch/i;
// Refused while paused, and the server says nothing was done; otherwise the result is unknown.
const refusedInPause = (code, details) => code === 'maintenance' && details?.nothing_done === true && pauseText(details.pause) !== null;
function pauseText(pause) {
  const reason = pause?.reason, part = `a part of it${pause?.part ? ` (${pause.part})` : ''}`;
  if (!reason) return FAILURE_EXPLANATIONS.maintenance;
  const texts = {
    waiting: `Qorqbot is paused because ${part} did not stop for a backup. Try again in a few minutes. If it stays like this, restart Qorqbot.`,
    unwritable: 'Qorqbot has been paused since the last backup. It could not write to its database. The disk may be full. Free some space. Changes open again by themselves.',
    not_started: `Qorqbot is paused because ${part} did not start again after a backup. Restart Qorqbot.`,
    replaced: 'Qorqbot is paused because its database file was replaced. Nothing was changed. Your latest changes may be lost. Copy what you can still read before you restart Qorqbot.',
    closed: 'Qorqbot has been paused since the last backup. Nothing was changed. Restart Qorqbot.',
  };
  return Object.hasOwn(texts, reason) ? texts[reason] : null;
}
function explainFailure(code, message, httpStatus, details) {
  const text = typeof message === "string" ? message.trim() : "";
  if (code === "signoff_required") return text;
  if (code === "network_unavailable" || code === "invalid_response") return FAILURE_EXPLANATIONS[code];
  if (/conflict|stale|revision|precondition|state_changed/i.test(code || "")) return FAILURE_CHANGED;
  if (refusedInPause(code, details)) return pauseText(details.pause);
  if (httpStatus >= 500) return FAILURE_INTERNAL;
  if (text && text.length <= 240 && !FAILURE_TECHNICAL.test(text)) return text;
  return FAILURE_EXPLANATIONS[code] || FAILURE_UNKNOWN;
}
function failureError(code, httpStatus) {
  return Object.assign(new Error(explainFailure(code, "", httpStatus)), {code, details: {}, httpStatus});
}
function newRequestId() {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  // Plain HTTP origins (Tailscale) have getRandomValues only; this is a version 4 UUID.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = [...bytes].map(byte => byte.toString(16).padStart(2, "0")).join("");
  return hex.replace(/^(.{8})(.{4})(.{4})(.{4})/, "$1-$2-$3-$4-");
}
function coreData(result) {
  if (result && ["ok", "accepted"].includes(result.status) && !result.error && result.data) {
    if (result.data.operational_timezone && typeof sjConfigure === 'function') sjConfigure(result.data);
    return result.data;
  }
  const source = result?.coreError || result?.error, httpStatus = result && result.httpStatus;
  const plain = typeof source === "string";
  const code = source?.code || (plain && source ? "" : "invalid_response");
  const error = new Error(explainFailure(code, plain ? source : source?.message, httpStatus, source?.details));
  // serverMessage is unfiltered: some refusals name an agent or client and are written for the owner.
  const serverMessage = typeof source?.message === "string" ? source.message.trim() : "";
  Object.assign(error, {code: code || "invalid_response", serverMessage, details: source?.details || {}, httpStatus});
  throw error;
}
// A read that fails for lost access or a gone source must not leave cached content visible; other failures are transient.
const accessLost = error => [401, 403].includes(error?.httpStatus) || ['forbidden', 'policy_denied', 'invalid_principal'].includes(error?.code);
const sourceGone = error => error?.httpStatus === 404 || error?.code === 'not_found';
function uiFailure(error, {load = false} = {}) {
  const code = String(error?.code || '');
  if (code === 'signoff_required') return error.message;
  const reason = explainFailure(code, error?.message, error?.httpStatus, error?.details);
  if (reason === FAILURE_CHANGED) return reason;
  const unconfirmed = ['', 'invalid_response', 'network_unavailable'].includes(code) || (error?.httpStatus >= 500 && !refusedInPause(code, error.details));
  return `${load ? "Couldn't load this." : unconfirmed ? "Couldn't confirm this." : "Couldn't save this."} ${reason}`;
}
// One shared owner-session read. Until it lands, views assume the installation owner (the safe default).
state.session = null;
let sessionRequest = null;
function loadSession(force = false) {
  if (!force && state.session) return Promise.resolve(state.session);
  sessionRequest ||= api("/session")
    .then(body => {
      state.session = coreData(body);
      if (typeof ownerTimezoneAdopt === 'function') ownerTimezoneAdopt(state.session);
      return state.session;
    })
    .catch(() => null)
    .finally(() => { sessionRequest = null; });
  return sessionRequest;
}
const evUrl = p => "/api" + p;
// Corner cards, at most NOTE_MAX at once, each gone after NOTE_MS including its exit. Only two kinds are shown:
// {update: true, text, sub?, icon?: trusted markup, actions?: [{label, run}]} and {urgent: true, ...}; results of the owner's own
// actions go to say() instead. A note with actions stays; a rejected `run` keeps it. Reminders pass sub "Time-critical · due now".
const NOTE_MAX = 3, NOTE_MS = 10000, NOTE_EXIT_MS = 260;
const _notes = { queue: [], live: 0 };
function notify(n) {
  if (!n?.text || (n.update !== true && n.urgent !== true)) return;
  _notes.queue.push(n);
  notePump();
}
// Text is escaped; the icons are fixed markup.
const NOTE_BELL = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9Z"/><path d="M10 21h4"/></svg>';
const NOTE_INFO = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v5"/><path d="M12 7.5h.01"/></svg>';
function noteCardHTML(icon, heading, line) {
  return `<span class="reply-icon" aria-hidden="true">${icon}</span><span class="reply-copy"><span class="reply-name" title="${esc(heading)}">${esc(heading)}</span>${line ? `<span class="reply-preview">${esc(line)}</span>` : ""}</span>`;
}
const reminderToastHTML = n => noteCardHTML(NOTE_BELL, n.text, n.sub || "Reminder");
const plainToastHTML = n => noteCardHTML(n.icon || NOTE_INFO, n.text, n.sub || "");
const toastActionsHTML = actions => `<div class="toast-actions sg-body sg-chat"><div class="sg"><div class="sg-actions">${actions.map((a, i) => `<button type="button" class="${i === actions.length - 1 ? "sg-approve sg-primary-action" : "sg-reject"}" data-note-action="${i}">${esc(a.label)}</button>`).join("")}</div></div></div>`;
const TOAST_X = `<button type="button" class="toast-x" aria-label="Close notification"><svg width="12" height="12" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="M3.5 3.5l7 7M10.5 3.5l-7 7"/></svg></button>`;
const noteFailed = (error, fallback) => { if (typeof say === "function") say(error?.message || fallback, {error: true}); };
function notePump() {
  const box = $("#toasts"); if (!box) return;
  while (_notes.live < NOTE_MAX && _notes.queue.length) {
    const n = _notes.queue.shift(); _notes.live++;
    const el = document.createElement("div");
    const actions = Array.isArray(n.actions) ? n.actions.filter(a => a?.label && typeof a.run === "function") : [];
    el.className = `toast in has-x reply-toast ${n.reminder ? "reminder-toast" : "plain-toast"}${actions.length ? " has-actions" : ""}`;
    if (n.reminder) el.setAttribute("aria-label", `Reminder: ${n.text}`);
    el.innerHTML = (n.reminder ? reminderToastHTML : plainToastHTML)(n);
    el.innerHTML += TOAST_X + (actions.length ? toastActionsHTML(actions) : "");
    box.appendChild(el);
    requestAnimationFrame(() => requestAnimationFrame(() => el.classList.remove("in")));
    let timer, gone = false, acting = false, dismissing = false;
    const go = () => {
      if (gone) return;
      gone = true; clearTimeout(timer); el.classList.add("out");
      setTimeout(() => { el.remove(); _notes.live--; notePump(); }, NOTE_EXIT_MS);
    };
    const attempt = (work, fallback) => Promise.resolve().then(work).catch(error => noteFailed(error, fallback));
    const activate = () => {
      if (gone || acting) return;
      go();
      if (n.onClick) attempt(() => n.onClick(), "Could not open this.");
    };
    const act = async index => {
      if (acting || gone) return;
      acting = true;
      const row = [...(el.querySelectorAll?.("[data-note-action]") || [])];
      row.forEach(b => { b.disabled = true; });
      await attempt(async () => { if (await actions[index].run() !== false) go(); }, "That did not work.");
      acting = false;
      row.forEach(b => { b.disabled = false; });
    };
    el.addEventListener("click", event => {
      if (event?.target?.closest?.(".toast-x")) { event.stopPropagation(); go(); return; }
      const button = event?.target?.closest?.("[data-note-action]");
      if (!button) return activate();
      event.stopPropagation?.();
      act(Number(button.dataset.noteAction));
    });
    if (n.reminder && n.onDismiss) el.addEventListener("contextmenu", async event => {
      event.preventDefault();
      if (gone || dismissing) return;
      dismissing = true;
      await attempt(async () => { await n.onDismiss(); go(); }, "Could not dismiss the reminder.");
      dismissing = false;
    });
    if (n.onClick) {
      el.tabIndex = 0;
      el.setAttribute('role', 'button');
      el.addEventListener('keydown', event => {
        if (event.target === el && ['Enter', ' '].includes(event.key)) { event.preventDefault(); activate(); }
      });
    }
    if (!actions.length) timer = setTimeout(go, NOTE_MS - NOTE_EXIT_MS);
  }
}

// ---------------------------------------------------------------- byte formatting
function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return `${n} B`;
  const [value, unit] = n < 1048576 ? [n / 1024, 'KB'] : n < 1073741824 ? [n / 1048576, 'MB'] : [n / 1073741824, 'GB'];
  return `${value < 10 ? value.toFixed(1).replace(/\.0$/, "") : Math.round(value)} ${unit}`;
}
const ICO_UPLOAD = `<svg class="ico-upload" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="17 8 12 3 7 8"></polyline><line x1="12" y1="3" x2="12" y2="15"></line></svg>`;
const SVG_X = `<svg width="14" height="14" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><path d="M3.5 3.5l7 7M10.5 3.5l-7 7"/></svg>`;
const SVG_CHECK = `<svg width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 6.2 4.8 8.5 9.5 3.5"/></svg>`;

let _modal = null;
// beforeClose (may be async) can refuse a close by X, Escape or backdrop. A dialog opened while any open one reports isDirty()
// stacks on top instead of replacing, so unsaved work is never discarded. title and body are trusted HTML.
function modal({ title = "", body = "", actions = [], width = 520, onOpen, onClose, stack = false, beforeClose, isDirty } = {}) {
  const dirty = m => !!m && (!!(m.el?.isConnected && m.isDirty?.()) || dirty(m.parent));
  const parent = stack || dirty(_modal) ? _modal : null;
  const returnFocus = document.activeElement;
  if (!parent) while (_modal) _modal.close();
  const below = parent?.el.closest('.overlay');
  if (below) { below.inert = true; parent.el.setAttribute('aria-hidden', 'true'); }
  const ov = document.createElement("div");
  ov.className = "overlay";
  ov.innerHTML = `<div class="modal" style="width:${Number(width) || 520}px" role="dialog" aria-modal="true">
    <div class="mhead"><div class="mt">${title}</div><button class="mx" type="button" aria-label="Close">${SVG_X}</button></div>
    <div class="mbody">${body}</div>
    ${actions.length ? `<div class="mfoot"></div>` : ""}
  </div>`;
  const el = ov.firstElementChild;
  let closed = false, asking = false;
  const close = () => {
    if (closed) return;
    closed = true;
    document.removeEventListener("keydown", onKey, true);
    ov.remove();
    if (_modal?.el === el) _modal = parent?.el.isConnected ? parent : null;
    if (below) { below.inert = false; parent.el.removeAttribute('aria-hidden'); }
    for (const node of el.querySelectorAll('*')) node._globalTasks?.dispose?.();
    if (returnFocus && returnFocus !== document.body && returnFocus.isConnected && !returnFocus.closest?.('.overlay[inert]')) {
      try { returnFocus.focus({ preventScroll: true }); } catch (_) {}
    }
    onClose?.();
  };
  const requestClose = async () => {
    if (!beforeClose) return close();
    if (asking) return;
    asking = true;
    try { if (await beforeClose()) close(); } finally { asking = false; }
  };
  // An open dropdown owns Escape; both listen on document capture.
  const onKey = e => { if (e.key === "Escape" && !_menu && _modal?.el === el) { e.stopPropagation(); requestClose(); } };
  const foot = el.querySelector(".mfoot");
  for (const action of actions) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = action.primary ? "primary" : action.quiet ? "quiet" : "ghost";
    if (action.icon) { b.innerHTML = action.icon; b.append(action.label || ""); }
    else b.textContent = action.label || "";
    b.onclick = () => { try { action.onClick && action.onClick(close, el); } catch (err) { console.error(err); } };
    foot.appendChild(b);
  }
  el.querySelector(".mx").onclick = requestClose;
  ov.onmousedown = e => { if (e.target === ov) requestClose(); };
  document.addEventListener("keydown", onKey, true);
  document.body.appendChild(ov);
  _modal = { el, close, isDirty, parent };
  try { el.querySelector("input, textarea, select, .selbtn")?.focus(); } catch (_) {}
  if (onOpen) try { onOpen(el); } catch (e) { console.error(e); }
  return { el, close };
}

let _menu = null, _menuSequence = 0;
// items: strings or {value, label, html (trusted), disabled}; one menu is open at a time.
function dropdown(anchorEl, items, onPick, current, options = {}) {
  _menu?.close();
  const list = (items || []).map(it => typeof it === "string" ? { value: it, label: it } : it);
  const m = document.createElement("div");
  m.id = `app-menu-${++_menuSequence}`;
  m.setAttribute("role", "listbox");
  m.className = "menu" + (options.className ? " " + options.className : "");
  if (options.width) m.style.width = options.width + "px";
  const check = options.noCheck ? "" : `<span class="ck">${SVG_CHECK}</span>`;
  m.innerHTML = list.map((it, i) => `<div class="mi ${it.value === current ? "on" : ""}" data-i="${i}" id="${m.id}-${i}" role="option" aria-selected="${it.value === current}" aria-disabled="${!!it.disabled}">
    ${check}<span class="lb">${it.html ?? esc(it.label ?? it.value)}</span></div>`).join("")
    || `<div class="mi" style="opacity:.5;cursor:default">nothing</div>`;
  document.body.appendChild(m);
  anchorEl?.classList?.add("open");

  const r = anchorEl ? anchorEl.getBoundingClientRect() : { left: 20, right: 200, top: 20, bottom: 20, width: 180 };
  m.style.minWidth = Math.min(Math.max(r.width, 160), window.innerWidth - 24) + "px";
  const h = m.offsetHeight, w = m.offsetWidth;
  let top = r.bottom + 6, left = r.left;
  if (top + h > window.innerHeight - 12) top = Math.max(12, r.top - h - 6);
  if (left + w > window.innerWidth - 12) left = Math.max(12, window.innerWidth - w - 12);
  Object.assign(m.style, {top: top + "px", left: left + "px"});

  let hi = Math.max(0, list.findIndex(it => it.value === current)), typed = '', typedAt = 0, closed = false;
  const rows = [...m.querySelectorAll(".mi[data-i]")];
  anchorEl?.setAttribute('aria-controls', m.id);
  const paint = () => {
    rows.forEach((row, i) => row.classList.toggle("hi", i === hi));
    if (anchorEl && rows[hi]) anchorEl.setAttribute('aria-activedescendant', rows[hi].id);
  };
  const move = i => { hi = i; paint(); rows[hi].scrollIntoView({ block: "nearest" }); };
  paint();

  const close = () => {
    if (closed) return;
    closed = true;
    document.removeEventListener("keydown", onKey, true);
    document.removeEventListener("mousedown", onDown, true);
    window.removeEventListener("resize", close);
    window.removeEventListener("scroll", onScroll, true);
    anchorEl?.classList?.remove("open");
    m.remove();
    if (_menu?.el === m) _menu = null;
    anchorEl?.removeAttribute('aria-controls');
    anchorEl?.removeAttribute('aria-activedescendant');
    if (options.onClose) options.onClose();
  };
  const pick = i => { const it = list[i]; if (!it || it.disabled) return; close(); if (onPick) onPick(it.value, it); };
  const nextEnabled = step => {
    let index = hi;
    for (let n = 0; n < rows.length; n++) {
      index = (index + step + rows.length) % rows.length;
      if (!list[index].disabled) return index;
    }
    return Math.max(0, index);
  };
  const onKey = e => {
    const {key} = e, single = key.length === 1;
    if (options.allowTyping && single) return;
    if (!rows.length) { if (key === 'Escape' || key === 'Tab') close(); return; }
    if (key === "Tab") return close();
    const arrow = key === "ArrowDown" ? 1 : key === "ArrowUp" ? -1 : 0;
    const choose = key === "Enter" || key === " ";
    const typing = single && !e.ctrlKey && !e.metaKey && !e.altKey;
    if (!(key === "Escape" || arrow || choose || typing)) return;
    e.preventDefault(); e.stopPropagation();
    if (key === "Escape") close();
    else if (arrow) move(nextEnabled(arrow));
    else if (choose) pick(hi);
    else {
      // type-ahead, restarting after 700 ms of silence
      typed = (Date.now() - typedAt < 700 ? typed : '') + key.toLowerCase();
      typedAt = Date.now();
      const match = list.findIndex(it => !it.disabled && String(it.label ?? it.value).toLowerCase().startsWith(typed));
      if (match >= 0) move(match);
    }
  };
  const onScroll = e => { if (!m.contains(e.target)) close(); };
  const onDown = e => { if (!m.contains(e.target) && e.target !== anchorEl && !anchorEl?.contains(e.target)) close(); };
  rows.forEach((row, i) => {
    row.onclick = () => pick(i);
    row.onmouseenter = () => { if (!list[i].disabled) { hi = i; paint(); } };
  });
  document.addEventListener("keydown", onKey, true);
  // Deferred so the press that opened the menu does not close it.
  setTimeout(() => { if (!closed) document.addEventListener("mousedown", onDown, true); }, 0);
  window.addEventListener("resize", close);
  window.addEventListener("scroll", onScroll, true);
  _menu = { el: m, close };
  return { el: m, close };
}

let _tipEl = null, _tipT = null;
function _tipHide() { clearTimeout(_tipT); _tipEl?.remove(); _tipEl = null; }
// The control whose hint stays silent (icon bars of embedded and navigation areas), else null.
function _tipQuietControl(el) {
  const control = el?.closest?.('button,[role="button"],[role="tab"],a[aria-label],input[type="button"],input[type="submit"]');
  if (!control || control.classList.contains('data-cell')) return null;
  const quiet = control.closest('.agpad,[role="navigation"],[role="tablist"],.ttabs')
    || document.body?.classList.contains('agent-pane-embedded');
  return quiet && !_tipNames(control) ? control : null;
}
function _tipNames(control) {
  return !!control.closest?.('[role="tab"],.ttab,.attention-queue') && matchMedia('(hover: hover)').matches;
}
// htmlOrFn: trusted HTML or (el) => HTML; calling again replaces it.
function tip(el, htmlOrFn) {
  if (!el) return;
  el._tipHtml = htmlOrFn;
  if (el._tipBound) return el;
  el._tipBound = true;
  const place = () => {
    if (!el.isConnected || !el.getClientRects().length) return;
    const src = el._tipHtml;
    let html;
    try { html = typeof src === "function" ? src(el) : src; } catch (_) {}
    if (html == null || html === "") return;
    _tipHide();
    const t = document.createElement("div");
    t.className = "tip"; t.setAttribute("role", "tooltip"); t.innerHTML = html;
    document.body.appendChild(t); _tipEl = t;
    const r = el.getBoundingClientRect(), w = t.offsetWidth, h = t.offsetHeight, gap = 8;
    const beside = r.left > window.innerWidth * 0.6 && !_tipNames(el);
    let left = beside ? r.left - w - gap : r.left, top = beside ? r.top : r.bottom + gap;
    if (top + h > window.innerHeight - 8) top = Math.max(8, r.top - h - gap);
    left = Math.min(Math.max(8, left), window.innerWidth - w - 8);
    top = Math.min(Math.max(8, top), window.innerHeight - h - 8);
    Object.assign(t.style, {left: left + "px", top: top + "px"});
  };
  const show = () => {
    if (_tipQuietControl(el)) return _tipHide();
    clearTimeout(_tipT);
    _tipT = setTimeout(() => place(), 120);
  };
  el._tipShow = show;
  el.addEventListener("mouseenter", show);
  el.addEventListener("focusin", () => { if (el.contains(document.activeElement) && document.activeElement.matches(":focus-visible")) show(); });
  for (const type of ["focusout", "mouseleave", "mousedown"]) el.addEventListener(type, _tipHide);
  return el;
}

let workspaceNavigation = 0;
async function loadProject({ preserveNavigation = false } = {}) {
  // Both reads start at once. The project read is awaited second, so its failure is held until then.
  const session = loadSession(), read = api("/project");
  read.catch(() => {});
  await session;
  try {
    const projects = await read;
    if (!Array.isArray(projects)) throw new Error(projects?.error || "Could not load projects.");
    state.projects = projects;
    const find = slug => projects.find(b => b.slug === slug);
    if (preserveNavigation) {
      if (state.project && !find(state.project)) await selectGlobal();
      return;
    }
    // A link to an agent wins over the page saved from the last visit.
    const destination = location.hash || (new URLSearchParams(location.search).has('agent') ? '#/global/agents' : ls('workspace-route') || '');
    const legacy = ovLegacy(destination);
    if (legacy !== undefined) ovOpenLegacy(legacy);
    else if (destination.startsWith("#/global")) {
      location.hash = destination;
      selectGlobal(destination.split("/")[2]);
    } else if (!state.project) {
      const project = find(destination.slice(1));
      if (project) selectProject(project.slug);
      else selectGlobal('agents');
    }
  } catch (error) {
    $("#content").innerHTML = `<div class="empty"><h2>Could not load the dashboard</h2><p>${esc(error.message)}</p><button class="btn" id="project-retry">Try again</button></div>`;
    $("#project-retry").onclick = loadProject;
  }
}
async function selectProject(slug) {
  if (embeddedAgentPane) return window.parent.agentWorkspaceEscape?.({project: slug});
  if (typeof agentWorkspaceCanLeave === 'function' && !await agentWorkspaceCanLeave(_agpad)) return;
  if (!await ntFlush()) return;
  if (!state.projects.some(x => x.slug === slug)) return;
  workspaceNavigation++;
  if (location.hash === '#' + slug && new URLSearchParams(location.search).has('agent')) {
    const url = new URL(location.href);
    url.searchParams.delete('agent');
    history.replaceState(null, '', url);
    state.tab = 'tasks';
  }
  state.scope = "project";
  state.project = slug;
  clearEtagCache();
  syncWorkspaceNav();
  state.ctx = null; location.hash = slug;
  ls('workspace-route', location.hash);
  renderTab(); refreshSide();
}
const WORKSPACE_ORDER_KEY = 'workspace-project-order:v1';
const workspaceProjectId = b => b.id || b.project_id || b.slug;
function workspaceProjects() {
  let order;
  try { order = JSON.parse(localStorage.getItem(WORKSPACE_ORDER_KEY) || '[]'); } catch (_) {}
  const ranks = new Map((Array.isArray(order) ? order : []).map((id, i) => [id, i]));
  const rank = b => ranks.get(workspaceProjectId(b)) ?? Infinity;
  return [...state.projects].sort((a, b) => rank(a) - rank(b));
}
const workspaceProjectParent = b => b.parent_id && (state.projects || []).some(x => workspaceProjectId(x) === b.parent_id) ? b.parent_id : null;
// [{project, depth}] in tree order.
function workspaceProjectTree(projects = workspaceProjects()) {
  const rows = [], seen = new Set();
  const visit = (parent, depth) => {
    for (const b of projects) {
      const id = workspaceProjectId(b);
      if (workspaceProjectParent(b) !== parent || seen.has(id) || depth > 50) continue;
      seen.add(id);
      rows.push({project: b, depth});
      visit(id, depth + 1);
    }
  };
  visit(null, 0);
  return rows.concat(projects.filter(b => !seen.has(workspaceProjectId(b))).map(b => ({project: b, depth: 0})));
}
function workspaceProjectPath(b) {
  const names = [], seen = new Set();
  for (let at = b; at && !seen.has(workspaceProjectId(at)) && names.length <= 50;) {
    seen.add(workspaceProjectId(at));
    names.unshift(at.name || at.slug);
    const parent = workspaceProjectParent(at);
    at = parent && state.projects.find(x => workspaceProjectId(x) === parent);
  }
  return names.join(' › ');
}
function workspaceProjectLabel(project) {
  const known = (state.projects || []).find(b => workspaceProjectId(b) === (project.id || project.project_id) || b.slug === project.slug);
  return known ? workspaceProjectPath(known) : project.name || project.slug;
}
async function goTab(name) {
  if (typeof agentWorkspaceCanLeave === 'function' && !await agentWorkspaceCanLeave(_agpad)) return;
  if (state.scope === "global") return;
  const tables = name === "tables";
  if (tables) name = "context";
  if (!Object.hasOwn(TABS, name) || (state.tab === name && !tables)) return;
  if (tables) state.ctx = "_tables";
  state.tab = name; ls("tab", state.tab);
  await renderTab();
}

// Page-owned reads only: leaving the page aborts them. Writes and drawer reads do not use this signal.
let pageReads = new AbortController();
const pageRead = (path, options = {}) => api(path, {...options, signal: options.signal || pageReads.signal});
const pageReadPost = (path, body, signal = pageReads.signal) => post(path, body, {signal});
function renderTab() {
  pageReads.abort(); pageReads = new AbortController();
  globalAgentsGeneration++;
  if (typeof ctxClearGraph === "function") ctxClearGraph();
  if (typeof agpadDispose === "function") agpadDispose();
  if (typeof agentViewDispose === "function") agentViewDispose();
  const c = $("#content"); c.innerHTML = "";
  if (typeof teardownTerm === "function") teardownTerm();
  if (typeof agentWorkspaceRenderEmbedded === 'function' && agentWorkspaceRenderEmbedded(c)) return;
  if (state.scope === "global") return renderGlobal(c);
  if (state.project) return (TABS[state.tab] || TABS.tasks)(c);
}
