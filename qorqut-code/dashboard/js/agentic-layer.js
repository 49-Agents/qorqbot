// The owner browses the authored layer here; all writes use its owner-only API.
const AGENTIC_LAYER_FOLDER = '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>';
const AGENTIC_LAYER_FILE = '<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M14 2v4a2 2 0 0 0 2 2h4"/>';
const AGENTIC_LAYER_LOCK = '<rect width="18" height="11" x="3" y="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>';
const agenticLayerIcon = inner => `<svg class="agentic-layer-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${inner}</svg>`;
function agenticLayerSkillName(content) {
  const block = content.replace(/\r\n/g, '\n').match(/^---\s*\n([\s\S]*?)\n---(?:\n|$)/);
  if (!block) return '';
  const match = block[1].match(/^name:\s*(.*?)\s*$/m);
  if (!match) return '';
  let name = match[1];
  if (name.length > 1 && (name[0] === '"' || name[0] === "'") && name.at(-1) === name[0]) name = name.slice(1, -1);
  return name;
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
  const dirty = () => !!state && state.lines.join('\n') !== saved;
  const canLeave = () => !saving && (!dirty() || confirm('This pane has unsaved edits. Discard them and leave?'));
  const node = (tag, cls, text) => { const el = document.createElement(tag); if (cls) el.className = cls; if (text != null) el.textContent = text; return el; };
  const rulePath = skill => `user-preferences/scoped/skills/${skill.key}.md`;
  const pluginPackageFolder = path => {
    const parts = path.split('/');
    return parts[0] === 'plugins' && parts.length >= 2 && /^[a-z0-9][a-z0-9._-]{0,63}$/.test(parts[1]);
  };
  const editableFolder = path => path === 'user-preferences' || path.startsWith('user-preferences/') || pluginPackageFolder(path);
  function newFile(folder, parent) {
    const old = parent.querySelector('.agentic-layer-new-form');
    if (old) { old.querySelector('input').focus(); return; }
    const form = node('form', 'agentic-layer-new-form'), input = node('input');
    input.placeholder = 'File name'; input.setAttribute('aria-label', 'File name'); input.required = true;
    const create = node('button', 'btn', 'Open'); create.type = 'submit';
    const cancel = node('button', 'btn', 'Cancel'); cancel.type = 'button'; cancel.onclick = () => form.remove();
    form.append(input, create, cancel); parent.prepend(form); input.focus();
    form.onsubmit = event => {
      event.preventDefault();
      const name = input.value.trim();
      if (!name || name === '.' || name === '..' || /[/\\]/.test(name)) { input.setCustomValidity('Enter a file name without slashes.'); input.reportValidity(); return; }
      input.setCustomValidity('');
      if (!canLeave()) return;
      loading++; paintFile({path: folder + '/' + name, content: '', text: true, editable: true, isNew: true}); form.remove();
    };
    input.oninput = () => input.setCustomValidity('');
  }
  function paintTree(nodes, parent, protectedArea = false, expanded = new Set()) {
    for (const entry of nodes) {
      const protectedFile = protectedArea || !!entry.protected;
      if (entry.type === 'folder') {
        const folder = node('details', 'agentic-layer-folder'), label = node('summary'); folder.dataset.path = entry.path; folder.open = expanded.has(entry.path);
        label.innerHTML = agenticLayerIcon(protectedFile ? AGENTIC_LAYER_LOCK : AGENTIC_LAYER_FOLDER); label.append(node('span', 'agentic-layer-name', entry.name));
        folder.append(label);
        const children = node('div', 'agentic-layer-children'); folder.append(children);
        if (!protectedFile && editableFolder(entry.path)) {
          const add = node('button', 'agentic-layer-tree-action', 'New file'); add.type = 'button'; add.onclick = () => newFile(entry.path, children); children.append(add);
        }
        paintTree(entry.children || [], children, protectedFile, expanded); parent.append(folder);
      } else {
        const button = node('button', 'agentic-layer-entry');
        button.innerHTML = agenticLayerIcon(protectedFile || !entry.editable ? AGENTIC_LAYER_LOCK : AGENTIC_LAYER_FILE); button.append(node('span', 'agentic-layer-name', entry.name));
        button.type = 'button'; button.dataset.path = entry.path; button.onclick = () => open(entry.path); parent.append(button);
      }
    }
  }
  async function refreshTree() {
    const ticket = ++treeTicket;
    try {
      const result = coreData(await api('/root/agentic-layer/tree', {cache: 'no-store'}));
      if (!current() || ticket !== treeTicket) return;
      const expanded = new Set(Array.from(tree.querySelectorAll('details[open]'), el => el.dataset.path));
      tree.replaceChildren();
      const all = node('button', 'btn agentic-layer-rule-picker', 'Preferences for all agents'); all.type = 'button'; all.onclick = () => open('user-preferences/SKILL.md'); tree.append(all);
      const picker = node('button', 'btn agentic-layer-rule-picker', 'Preferences for a skill'); picker.type = 'button'; picker.onclick = () => { showPicker(); void refreshRules(); }; tree.append(picker);
      paintTree(result.areas, tree, false, expanded);
    } catch (error) { if (current() && ticket === treeTicket) tree.textContent = error.serverMessage || error.message; }
  }
  function showPicker(name = '') {
    let picker = tree.querySelector('.agentic-layer-picker');
    if (picker) picker.remove();
    picker = node('div', 'agentic-layer-picker');
    const input = node('input'); input.type = 'search'; input.placeholder = 'Search skills'; input.setAttribute('aria-label', 'Search skills'); input.value = name;
    const list = node('div', 'agentic-layer-picker-list');
    const paint = () => {
      list.replaceChildren();
      if (rulesError) { list.append(node('p', '', rulesError)); return; }
      const query = input.value.toLowerCase().trim();
      const matches = skills.filter(skill => `${skill.name} ${skill.key}`.toLowerCase().includes(query));
      if (!matches.length) list.append(node('p', '', 'No skills found.'));
      for (const skill of matches) {
        const button = node('button', 'agentic-layer-entry'); button.type = 'button';
        button.append(node('span', '', `${skill.name} · ${skill.key}${skill.has_preferences ? ' · has preferences' : ''}`));
        button.onclick = () => { openRule(skill); picker.remove(); }; list.append(button);
      }
    };
    input.oninput = paint; picker.append(input, list); tree.prepend(picker); paint(); input.focus();
    shell.classList.remove('has-file');
  }
  async function refreshRules() {
    const ticket = ++rulesTicket;
    try {
      const result = coreData(await post('/root/operations/preferences_list', {}));
      if (!current() || ticket !== rulesTicket) return;
      skills = result.skills || []; rules = result.preferences || []; rulesError = '';
    } catch (error) { if (!current() || ticket !== rulesTicket) return; rulesError = error.serverMessage || error.message; }
    paintRuleDetails();
    const picker = tree.querySelector('.agentic-layer-picker');
    if (picker) showPicker(picker.querySelector('input').value);
  }
  function paintRuleDetails() {
    if (!selected) return;
    const status = file.querySelector('[data-rule-status]');
    if (status) {
      const rule = rules.find(item => item.path === selected.path);
      status.textContent = rulesError ? `Status unavailable: ${rulesError}` : rule ? `Status: ${rule.status}${rule.reason ? ' — ' + rule.reason : ''}` : selected.isNew ? 'New preferences' : 'Status unavailable.';
    }
    const owner = file.querySelector('[data-owner-rule]');
    if (owner) {
      const matches = skills.filter(skill => skill.name === agenticLayerSkillName(saved));
      owner.hidden = !matches.length;
      if (matches.length) {
        owner.textContent = matches.some(skill => skill.has_preferences) ? 'Preferences' : 'Add preferences';
        owner.onclick = () => { if (matches.length === 1) openRule(matches[0]); else showPicker(matches[0].name); };
      }
    }
  }
  const paintDirty = () => {
    const name = file.querySelector('[data-file-name]'), button = file.querySelector('[data-save]');
    if (name && selected) name.textContent = selected.path + (dirty() ? ' • unsaved' : '');
    if (button) button.disabled = saving || !dirty();
  };
  function paintFile(data) {
    editor?.destroy(); editor = null;
    selected = data; saved = data.content ?? ''; sha = data.sha256;
    state = data.text ? {lines: saved.split('\n'), statuses: {}} : null;
    file.replaceChildren();
    const header = node('header', 'agentic-layer-head'), back = node('button', 'agentic-layer-back', '← Files');
    back.type = 'button'; back.onclick = () => shell.classList.remove('has-file');
    const title = node('strong', 'agentic-layer-title'); title.dataset.fileName = ''; header.append(back, title);
    if (data.path.endsWith('/SKILL.md') && data.text) { const owner = node('button', 'btn', 'Add preferences'); owner.type = 'button'; owner.dataset.ownerRule = ''; owner.hidden = true; header.append(owner); }
    if (data.editable) {
      if (!data.isNew) { const remove = node('button', 'btn', 'Delete'); remove.type = 'button'; remove.dataset.delete = ''; remove.onclick = deleteFile; header.append(remove); }
      if (data.text) { const save = node('button', 'btn agentic-layer-save', 'Save'); save.type = 'button'; save.dataset.save = ''; save.onclick = saveFile; header.append(save); }
    }
    file.append(header);
    if (data.extension) file.append(node('p', 'agentic-layer-warning', `Comes from extension ${data.extension}. Its next update replaces this text; the old text stays in the layer's history.`));
    if (data.path.startsWith('user-preferences/scoped/skills/')) { const status = node('p', 'agentic-layer-rule-status'); status.dataset.ruleStatus = ''; file.append(status); }
    const message = node('div', 'agentic-layer-message'); message.setAttribute('role', 'status'); file.append(message);
    if (!data.text) file.append(node('p', 'agentic-layer-unavailable', 'This file is not UTF-8 text.'));
    else {
      const surface = node('div', 'agentic-layer-surface'); file.append(surface);
      editor = ntLinesEditor({host: surface, state, plain: true, label: data.path, locked: () => !data.editable || saving, changed: paintDirty, save: saveFile});
    }
    paintRuleDetails(); paintDirty(); shell.classList.add('has-file');
  }
  function openRule(skill) {
    const path = rulePath(skill);
    if (skill.has_preferences) open(path);
    else {
      if (selected?.path === path) { shell.classList.add('has-file'); return; }
      if (!canLeave()) return;
      loading++; paintFile({path, content: '', text: true, editable: true, isNew: true});
    }
  }
  async function open(path, reload = false) {
    if (!reload && selected?.path === path) { shell.classList.add('has-file'); return; }
    if (saving || (!reload && !canLeave())) return;
    const ticket = ++loading, previous = state?.lines.join('\n');
    try {
      const data = coreData(await api('/root/agentic-layer/file?path=' + encodeURIComponent(path), {cache: 'no-store'}));
      if (current() && ticket === loading) {
        if (state?.lines.join('\n') !== previous) { file.querySelector('.agentic-layer-message').textContent = 'Your text changed while the file was opening.'; return; }
        paintFile(data);
      }
    } catch (error) {
      if (current() && ticket === loading) {
        if (selected) file.querySelector('.agentic-layer-message').textContent = error.serverMessage || error.message;
        else file.textContent = error.serverMessage || error.message;
      }
    }
  }
  async function saveFile() {
    if (saving || !selected?.editable || !dirty()) return;
    const value = state.lines.join('\n'), path = selected.path, isNew = selected.isNew;
    loading++;
    saving = true; editor.setEditable(false); paintDirty();
    const message = file.querySelector('.agentic-layer-message'); message.replaceChildren();
    try {
      const result = coreData(await post(isNew ? '/root/agentic-layer/file/create' : '/root/agentic-layer/file', isNew ? {path, content: value} : {path, content: value, expected_sha256: sha}));
      if (!current() || selected?.path !== path) return;
      saved = value; sha = result.sha256; selected.isNew = false;
      paintFile({...selected, content: value, sha256: sha});
      void refreshTree(); void refreshRules();
    } catch (error) {
      if (!current() || selected?.path !== path) return;
      if (error.code === 'revision_conflict' || (isNew && error.code === 'conflict')) {
        message.append(node('span', '', isNew ? 'This file already exists. ' : 'This file changed since you opened it. '));
        const reload = node('button', '', 'Reload'); reload.type = 'button'; reload.onclick = () => open(path, true); message.append(reload);
      } else message.textContent = error.serverMessage || error.message;
    } finally {
      saving = false;
      if (current() && selected?.path === path) { editor.setEditable(selected.editable); paintDirty(); }
    }
  }
  async function deleteFile() {
    if (saving || !selected?.editable || selected.isNew || !canLeave() || !confirm(`Delete ${selected.path}?`)) return;
    const path = selected.path, message = file.querySelector('.agentic-layer-message'); message.replaceChildren();
    loading++; saving = true; editor?.setEditable(false); paintDirty();
    try {
      const result = coreData(await post('/root/agentic-layer/file/delete', {path, expected_sha256: sha}));
      if (!current() || selected?.path !== path) return;
      if (result.deleted !== true) { message.textContent = 'The file was not deleted.'; return; }
      loading++; editor?.destroy(); editor = null; selected = null; state = null; saved = ''; sha = '';
      file.replaceChildren(node('p', 'agentic-layer-empty', 'Choose a file to view it.')); shell.classList.remove('has-file');
      void refreshTree(); void refreshRules();
    } catch (error) {
      if (!current() || selected?.path !== path) return;
      if (error.code === 'revision_conflict') {
        message.append(node('span', '', 'This file changed since you opened it. '));
        const reload = node('button', '', 'Reload'); reload.type = 'button'; reload.onclick = () => open(path, true); message.append(reload);
      } else message.textContent = error.serverMessage || error.message;
    } finally { saving = false; if (current() && selected?.path === path) { editor?.setEditable(selected.editable); paintDirty(); } }
  }
  void refreshTree(); void refreshRules();
  return {dirty, canLeave, dispose() { disposed = true; loading++; editor?.destroy(); root.replaceChildren(); }};
}
