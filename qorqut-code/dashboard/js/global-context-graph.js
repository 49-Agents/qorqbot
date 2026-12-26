const GLOBAL_CONTEXT_GRAPH_PAGE_SIZES = Object.freeze([4, 8, 12]);

// View model over context_home nodes and their relationships: each relationship is a node of its own, joined to its ends by
// "membership" edges; an end that is not loaded becomes an "endpoint" placeholder.
function contextPublishedGraphModel(homeNodes) {
  const dtos = Array.isArray(homeNodes) ? homeNodes : [];
  const clip = text => { const value = String(text || ""); return value.length > 60 ? `${value.slice(0, 59).trimEnd()}…` : value; };
  const canonical = [], byId = new Map(), edges = new Map();
  const add = node => { canonical.push(node); byId.set(node.id, node); };
  for (const dto of dtos) {
    if (dto && typeof dto.ref === "string" && !byId.has(dto.ref)) add({id: dto.ref, kind: "node", label: clip(dto.summary) || "Item",
      item: {ref: dto.ref, summary: String(dto.summary || ""), attributes: dto.attributes || {}, relationshipCount: dto.relationship_count, relationshipsTruncated: dto.relationships_truncated === true}});
  }
  for (const dto of dtos) {
    for (const edge of Array.isArray(dto?.relationships) ? dto.relationships : []) {
      if (edge && typeof edge.ref === "string" && !edges.has(edge.ref)) edges.set(edge.ref, edge);
    }
  }
  for (const edge of edges.values()) {
    for (const end of [edge.from, edge.to]) {
      if (byId.has(end.ref)) continue;
      const {ref, summary} = end;
      add({id: ref, kind: "endpoint", label: summary == null || summary === "" ? "Item" : clip(summary),
        item: {ref, placeholder: true, summary: summary == null ? "" : String(summary), attributes: {}}});
    }
  }
  const knowledge = canonical.slice(), knowledgeIds = new Set(byId.keys()), membership = [];
  const incident = new Map(knowledge.map(node => [node.id, []]));
  const neighborSets = new Map(knowledge.map(node => [node.id, new Set()]));
  for (const edge of edges.values()) {
    const selfLoop = edge.from.ref === edge.to.ref;
    const ends = selfLoop ? [edge.from.ref] : [edge.from.ref, edge.to.ref];
    add({id: edge.ref, kind: "relationship", label: clip(edge.summary) || "Relationship", selfLoop,
      item: {ref: edge.ref, summary: String(edge.summary || ""), attributes: edge.attributes || {}, endpoints: ends}});
    ends.forEach((end, index) => {
      incident.get(end).push(edge.ref);
      membership.push({id: `endpoint:${edge.ref}:${index}`, source: edge.ref, target: end, kind: "endpoint", role: "endpoint", membership: true});
    });
    if (!selfLoop) { neighborSets.get(ends[0]).add(ends[1]); neighborSets.get(ends[1]).add(ends[0]); }
  }
  for (const list of incident.values()) list.sort((a, b) => a.localeCompare(b));
  const relationships = canonical.slice(knowledge.length);
  const labelKey = node => String(node.label || "").trim().toLocaleLowerCase();
  const byLabel = new Map();
  for (const node of canonical) {
    const key = labelKey(node);
    if (!byLabel.has(key)) byLabel.set(key, []);
    byLabel.get(key).push(node.id);
  }
  const resultLabel = node => {
    const same = byLabel.get(labelKey(node)) || [];
    return same.length < 2 ? node.label : `${node.label} (${[...same].sort((a, b) => String(a).localeCompare(String(b))).indexOf(node.id) + 1})`;
  };
  const neighbors = (id, shownKinds = null) => [...(neighborSets.get(id) || [])]
    .map(other => byId.get(other)).filter(node => node && (!shownKinds || shownKinds.has(node.kind)))
    .sort((a, b) => String(a.item.ref).localeCompare(String(b.item.ref)));
  // first index of the page that holds `index`, clamped to the pages that exist
  const snap = (index, size, total) => Math.max(0, Math.min(Math.floor(index / size) * size, Math.floor((total - 1) / size) * size));
  const record = value => value && typeof value === "object" && !Array.isArray(value) ? Object.entries(value).filter(([id]) => knowledgeIds.has(id)) : [];
  const known = list => Array.isArray(list) ? list.filter(id => knowledgeIds.has(id)) : [];

  // endpoint ids come unchecked from the data, so a saved id is trusted only as a string
  const restored = (id, ids) => typeof id === "string" && ids.has(id) ? id : null;
  const stateFrom = saved => {
    const degree = node => incident.get(node.id)?.length || 0;
    const focusId = restored(saved?.focusId, knowledgeIds)
      || knowledge.filter(node => node.kind === "node").sort((a, b) => degree(b) - degree(a) || a.id.localeCompare(b.id))[0]?.id || knowledge[0]?.id || null;
    const expanded = known(saved?.expanded);
    if (focusId && !expanded.includes(focusId)) expanded.unshift(focusId);
    const pages = Object.fromEntries(record(saved?.pages).filter(([, start]) => Number.isSafeInteger(start) && start >= 0));
    const positions = Object.fromEntries(record(saved?.positions)
      .filter(([, point]) => [point?.x, point?.y].every(value => Number.isFinite(value) && Math.abs(value) < 1e7))
      .map(([id, {x, y}]) => [id, {x, y}]));
    return {focusId, selectedId: restored(saved?.selectedId, byId),
      expanded: [...new Set(expanded)], pages, pageOwner: knowledgeIds.has(saved?.pageOwner) ? saved.pageOwner : focusId,
      pageSize: GLOBAL_CONTEXT_GRAPH_PAGE_SIZES.includes(saved?.pageSize) ? saved.pageSize : 12, positions, history: known(saved?.history).slice(-20),
      shownKinds: Array.isArray(saved?.shownKinds) ? saved.shownKinds.filter(kind => knowledge.some(node => node.kind === kind)) : null};
  };
  const page = (state, ownerId, shownKinds = null) => {
    const list = neighbors(ownerId, shownKinds), size = state.pageSize || 12;
    const start = snap(Number(state.pages[ownerId]) || 0, size, list.length);
    return {items: list.slice(start, start + size), start, end: Math.min(start + size, list.length), total: list.length,
      pageSize: size, previous: start > 0, next: start + size < list.length};
  };
  const setPage = (state, ownerId, start, shownKinds = null) => {
    const info = page(state, ownerId, shownKinds);
    state.pages[ownerId] = snap(start, info.pageSize, info.total);
  };
  const reveal = (state, id, shownKinds = null) => {
    const targets = byId.get(id)?.item.endpoints || [id];
    for (const ownerId of state.expanded) {
      const ids = neighbors(ownerId, shownKinds).map(node => node.id), target = targets.find(item => ids.includes(item));
      if (!target) continue;
      setPage(state, ownerId, ids.indexOf(target), shownKinds);
      state.pageOwner = ownerId;
      return;
    }
  };
  const setCapacity = (state, nextSize, selectedId = null, shownKinds = null) => {
    if (nextSize === state.pageSize) return;
    const selected = byId.get(selectedId || state.selectedId), wanted = selected ? selected.item.endpoints || [selected.id] : [];
    const pages = {...state.pages};
    for (const ownerId of new Set([...state.expanded, state.focusId, ...Object.keys(state.pages)])) {
      const ids = neighbors(ownerId, shownKinds).map(node => node.id);
      const anchor = wanted.find(id => ids.includes(id)) || page(state, ownerId, shownKinds).items[0]?.id;
      pages[ownerId] = anchor ? snap(ids.indexOf(anchor), nextSize, ids.length) : 0;
    }
    state.pages = pages;
    state.pageSize = nextSize;
  };
  const visible = (state, {shownKinds = null, maxOrdinaryNodes = 48} = {}) => {
    const owners = [...new Set([state.focusId, ...state.expanded].filter(id => knowledgeIds.has(id)))];
    const includedOwners = [], overflowOwners = [];
    let shown, suspendedOwners = [];
    if (owners.length > maxOrdinaryNodes) {
      // too many expansions for the cap: draw the focus page only, keeping the saved expansions
      const focusId = knowledgeIds.has(state.focusId) ? state.focusId : null;
      shown = new Set(focusId ? [focusId] : []);
      const items = focusId ? page(state, focusId, shownKinds).items.filter(node => !shown.has(node.id)) : [];
      const room = Math.max(0, maxOrdinaryNodes - shown.size);
      for (const node of items.slice(0, room)) shown.add(node.id);
      if (focusId) includedOwners.push(focusId);
      if (items.length > room) overflowOwners.push(focusId);
      suspendedOwners = owners.filter(id => id !== focusId);
    } else {
      shown = new Set(owners);
      for (const ownerId of owners.filter(Boolean)) {
        const extra = page(state, ownerId, shownKinds).items.map(node => node.id).filter(id => !shown.has(id));
        if (shown.size + extra.length > maxOrdinaryNodes) { overflowOwners.push(ownerId); continue; }
        for (const id of extra) shown.add(id);
        includedOwners.push(ownerId);
      }
    }
    const relationshipIds = relationships.filter(node => node.item.endpoints.every(id => shown.has(id))).map(node => node.id);
    return {objectIds: [...shown], relationshipIds, includedOwners, overflowOwners, suspendedOwners};
  };
  const setFocus = (state, id) => {
    if (!knowledgeIds.has(id)) return false;
    if (state.focusId && state.focusId !== id) state.history.push(state.focusId);
    state.history = state.history.slice(-20);
    Object.assign(state, {focusId: id, pageOwner: id, expanded: [id]});
    state.pages[id] = 0;
    state.positions = {};
    return true;
  };
  const searchText = node => `${node.label || ""} ${node.item.summary || ""} ${node.item.ref} ${JSON.stringify(node.item.attributes || {})}`.toLocaleLowerCase();
  const loadedNodes = knowledge.filter(node => node.kind === "node").length;
  return {canonical, graph: {nodes: canonical, edges: membership}, byId, knowledge, loadedNodes, neighborSets, incident, knowledgeIds,
    resultLabel, neighbors, page, setPage, reveal, setCapacity, visible, setFocus, stateFrom, searchText};
}

function globalContextGraphKindLabel(kind) {
  const labels = {node: "Node", endpoint: "Endpoint (not loaded)", relationship: "Relationship"};
  return labels[kind] || String(kind || "other").replace(/[-_]+/g, " ").replace(/\b\w/g, letter => letter.toUpperCase());
}
