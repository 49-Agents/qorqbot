const MAX_CALLS = 24;
const PAGE_SIZE = 500;

export class OutlookQuotaError extends Error {
  constructor(code) {
    super(code);
    Object.assign(this, {name: 'OutlookQuotaError', code});
  }
}

function check(condition, code = 'outlook_quota_schema') {
  if (!condition) throw new OutlookQuotaError(code);
}

const typed = (type, fields) => ({__type: `${type}:#Exchange`, ...fields});
const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const isIdentifier = value => typeof value === 'string' && value.length > 0 && value.length <= 4096 && !/[\r\n]/.test(value);
const isMessageId = value => isIdentifier(value) && /^(<[^<>\s@]+@[^<>\s@]+>|[^<>\s@]+@[^<>\s@]+)$/.test(value.trim());

function address(value) {
  const text = typeof value === 'string' && value.length <= 320 ? value.trim().toLowerCase() : '';
  return /^[^\s@]+@[^\s@]+$/.test(text) ? text : null;
}

/** Milliseconds, or NaN for anything but a real date and time with an offset. */
function instant(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d\d-\d\dT([01]\d|2[0-3])(:[0-5]\d){2}(\.\d{1,9})?(Z|[+-]\d\d:\d\d)$/.test(value)) {
    return NaN;
  }
  const date = value.slice(0, 10), midnight = Date.parse(date);
  // Date.parse turns 30 February into 2 March.
  return Number.isFinite(midnight) && new Date(midnight).toISOString().startsWith(date) ? Date.parse(value) : NaN;
}

function rootFolder(data) {
  const messages = data?.Body?.ResponseMessages?.Items;
  check(Array.isArray(messages) && messages.length === 1 && isObject(messages[0]));
  const [{ResponseCode: code, ResponseClass: outcome, RootFolder: root}] = messages;
  check((!code || code === 'NoError') && (!outcome || outcome === 'Success'), 'outlook_quota_provider_error');
  check(isObject(root) && Array.isArray(root.Items) && root.Items.length <= PAGE_SIZE
    && Number.isSafeInteger(root.TotalItemsInView) && root.TotalItemsInView >= 0
    && [undefined, true, false].includes(root.IncludesLastItemInRange));
  return root;
}

/** Metadata of everything this account sent after since; an incomplete listing is an error, never a partial result. */
export async function quota({call, config, since}) {
  const account = address(config?.address), cutoff = instant(since);
  check(typeof call === 'function' && account && Number.isFinite(cutoff), 'outlook_quota_config');
  const seen = new Set(), items = [];
  let total, offset = 0;
  for (let calls = 0; calls < MAX_CALLS; calls += 1) {
    const root = rootFolder(await call('FindItem', {Traversal: 'Shallow',
      ItemShape: typed('ItemResponseShape', {BaseShape: 'IdOnly', AdditionalProperties:
        ['InternetMessageId', 'DateTimeSent', 'From', 'IsDraft'].map(FieldURI => typed('PropertyUri', {FieldURI}))}),
      ParentFolderIds: [typed('DistinguishedFolderId', {Id: 'sentitems'})],
      Paging: typed('IndexedPageView', {BasePoint: 'Beginning', Offset: offset, MaxEntriesReturned: PAGE_SIZE})}));
    total ??= root.TotalItemsInView;
    check(total === root.TotalItemsInView, 'outlook_quota_changed');
    for (const item of root.Items) {
      check(isObject(item) && isIdentifier(item.ItemId?.Id) && typeof item.IsDraft === 'boolean'
        && !['MimeContent', 'Body', 'UniqueBody', 'NormalizedBody'].some(key => key in item));
      check(!seen.has(item.ItemId.Id) && seen.size < total, 'outlook_quota_changed');
      seen.add(item.ItemId.Id);
      if (item.IsDraft) continue;
      const sentAt = instant(item.DateTimeSent);
      check(Number.isFinite(sentAt));
      // Old items may show a directory name instead of an address, so they are passed over before that is checked.
      if (sentAt < cutoff) continue;
      const sender = address(item.From?.Mailbox?.EmailAddress);
      check(sender && isMessageId(item.InternetMessageId));
      if (sender === account) items.push(item);
    }
    if (root.IncludesLastItemInRange === true) {
      check(seen.size === total, 'outlook_quota_changed');
      return {account_address: config.address, since, items, complete: true};
    }
    check(Number.isSafeInteger(root.IndexedPagingOffset) && root.IndexedPagingOffset > offset, 'outlook_quota_changed');
    offset = root.IndexedPagingOffset;
  }
  throw new OutlookQuotaError('outlook_quota_limit');
}
