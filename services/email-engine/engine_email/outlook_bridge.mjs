import {createHash} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {pathToFileURL} from 'node:url';

const MAIL_HOSTS = ['outlook.cloud.microsoft', 'outlook.office.com', 'outlook.office365.com'];
const MAX_BYTES = 80 * 1024 * 1024;
const PAGE_SIZE = 500;
const MAX_LOOKUP_CALLS = 24;
const WRITES = ['CreateItem', 'UpdateItem'];
const ACTIONS = [...WRITES, 'GetItem', 'FindItem', 'FindFolder', 'GetFolder', 'SyncFolderItems'];
const SYNC_EXPIRED = ['ErrorInvalidSyncStateData', 'ErrorSyncStateNotFound', 'ErrorInvalidWatermark', 'ErrorSyncStateNotSupported'];

// The service wants __type to be the first field of an object.
const typed = (type, fields) => ({__type: `${type}:#Exchange`, ...fields});
const FULL_ITEM = typed('ItemResponseShape', {BaseShape: 'AllProperties', IncludeMimeContent: true, BodyType: 'Text'});
const property = FieldURI => typed('PropertyUri', {FieldURI});
const namedFolder = Id => typed('DistinguishedFolderId', {Id});

export class BridgeError extends Error {
  /** uncertain: the write may have taken effect */
  constructor(code, uncertain = false) {
    super(code);
    Object.assign(this, {code, uncertain});
  }
}

function check(condition, code, uncertain) {
  if (!condition) throw new BridgeError(code, uncertain);
}

function identifier(value) {
  check(typeof value === 'string' && value && value.length <= 4096 && !/[\r\n]/.test(value), 'outlook_identifier_invalid');
  return value;
}

function responses(data) {
  const found = data?.Body?.ResponseMessages?.Items;
  check(Array.isArray(found) && found.length, 'outlook_response_invalid');
  return found;
}

const itemsOf = data => responses(data).flatMap(message => message.Items || []);

export async function getItem(call, id) {
  const found = itemsOf(await call('GetItem', {ItemShape: FULL_ITEM, ItemIds: [typed('ItemId', {Id: identifier(id)})]}));
  check(found.length === 1 && found[0].ItemId?.Id === id && found[0].MimeContent?.Value, 'outlook_message_incomplete');
  return found[0];
}

/** The one item with this Message-ID or null. The service cannot filter by it, so all identifiers of the folders are read. */
export async function findItem(call, internetId, selected = ['drafts', 'sentitems']) {
  identifier(internetId);
  const matches = [];
  let calls = 0;
  for (const name of selected) {
    const seen = new Set();
    let offset = 0, total, last = false;
    while (!last) {
      calls += 1;
      check(calls <= MAX_LOOKUP_CALLS, 'outlook_lookup_limit');
      const root = responses(await call('FindItem', {Traversal: 'Shallow',
        ItemShape: typed('ItemResponseShape', {BaseShape: 'IdOnly', AdditionalProperties: [property('InternetMessageId')]}),
        ParentFolderIds: [namedFolder(name)],
        Paging: typed('IndexedPageView', {BasePoint: 'Beginning', Offset: offset, MaxEntriesReturned: PAGE_SIZE}),
      }))[0].RootFolder;
      total ??= root?.TotalItemsInView;
      check(Array.isArray(root?.Items) && Number.isInteger(total) && root.TotalItemsInView === total, 'outlook_lookup_changed');
      for (const item of root.Items) {
        const id = identifier(item.ItemId?.Id);
        check(!seen.has(id), 'outlook_lookup_changed');
        seen.add(id);
        if (item.InternetMessageId === internetId) matches.push(id);
      }
      check(matches.length <= 1, 'outlook_lookup_ambiguous');
      last = root.IncludesLastItemInRange === true;
      check(last ? seen.size === total : Number.isInteger(root.IndexedPagingOffset) && root.IndexedPagingOffset > offset,
        'outlook_lookup_changed');
      offset = root.IndexedPagingOffset;
    }
  }
  if (!matches.length) return null;
  check(calls < MAX_LOOKUP_CALLS, 'outlook_lookup_limit');
  const item = await getItem(call, matches[0]);
  check(item.InternetMessageId === internetId, 'outlook_lookup_changed');
  return item;
}

async function create(call, {mime_base64: mime}) {
  check(typeof mime === 'string' && mime.length <= 36 * 1024 * 1024, 'outlook_mime_invalid');
  const found = itemsOf(await call('CreateItem', {MessageDisposition: 'SaveOnly', SendOnNotFoundError: false,
    SavedItemFolderId: typed('TargetFolderId', {BaseFolderId: namedFolder('drafts')}),
    Items: [typed('Message', {MimeContent: {CharacterSet: 'UTF-8', Value: mime}})], ItemShape: FULL_ITEM}));
  check(found.length === 1 && found[0].ItemId?.Id, 'outlook_draft_result_missing', true);
  return found[0].MimeContent?.Value ? found[0] : getItem(call, found[0].ItemId.Id);
}

async function send(call, args) {
  const draft = await getItem(call, args.id);
  const digest = createHash('sha256').update(Buffer.from(draft.MimeContent.Value, 'base64')).digest('hex');
  check(draft.IsDraft === true && draft.InternetMessageId === args.internet_message_id && draft.Subject === args.subject
    && args.change_key && draft.ItemId.ChangeKey === args.change_key && digest === args.mime_sha256, 'outlook_send_draft_changed');
  // The web service has no SendItem: rewriting the same subject with SendAndSaveCopy sends the draft as it is.
  const response = await call('UpdateItem', {
    ItemChanges: [typed('ItemChange', {ItemId: draft.ItemId, Updates: [typed('SetItemField', {Path: property('Subject'),
      Item: typed('Message', {Subject: draft.Subject})})]})],
    ConflictResolution: 'NeverOverwrite', MessageDisposition: 'SendAndSaveCopy',
    SendCalendarInvitationsOrCancellations: 'SendToNone', SuppressReadReceipts: true, SendOnNotFoundError: false,
    ItemShape: typed('ItemResponseShape', {BaseShape: 'IdOnly'})});
  return {accepted: true, provider_response: response};
}

export async function dispatch({call, config, command, args = {}}) {
  switch (command) {
    case 'status': return {available: true, account_address: config.address};
    case 'get': return getItem(call, args.id);
    case 'find': return findItem(call, args.internet_message_id, args.sent_only ? ['sentitems'] : undefined);
    case 'create': return create(call, args);
    case 'send': return send(call, args);
    // Loaded on use, so that the readiness check needs this file alone.
    case 'capture': return (await import('./outlook_capture.mjs')).capture({call, config, cursor: args.cursor ?? null});
    case 'retrieve': return (await import('./outlook_capture.mjs')).retrieve({call, config, ids: args.ids});
    case 'quota': return (await import('./outlook_quota.mjs')).quota({call, config, since: args.since});
    default: throw new BridgeError('outlook_command_invalid');
  }
}

export async function loadPlaywright() {
  try {
    return await import('playwright-core');
  } catch (error) {
    throw new BridgeError(error?.code === 'ERR_MODULE_NOT_FOUND' ? 'outlook_dependency_missing' : 'outlook_dependency_unusable');
  }
}

/** Offline check that the pinned client lies in the node_modules beside this file; one of a parent directory does not count. */
export async function dependencyReadiness() {
  const read = name => {
    try { return JSON.parse(readFileSync(new URL(name, import.meta.url), 'utf8')); } catch { return undefined; }
  };
  const pinned = read('package.json')?.dependencies?.['playwright-core'];
  check(typeof pinned === 'string' && /^\d+\.\d+\.\d+$/.test(pinned), 'outlook_dependency_manifest_invalid');
  const installed = read('node_modules/playwright-core/package.json');
  check(installed !== undefined, 'outlook_dependency_missing');
  check(installed?.name === 'playwright-core', 'outlook_dependency_unusable');
  check(installed.version === pinned, 'outlook_dependency_version_mismatch');
  const {chromium} = await loadPlaywright();
  check(typeof chromium?.connectOverCDP === 'function', 'outlook_dependency_unusable');
  return {dependency: 'playwright-core', version: pinned};
}

// Runs inside the mail page, so it can use nothing of this module.
async function post({action, body, headers, timeout, maximum}) {
  if (location.protocol !== 'https:'
    || !['outlook.cloud.microsoft', 'outlook.office.com', 'outlook.office365.com'].includes(location.hostname)) {
    return {account_changed: true};
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    const response = await fetch(`/owa/service.svc?action=${action}&app=Mail`, {method: 'POST', credentials: 'include',
      signal: controller.signal, headers: {...headers, 'content-type': 'application/json; charset=utf-8', action},
      body: JSON.stringify({__type: `${action}JsonRequest:#Exchange`,
        Header: {__type: 'JsonRequestHeaders:#Exchange', RequestServerVersion: 'V2018_01_08'},
        Body: {__type: `${action}Request:#Exchange`, ...body}})});
    const reader = response.body.getReader(), decoder = new TextDecoder();
    let text = '', size = 0;
    for (let part = await reader.read(); !part.done; part = await reader.read()) {
      size += part.value.byteLength;
      if (size > maximum) {
        await reader.cancel();
        return {oversized: true};
      }
      text += decoder.decode(part.value, {stream: true});
    }
    return {status: response.status, data: JSON.parse(text + decoder.decode())};
  } catch {
    return {connection_failed: true};
  } finally {
    clearTimeout(timer);
  }
}

function endpointOf(config) {
  check(Number.isInteger(config?.timeout_seconds) && config.timeout_seconds >= 1 && config.timeout_seconds <= 120,
    'outlook_timeout_invalid');
  const url = new URL(config.cdp_url);
  check(['http:', 'ws:'].includes(url.protocol) && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)
    && !(url.username || url.password || url.search || url.hash), 'outlook_endpoint_invalid');
  check(typeof config.address === 'string' && /^[^\s@]+@[^\s@]+$/.test(config.address), 'outlook_account_invalid');
  return config.cdp_url;
}

/** Opens or reuses the mail tab of the signed-in browser; call(action, body) then speaks for that page.
 * The page's own requests lend their authorization, which stays in this process. */
export async function session(config) {
  const endpoint = endpointOf(config), timeout = config.timeout_seconds * 1000;
  const {chromium} = await loadPlaywright();
  const browser = await chromium.connectOverCDP(endpoint, {timeout});
  const context = browser.contexts()[0];
  check(context, 'outlook_browser_context_missing');
  const onMailHost = page => MAIL_HOSTS.includes(new URL(page.url()).hostname);
  const name = `qorqut-email:${config.address.toLowerCase()}`;
  let page;
  for (const candidate of context.pages()) {
    if (onMailHost(candidate) && await candidate.evaluate(() => window.name).catch(() => '') === name) {
      page = candidate;
      break;
    }
  }
  page ??= await context.newPage();

  let headers;
  const listener = async request => {
    try {
      const url = new URL(request.url());
      if (url.protocol !== 'https:' || !MAIL_HOSTS.includes(url.hostname) || url.pathname !== '/owa/service.svc') return;
      const {authorization, 'x-anchormailbox': anchor} = await request.allHeaders();
      if (authorization) headers = {authorization, 'x-anchormailbox': anchor || config.address};
    } catch { /* A closed page shows up below as a session without headers. */ }
  };
  page.on('request', listener);
  const mailbox = () => page.getByRole('treeitem', {name: config.address, exact: true});
  await page.goto('https://outlook.cloud.microsoft/mail/', {waitUntil: 'domcontentloaded', timeout});
  await page.evaluate(value => { window.name = value; }, name);
  await mailbox().waitFor({timeout});
  const deadline = Date.now() + Math.min(timeout, 20_000);
  while (!headers && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 100));
  check(headers, 'outlook_session_unavailable');

  async function call(action, body) {
    check(ACTIONS.includes(action), 'outlook_action_invalid');
    const write = WRITES.includes(action);
    let result;
    try {
      // A page that left the account counts as a failed connection as well.
      check(onMailHost(page) && await mailbox().count() === 1, 'outlook_account_changed');
      result = await page.evaluate(post, {action, body, headers, timeout, maximum: MAX_BYTES});
    } catch {
      throw new BridgeError('outlook_connection_failed', write);
    }
    check(!result.account_changed, 'outlook_account_changed');
    check(!result.connection_failed, 'outlook_connection_failed', write);
    check(!result.oversized, 'outlook_response_too_large', write);
    check(![401, 403].includes(result.status), 'outlook_session_unavailable', write);
    check(result.status === 200, 'outlook_request_failed', write);
    const messages = result.data?.Body?.ResponseMessages?.Items;
    check(Array.isArray(messages) && messages.length, 'outlook_response_invalid', write);
    for (const {ResponseCode: code} of messages) {
      check(!SYNC_EXPIRED.includes(code), 'outlook_sync_state_expired');
      check(code !== 'ErrorItemNotFound', 'outlook_item_not_found');
      check(code === 'NoError', 'outlook_provider_rejected', write);
    }
    return result.data;
  }

  return {call, page, browser, dispose() {
    headers = undefined;
    page.off('request', listener);
  }};
}

async function serve() {
  const chunks = [];
  let size = 0;
  for await (const chunk of process.stdin) {
    size += chunk.length;
    check(size <= MAX_BYTES, 'outlook_input_too_large');
    chunks.push(chunk);
  }
  const {config, command, args} = JSON.parse(Buffer.concat(chunks).toString('utf8'));
  const opened = await session(config);
  try {
    return output(await dispatch({call: opened.call, config, command, args}), ['create', 'send'].includes(command));
  } finally {
    opened.dispose();
  }
}

function output(result, write) {
  const text = JSON.stringify({ok: true, result});
  check(Buffer.byteLength(text) <= MAX_BYTES, 'outlook_output_too_large', write);
  return text;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  // Exits without closing the browser, which other work may be using.
  const answer = (text, status) => process.stdout.write(text, () => process.exit(status));
  (process.argv[2] === '--check-dependencies' ? dependencyReadiness().then(output) : serve()).then(text => answer(text, 0), error => {
    const code = /^outlook_[a-z_]+$/.test(error?.code) ? error.code : 'outlook_bridge_unavailable';
    answer(JSON.stringify({ok: false, error: code, uncertain: Boolean(error?.uncertain)}), 1);
  });
}
