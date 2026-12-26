const MAX_CALLS = 24;
const MAX_READS = 10;
const MAX_ITEMS = 500;
const MAX_CHANGES = 512;
const MAX_MESSAGE_BYTES = 25 * 1024 * 1024;
const MAX_PAGE_BYTES = 2 * MAX_MESSAGE_BYTES;
const MAX_CURSOR_BYTES = 1_000_000;
const PAGE_TIME_MS = 15_000;
const SYNC_EXPIRED = ['ErrorInvalidSyncStateData', 'ErrorSyncStateNotFound', 'ErrorInvalidWatermark', 'ErrorSyncStateNotSupported'];

export class OutlookCaptureError extends Error {
  constructor(code) {
    super(code);
    Object.assign(this, {name: 'OutlookCaptureError', code});
  }
}

function check(condition, code = 'outlook_capture_schema') {
  if (!condition) throw new OutlookCaptureError(code);
}

const typed = (type, fields) => ({__type: `${type}:#Exchange`, ...fields});
const FULL_FOLDER = typed('FolderResponseShape', {BaseShape: 'AllProperties'});
const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const isText = (value, size) => typeof value === 'string' && value.length > 0 && value.length <= size;
const isIdentifier = value => isText(value, 4096);
const isSyncState = value => isText(value, MAX_CURSOR_BYTES);
const isInstant = value => typeof value === 'string' && /(Z|[+-]\d\d:\d\d)$/.test(value) && Number.isFinite(Date.parse(value));
const isOptionalFlag = value => value === undefined || typeof value === 'boolean';
const isUnique = values => new Set(values).size === values.length;
const folderId = folder => folder?.FolderId?.Id;
const areFolders = value => Array.isArray(value) && value.every(folder => isObject(folder) && isIdentifier(folderId(folder)))
  && isUnique(value.map(folderId));
const changeId = change => change.Item?.ItemId?.Id ?? change.ItemId?.Id;
const hasContent = value => 'MimeContent' in value || 'Body' in value;
// Changes are saved in the cursor, outside the encrypted archive, so they may never carry content.
const areChanges = value => Array.isArray(value) && value.length <= MAX_CHANGES && value.every(change => isObject(change)
  && ['Create', 'Update', 'Delete', 'ReadFlagChange'].includes(change.ChangeType) && isIdentifier(changeId(change))
  && !hasContent(change) && (!change.Item || isObject(change.Item) && !hasContent(change.Item)));

/** The one response message; null for a missing item when that is allowed. */
function response(data, allowMissing = false) {
  const messages = data?.Body?.ResponseMessages?.Items;
  check(Array.isArray(messages) && messages.length === 1 && isObject(messages[0]));
  const [{ResponseCode: code, ResponseClass: outcome}] = messages;
  if (allowMissing && code === 'ErrorItemNotFound') return null;
  check(!SYNC_EXPIRED.includes(code), 'outlook_sync_state_expired');
  check((!code || code === 'NoError') && (!outcome || outcome === 'Success'), 'outlook_capture_provider_error');
  return messages[0];
}

function binding(call, config) {
  check(typeof call === 'function' && isObject(config) && typeof config.address === 'string'
    && /^[^\s@]+@[^\s@]+$/.test(config.address.trim()) && isInstant(config.start_at), 'outlook_capture_config');
  const cutover = Date.parse(config.start_at);
  // Changes after a finished baseline count as later than the cutover, which holds only once it has passed.
  check(cutover <= Date.now(), 'outlook_capture_config');
  return {address: config.address.trim().toLowerCase(), startAt: new Date(cutover).toISOString(), cutover};
}

function readCursor(cursor, address, startAt) {
  if ([null, undefined, ''].includes(cursor)) {
    return {version: 1, address, start_at: startAt, sent_folder_id: null, folders: [], states: [], queue: null, pending: null};
  }
  const valid = condition => check(condition, 'outlook_cursor_invalid');
  valid(typeof cursor === 'string' && Buffer.byteLength(cursor) <= MAX_CURSOR_BYTES);
  let state;
  try { state = JSON.parse(cursor); } catch { valid(false); }
  valid(isObject(state) && state.version === 1);
  check(state.address === address, 'outlook_account_mismatch');
  check(state.start_at === startAt, 'outlook_cutover_changed');
  const {states, queue, pending} = state;
  valid(isIdentifier(state.sent_folder_id) && areFolders(state.folders) && Array.isArray(states)
    && states.every(row => isObject(row) && isIdentifier(row.id) && typeof row.baseline === 'boolean'
      && (row.sync_state === null ? !row.baseline : isSyncState(row.sync_state))));
  const rows = new Map(states.map(row => [row.id, row]));
  valid(rows.size === states.length);
  valid(queue === null || Array.isArray(queue) && isUnique(queue) && queue.every(id => rows.has(id)));
  valid(pending === null || isObject(pending) && queue?.length && pending.folder_id === queue[0]
    && isSyncState(pending.next_sync_state) && typeof pending.caught_up === 'boolean'
    && pending.established === rows.get(queue[0]).baseline && areChanges(pending.changes)
    && Number.isInteger(pending.offset) && pending.offset >= 0 && pending.offset <= pending.changes.length);
  return state;
}

function mimeSize(value) {
  const code = 'outlook_complete_mime_unavailable';
  check(isText(value, Math.ceil(MAX_MESSAGE_BYTES / 3) * 4) && value.length % 4 === 0
    && /^[A-Za-z0-9+/]*={0,2}$/.test(value), code);
  const size = value.length / 4 * 3 - (value.endsWith('==') ? 2 : value.endsWith('=') ? 1 : 0);
  check(size <= MAX_MESSAGE_BYTES, code);
  return size;
}

async function sentFolder(request) {
  const {Folders: folders} = await request('GetFolder', {FolderShape: FULL_FOLDER,
    FolderIds: [typed('DistinguishedFolderId', {Id: 'sentitems'})]});
  check(Array.isArray(folders) && folders.length === 1 && isIdentifier(folderId(folders[0])));
  return folderId(folders[0]);
}

const itemRequest = id => ({
  ItemShape: typed('ItemResponseShape', {BaseShape: 'AllProperties', IncludeMimeContent: true, BodyType: 'Text'}),
  ItemIds: [typed('ItemId', {Id: id})]});

function soleItem({Items: found}, id) {
  check(Array.isArray(found) && found.length === 1 && isObject(found[0]) && found[0].ItemId?.Id === id);
  return found[0];
}

function capturedItem(raw, {id, sentId, provenance, folder, changedAt, isRead}) {
  for (const key of ['DateTimeSent', 'DateTimeReceived', 'DateTimeCreated', 'LastModifiedTime']) {
    check((raw[key] ?? null) === null || isInstant(raw[key]));
  }
  const dated = isInstant(raw.DateTimeSent);
  const isSent = raw.IsDraft !== true
    && (folder === sentId || raw.ParentFolderId?.Id === sentId || raw.IsFromMe === true && dated);
  check(!isSent || dated, 'outlook_cutover_evidence_missing');
  const {Value: mime, ...metadata} = raw.MimeContent;
  return {id, raw: {...raw, MimeContent: metadata, qorqut_change: {...provenance, mime_value_field: 'mime_base64'}},
    mime_base64: mime, is_sent: isSent, is_read: (isRead ?? raw.IsRead) === true, sent_at: raw.DateTimeSent ?? null,
    received_at: raw.DateTimeReceived ?? null, created_at: raw.DateTimeCreated ?? null,
    changed_at: changedAt ?? raw.LastModifiedTime ?? null, after_cutover: true};
}

/** One bounded page of changes after the cutover. The caller saves the returned cursor only once the items are archived. */
export async function capture({call, config, cursor = null, clock = Date.now}) {
  check(typeof clock === 'function', 'outlook_capture_config');
  const started = clock();
  check(Number.isFinite(started), 'outlook_capture_config');
  const {address, startAt, cutover} = binding(call, config);
  const state = readCursor(cursor, address, startAt);
  const items = [];
  let calls = 0, reads = 0, bytes = 0;
  const exhausted = () => calls >= MAX_CALLS || clock() - started >= PAGE_TIME_MS;

  async function request(action, body) {
    check(calls < MAX_CALLS, 'outlook_capture_limit');
    calls += 1;
    return response(await call(action, body));
  }

  // Only a complete catalog is used: a partial one would look like deleted folders.
  async function listFolders() {
    const folders = [];
    for (let offset = 0, last = false; !last;) {
      const {RootFolder: root} = await request('FindFolder', {Traversal: 'Deep', FolderShape: FULL_FOLDER,
        ParentFolderIds: [typed('DistinguishedFolderId', {Id: 'msgfolderroot'})],
        Paging: typed('IndexedPageView', {BasePoint: 'Beginning', Offset: offset, MaxEntriesReturned: 100})});
      check(isObject(root) && areFolders(root.Folders) && isOptionalFlag(root.IncludesLastItemInRange));
      folders.push(...root.Folders);
      last = root.IncludesLastItemInRange === true;
      check(areFolders(folders) && (last || Number.isInteger(root.IndexedPagingOffset) && root.IndexedPagingOffset > offset),
        'outlook_changes_gap');
      offset = root.IndexedPagingOffset;
    }
    return folders;
  }

  async function sync(row) {
    const result = await request('SyncFolderItems', {
      ItemShape: typed('ItemResponseShape', {BaseShape: 'IdOnly',
        AdditionalProperties: [typed('PropertyUri', {FieldURI: 'ItemLastModifiedTime'})]}),
      SyncFolderId: typed('TargetFolderId', {BaseFolderId: typed('FolderId', {Id: row.id})}),
      MaxChangesReturned: MAX_CHANGES, SyncScope: 'NormalItems',
      ...(row.sync_state === null ? {} : {SyncState: row.sync_state})});
    const changes = result.Changes?.Changes, caughtUp = result.IncludesLastItemInRange;
    check(isSyncState(result.SyncState) && areChanges(changes) && isOptionalFlag(caughtUp));
    check(result.SyncState !== row.sync_state || caughtUp === true, 'outlook_changes_gap');
    return {folder_id: row.id, next_sync_state: result.SyncState, caught_up: caughtUp === true, established: row.baseline,
      changes, offset: 0};
  }

  /** False when the page has no room for this change, which then stays pending. */
  async function take(change, row, {established, next_sync_state: next}) {
    if (items.length >= MAX_ITEMS) return false;
    const id = changeId(change), type = change.ChangeType;
    const changedAt = change.Item?.LastModifiedTime ?? change.LastModifiedTime;
    check(changedAt === undefined || isInstant(changedAt));
    if (!established) {
      // The first listing of a folder does not tell when something was read or deleted.
      if (type === 'Delete' || type === 'ReadFlagChange') return true;
      check(changedAt, 'outlook_cutover_evidence_missing');
      if (Date.parse(changedAt) < cutover) return true;
    }
    const provenance = {change, folder_id: row.id, sync_state: row.sync_state, next_sync_state: next,
      established_sync: established};
    if (type === 'Delete') {
      items.push({id, raw: {qorqut_change: provenance}, removed: true, is_sent: row.id === state.sent_folder_id,
        changed_at: changedAt ?? null, after_cutover: true});
      return true;
    }
    if (reads >= MAX_READS || exhausted()) return false;
    reads += 1;
    const raw = soleItem(await request('GetItem', itemRequest(id)), id);
    const size = mimeSize(raw.MimeContent?.Value);
    if (bytes + size > MAX_PAGE_BYTES) return false;
    bytes += size;
    items.push(capturedItem(raw, {id, sentId: state.sent_folder_id, provenance, folder: row.id, changedAt,
      isRead: type === 'ReadFlagChange' && typeof change.IsRead === 'boolean' ? change.IsRead : undefined}));
    return true;
  }

  state.sent_folder_id ??= await sentFolder(request);
  if (state.queue === null) {
    const known = new Map(state.states.map(row => [row.id, row]));
    state.folders = await listFolders();
    state.states = state.folders.filter(folder => typeof folder.FolderClass === 'string'
      && folder.FolderClass.startsWith('IPF.Note') && !/SearchFolder/i.test(folder.__type || ''))
      .map(folder => known.get(folderId(folder)) ?? {id: folderId(folder), sync_state: null, baseline: false});
    state.queue = state.states.map(row => row.id);
  }

  page: while (state.queue.length) {
    const row = state.states.find(({id}) => id === state.queue[0]);
    if (state.pending === null) {
      if (items.length >= MAX_ITEMS || exhausted()) break;
      state.pending = await sync(row);
    }
    const {pending} = state;
    for (; pending.offset < pending.changes.length; pending.offset += 1) {
      if (!await take(pending.changes[pending.offset], row, pending)) break page;
    }
    row.sync_state = pending.next_sync_state;
    row.baseline ||= pending.caught_up;
    state.queue.shift();
    if (!pending.caught_up) state.queue.push(row.id);
    state.pending = null;
  }

  const complete = !state.queue.length;
  if (complete) state.queue = null;
  const following = JSON.stringify(state);
  check(Buffer.byteLength(following) <= MAX_CURSOR_BYTES, 'outlook_capture_limit');
  check(complete || following !== cursor, 'outlook_cursor_did_not_advance');
  return {account_address: config.address, start_at: config.start_at, items, cursor: following, complete,
    folders: state.folders};
}

/** Reads messages of the collector's own queue again. That queue proves that they came after the cutover; it is not for
 * ids from anywhere else. */
export async function retrieve({call, config, ids}) {
  const {address, startAt} = binding(call, config);
  check(Array.isArray(ids) && ids.length <= MAX_READS && ids.every(isIdentifier) && isUnique(ids), 'outlook_capture_config');
  if (!ids.length) return [];
  const sentId = await sentFolder(async (action, body) => response(await call(action, body)));
  const items = [];
  let bytes = 0;
  for (const id of ids) {
    const provenance = {source: 'routing_retry', account_address: address, start_at: startAt,
      eligibility: 'durable_after_cutover_queue', native_id: id};
    let result = null;
    try {
      result = response(await call('GetItem', itemRequest(id)), true);
    } catch (error) {
      if (error?.code !== 'outlook_item_not_found') throw error;
    }
    if (result === null) {
      items.push({id, removed: true, after_cutover: true,
        raw: {qorqut_change: {...provenance, response_code: 'ErrorItemNotFound'}}});
      continue;
    }
    const raw = soleItem(result, id);
    bytes += mimeSize(raw.MimeContent?.Value);
    check(bytes <= MAX_PAGE_BYTES, 'outlook_capture_limit');
    items.push(capturedItem(raw, {id, sentId, provenance}));
  }
  return items;
}
