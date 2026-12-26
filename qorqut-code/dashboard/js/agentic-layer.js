const AGENTIC_LAYER_FOLDER = '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>';
const AGENTIC_LAYER_FILE = '<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M14 2v4a2 2 0 0 0 2 2h4"/>';
const AGENTIC_LAYER_LOCK = '<rect width="18" height="11" x="3" y="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>';
const agenticLayerIcon = inner => `<svg class="agentic-layer-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${inner}</svg>`;

function agenticLayerSkillName(content) {
  const front = content.replace(/\r\n/g, '\n').match(/^---\s*\n([\s\S]*?)\n---(?:\n|$)/);
  const name = front?.[1].match(/^name:\s*(.*?)\s*$/m)?.[1] || '';
  return /^(["'])[\s\S]*\1$/.test(name) ? name.slice(1, -1) : name;
}

function agenticLayerMount(root, options = {}) {
  let disposed = false, selected = null, saved = '', sha = '', state = null, editor = null, saving = false, loading = 0;
  let skills = [], rules = [], rulesError = '', rulesTicket = 0, treeTicket = 0;
  root.innerHTML = `<section class="agentic-layer" aria-label="Agentic layer">
    <nav class="agentic-layer-tree" aria-label="Agentic layer files"><p>Loading…</p></nav>
    <section class="agentic-layer-file"><p class="agentic-layer-empty">Choose a file to view it.</p></section>
  </section>`;
  const shell = root.firstElementChild, tree = shell.querySelector('.agentic-layer-tree'), file = shell.querySelector('.agentic-layer-file');
  const current = () => !disposed && (!options.isCurrent || options.isCurrent());
  const text = () => state?.lines.join('\n');
  const dirty = () => !!state && text() !== saved;
  const canLeave = () => !saving && (!dirty() || confirm('This pane has unsaved edits. Discard them and leave?'));
  const reason = error => error.serverMessage || error.message;
  const message = () => file.querySelector('.agentic-layer-message');
  const button = (className, label, onclick) => {
    const node = elt('button', className, label);
    node.type = 'button';
    if (onclick) node.onclick = onclick;
    return node;
  };
  const input = (placeholder, type) => {
    const node = elt('input');
    if (type) node.type = type;
    node.placeholder = placeholder;
    node.setAttribute('aria-label', placeholder);
    return node;
  };
  const showFile = on => { shell.classList[on ? 'add' : 'remove']('has-file'); };

  function startNew(path) {
    if (selected?.path === path) return showFile(true);
    if (!canLeave()) return;
    loading++;
    paintFile({path, content: '', text: true, editable: true, isNew: true});
  }
  function newFileForm(folder, parent) {
    const old = parent.querySelector('.agentic-layer-new-form');
    if (old) return old.querySelector('input').focus();
    const form = elt('form', 'agentic-layer-new-form'), field = input('File name');
    field.required = true;
    field.oninput = () => field.setCustomValidity('');
    const create = button('btn-main btn-sm', 'Open');
    create.type = 'submit';
    form.append(field, create, button('btn-sm', 'Cancel', () => form.remove()));
    parent.prepend(form);
    field.focus();
    form.onsubmit = event => {
      event.preventDefault();
      const name = field.value.trim();
      if (['', '.', '..'].includes(name) || /[/\\]/.test(name)) {
        field.setCustomValidity('Enter a file name without slashes.');
        return field.reportValidity();
      }
      field.setCustomValidity('');
      if (!canLeave()) return;
      loading++;
      paintFile({path: folder + '/' + name, content: '', text: true, editable: true, isNew: true});
      form.remove();
    };
  }
  const editableFolder = path => /^user-preferences(\/|$)/.test(path) || /^plugins\/[a-z0-9][a-z0-9._-]{0,63}(\/|$)/.test(path);
  function paintTree(nodes, parent, locked, expanded) {
    for (const entry of nodes) {
      const guarded = locked || !!entry.protected, isFolder = entry.type === 'folder';
      const head = isFolder ? elt('summary') : button('agentic-layer-entry', undefined, () => open(entry.path));
      head.innerHTML = agenticLayerIcon(guarded || (!isFolder && !entry.editable) ? AGENTIC_LAYER_LOCK : isFolder ? AGENTIC_LAYER_FOLDER : AGENTIC_LAYER_FILE);
      head.append(elt('span', 'agentic-layer-name', entry.name));
      if (!isFolder) {
        head.dataset.path = entry.path;
        parent.append(head);
        continue;
      }
      const folder = elt('details', 'agentic-layer-folder'), children = elt('div', 'agentic-layer-children');
      folder.dataset.path = entry.path;
      folder.open = expanded.has(entry.path);
      folder.append(head, children);
      if (!guarded && editableFolder(entry.path)) children.append(button('agentic-layer-tree-action', 'New file', () => newFileForm(entry.path, children)));
      paintTree(entry.children || [], children, guarded, expanded);
      parent.append(folder);
    }
  }
  async function refreshTree() {
    const ticket = ++treeTicket;
    try {
      const result = coreData(await api('/root/agentic-layer/tree', {cache: 'no-store'}));
      if (!current() || ticket !== treeTicket) return;
      const expanded = new Set(Array.from(tree.querySelectorAll('details[open]'), el => el.dataset.path));
      const rulesButton = (label, onclick) => button('btn-line btn-sm agentic-layer-rule-picker', label, onclick);
      tree.replaceChildren(rulesButton('Preferences for all agents', () => open('user-preferences/SKILL.md')),
        rulesButton('Preferences for a skill', () => { showPicker(); void refreshRules(); }));
      paintTree(result.areas, tree, false, expanded);
    } catch (error) { if (current() && ticket === treeTicket) tree.textContent = reason(error); }
  }
  function showPicker(name = '') {
    tree.querySelector('.agentic-layer-picker')?.remove();
    const picker = elt('div', 'agentic-layer-picker'), search = input('Search skills', 'search'), list = elt('div', 'agentic-layer-picker-list');
    search.value = name;
    search.oninput = () => {
      list.replaceChildren();
      if (rulesError) return list.append(elt('p', '', rulesError));
      const query = search.value.toLowerCase().trim();
      const matches = skills.filter(skill => `${skill.name} ${skill.key}`.toLowerCase().includes(query));
      if (!matches.length) list.append(elt('p', '', 'No skills found.'));
      for (const skill of matches) {
        const row = button('agentic-layer-entry', undefined, () => { openRule(skill); picker.remove(); });
        row.append(elt('span', '', `${skill.name} · ${skill.key}${skill.has_preferences ? ' · has preferences' : ''}`));
        list.append(row);
      }
    };
    picker.append(search, list);
    tree.prepend(picker);
    search.oninput();
    search.focus();
    showFile(false);
  }
  async function refreshRules() {
    const ticket = ++rulesTicket;
    const stale = () => !current() || ticket !== rulesTicket;
    try {
      const result = coreData(await post('/root/operations/preferences_list', {}));
      if (stale()) return;
      skills = result.skills || []; rules = result.preferences || []; rulesError = '';
    } catch (error) {
      if (stale()) return;
      rulesError = reason(error);
    }
    paintRules();
    const picker = tree.querySelector('.agentic-layer-picker');
    if (picker) showPicker(picker.querySelector('input').value);
  }
  function paintRules() {
    if (!selected) return;
    const status = file.querySelector('[data-rule-status]'), owner = file.querySelector('[data-owner-rule]');
    if (status) {
      const rule = rules.find(item => item.path === selected.path);
      status.textContent = rulesError ? `Status unavailable: ${rulesError}` : rule ? `Status: ${rule.status}${rule.reason ? ' — ' + rule.reason : ''}`
        : selected.isNew ? 'New preferences' : 'Status unavailable.';
    }
    if (!owner) return;
    const wanted = agenticLayerSkillName(saved), matches = skills.filter(skill => skill.name === wanted);
    owner.hidden = !matches.length;
    if (!matches.length) return;
    owner.textContent = matches.some(skill => skill.has_preferences) ? 'Preferences' : 'Add preferences';
    owner.onclick = () => matches.length === 1 ? openRule(matches[0]) : showPicker(matches[0].name);
  }
  function paintDirty() {
    const name = file.querySelector('[data-file-name]'), save = file.querySelector('[data-save]');
    if (name && selected) name.textContent = selected.path + (dirty() ? ' • unsaved' : '');
    if (save) save.disabled = saving || !dirty();
  }
  function paintFile(data) {
    editor?.destroy(); editor = null;
    selected = data; saved = data.content ?? ''; sha = data.sha256;
    state = data.text ? {lines: saved.split('\n'), statuses: {}} : null;
    const header = elt('header', 'agentic-layer-head'), title = elt('strong', 'agentic-layer-title');
    title.dataset.fileName = '';
    header.append(button('agentic-layer-back', '← Files', () => showFile(false)), title);
    const action = (className, label, flag, onclick) => {
      const node = button(className, label, onclick);
      node.dataset[flag] = '';
      header.append(node);
      return node;
    };
    if (data.path.endsWith('/SKILL.md') && data.text) action('btn-line btn-sm', 'Add preferences', 'ownerRule').hidden = true;
    if (data.editable) {
      if (!data.isNew) action('btn-line btn-sm', 'Delete', 'delete', deleteFile);
      if (data.text) action('btn-main btn-sm', 'Save', 'save', saveFile);
    }
    file.replaceChildren(header);
    if (data.extension) file.append(elt('p', 'agentic-layer-warning', `Comes from extension ${data.extension}. Its next update replaces this text; the old text stays in the layer's history.`));
    if (data.path.startsWith('user-preferences/scoped/skills/')) {
      const status = elt('p', 'agentic-layer-rule-status');
      status.dataset.ruleStatus = '';
      file.append(status);
    }
    const note = elt('div', 'agentic-layer-message');
    note.setAttribute('role', 'status');
    file.append(note);
    if (!data.text) file.append(elt('p', 'agentic-layer-unavailable', 'This file is not UTF-8 text.'));
    else {
      const surface = elt('div', 'agentic-layer-surface');
      file.append(surface);
      editor = ntLinesEditor({host: surface, state, plain: true, label: data.path, locked: () => !data.editable || saving, changed: paintDirty, save: saveFile});
    }
    paintRules(); paintDirty(); showFile(true);
  }
  function openRule(skill) {
    const path = `user-preferences/scoped/skills/${skill.key}.md`;
    if (skill.has_preferences) open(path); else startNew(path);
  }
  async function open(path, reload = false) {
    if (!reload && selected?.path === path) return showFile(true);
    if (saving || (!reload && !canLeave())) return;
    const ticket = ++loading, before = text();
    const latest = () => current() && ticket === loading;
    try {
      const data = coreData(await api('/root/agentic-layer/file?path=' + encodeURIComponent(path), {cache: 'no-store'}));
      if (!latest()) return;
      if (text() !== before) message().textContent = 'Your text changed while the file was opening.';
      else paintFile(data);
    } catch (error) { if (latest()) (selected ? message() : file).textContent = reason(error); }
  }
  async function write(request, done, isNew) {
    const {path} = selected;
    const here = () => current() && selected?.path === path;
    const note = message();
    loading++; saving = true; editor?.setEditable(false); paintDirty();
    note.replaceChildren();
    try {
      const result = coreData(await request(path));
      if (here()) done(result);
    } catch (error) {
      if (!here()) return;
      if (error.code !== 'revision_conflict' && !(isNew && error.code === 'conflict')) note.textContent = reason(error);
      else note.append(elt('span', '', isNew ? 'This file already exists. ' : 'This file changed since you opened it. '),
        button('btn-line btn-sm', 'Reload', () => open(path, true)));
    } finally {
      saving = false;
      if (here()) { editor?.setEditable(selected.editable); paintDirty(); }
    }
  }
  function saveFile() {
    if (saving || !selected?.editable || !dirty()) return;
    const content = text(), {isNew} = selected;
    return write(path => post(isNew ? '/root/agentic-layer/file/create' : '/root/agentic-layer/file',
      isNew ? {path, content} : {path, content, expected_sha256: sha}), result => {
      paintFile({...selected, isNew: false, content, sha256: result.sha256});
      void refreshTree(); void refreshRules();
    }, isNew);
  }
  function deleteFile() {
    if (saving || !selected?.editable || selected.isNew || !canLeave() || !confirm(`Delete ${selected.path}?`)) return;
    return write(path => post('/root/agentic-layer/file/delete', {path, expected_sha256: sha}), result => {
      if (result.deleted !== true) { message().textContent = 'The file was not deleted.'; return; }
      loading++; editor?.destroy(); editor = null; selected = state = null; saved = sha = '';
      file.replaceChildren(elt('p', 'agentic-layer-empty', 'Choose a file to view it.'));
      showFile(false);
      void refreshTree(); void refreshRules();
    });
  }
  void refreshTree(); void refreshRules();
  return {dirty, canLeave, dispose() { disposed = true; loading++; editor?.destroy(); root.replaceChildren(); }};
}
