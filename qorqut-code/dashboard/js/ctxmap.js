const MAP_ICONA = `width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"`;
const SVG_MAPFIT = `<svg ${MAP_ICONA}><path d="M8 3H5a2 2 0 0 0-2 2v3"/><path d="M21 8V5a2 2 0 0 0-2-2h-3"/><path d="M3 16v3a2 2 0 0 0 2 2h3"/><path d="M16 21h3a2 2 0 0 0 2-2v-3"/></svg>`;
const SVG_MAPCOPY = `<svg ${MAP_ICONA}><rect width="14" height="14" x="8" y="8" rx="2" ry="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/></svg>`;

// Greedy wrap to `cols` characters and at most `max` lines; ["-"] for empty text.
function mapWrap(text, cols, max) {
  const lines = [];
  for (const word of String(text || "").split(/\s+/).filter(Boolean)) {
    const last = lines.length - 1;
    if (last >= 0 && `${lines[last]} ${word}`.length <= cols) lines[last] += ` ${word}`;
    else lines.push(word);
  }
  if (lines.length > max) {
    lines.length = max;
    lines[max - 1] = `${lines[max - 1].slice(0, cols - 1).replace(/\s+\S*$/, "")}…`;
  }
  return lines.length ? lines : ["-"];
}

const svgEl = (tag, attrs = {}) => {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const name in attrs) el.setAttribute(name, attrs[name]);
  return el;
};

// Strips what Mermaid node text cannot hold.
const mmText = s => {
  const text = String(s || "").replace(/\s+/g, " ").replace(/[\[\]{}()"`]/g, "").replace(/::/g, ":").trim();
  return text.length > 60 ? `${text.slice(0, 59).trimEnd()}…` : text || "-";
};
