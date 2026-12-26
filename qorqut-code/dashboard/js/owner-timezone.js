const OWNER_TZ_ENDPOINT = '/root/operational-timezone';
const ownerTimezoneState = {adopting: null};

function ownerTimezoneZones() {
  let zones = [];
  try { zones = Intl.supportedValuesOf('timeZone'); } catch (_) {}
  return zones.includes('UTC') ? zones : ['UTC', ...zones];
}
function ownerTimezoneBrowserZone() {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch (_) { return ''; }
}
// "UTC-04:00"; '' for a zone this browser does not know.
function ownerTimezoneOffset(zone, at = new Date()) {
  try {
    const parts = new Intl.DateTimeFormat('en-US', {timeZone: zone, timeZoneName: 'longOffset'}).formatToParts(at);
    const name = parts.find(({type}) => type === 'timeZoneName')?.value || '';
    return name === 'GMT' ? 'UTC+00:00' : name.replace('GMT', 'UTC');
  } catch (_) { return ''; }
}
// Applies a saved zone to this page at once; the calendar's clock notices and redraws.
function ownerTimezoneApply(result) {
  sjConfigure(result.timezone);
  if (state.session) Object.assign(state.session, {operational_timezone: result.timezone, operational_timezone_source: result.source});
}
async function ownerTimezoneSave(zone) {
  const result = coreData(await post(OWNER_TZ_ENDPOINT, {timezone: zone}));
  ownerTimezoneApply(result);
  return result;
}
// Fills a never-chosen timezone with the browser's, once per page; a refusal keeps the current zone without retrying.
function ownerTimezoneAdopt(session) {
  if (session?.is_installation_owner !== true || session.operational_timezone_source === 'owner') return null;
  const zone = !ownerTimezoneState.adopting && ownerTimezoneBrowserZone();
  if (zone) ownerTimezoneState.adopting = ownerTimezoneSave(zone).catch(() => null);
  return ownerTimezoneState.adopting;
}
