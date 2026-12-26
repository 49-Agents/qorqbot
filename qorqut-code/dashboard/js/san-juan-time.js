// SJ_ZONE is the installation's time zone (UTC until configured); plain 'YYYY-MM-DD' dates carry no zone.
let SJ_ZONE = 'UTC', SJ_LABEL = 'UTC time';
function sjFormatter(zone) {
  const cache = sjFormatter.cache ||= new Map();
  let format = cache.get(zone);
  if (!format) {
    const two = '2-digit';
    cache.set(zone, format = new Intl.DateTimeFormat('en-US', {timeZone: zone, hourCycle: 'h23', year: 'numeric', month: two, day: two, hour: two, minute: two}));
  }
  return format;
}
function sjConfigure(config) {
  const zone = typeof config === 'string' ? config : config?.operational_timezone || config?.timezone || config?.real_time?.zone;
  if (zone == null) return;
  if (!zone || typeof zone !== 'string') throw new Error('Invalid operational timezone');
  sjFormatter(zone); // throws on an unknown zone before anything changes
  SJ_ZONE = zone;
  SJ_LABEL = `${zone} time`;
}
function sjParts(value, zone = SJ_ZONE) {
  if (value == null || value === '') return null;
  const instant = new Date(value);
  if (Number.isNaN(instant.getTime())) return null;
  const at = {};
  for (const {type, value: text} of sjFormatter(zone).formatToParts(instant)) at[type] = text;
  return {date: [at.year, at.month, at.day].join('-'), hour: +at.hour, time: `${at.hour}:${at.minute}`};
}
const sjDate = (value, zone = SJ_ZONE) => sjParts(value, zone)?.date || '';
const sjTime = (value, zone = SJ_ZONE) => sjParts(value, zone)?.time || '';
const sjToday = (now = Date.now()) => sjDate(now);
const sjAddDays = (date, days) => {
  const noon = new Date(`${date}T12:00:00Z`);
  noon.setUTCDate(noon.getUTCDate() + days);
  return noon.toISOString().slice(0, 10);
};
const sjDayLabel = (date, options = {}) => new Date(`${date}T12:00:00Z`).toLocaleDateString(undefined, {month: 'short', day: 'numeric', timeZone: 'UTC', ...options});
function sjDateTime(value, options = {dateStyle: 'medium', timeStyle: 'short'}, zone = SJ_ZONE) {
  const instant = new Date(value);
  return value && !Number.isNaN(instant.getTime()) ? instant.toLocaleString(undefined, {...options, timeZone: zone}) : '';
}
// Wall minute to instant: Invalid Date for a skipped wall time, the first of the two for a repeated one.
function sjInstant(date, hour = 0, minute = 0) {
  const ymd = /^(\d{4})-(\d\d)-(\d\d)$/.exec(date), within = (n, max) => Number.isInteger(n) && n >= 0 && n <= max;
  if (!ymd || !within(hour, 23) || !within(minute, 59)) return new Date(NaN);
  const wall = Date.UTC(+ymd[1], ymd[2] - 1, +ymd[3], hour, minute), found = [];
  for (let days = -2; days <= 2; days++) {
    const probe = wall + days * 86400000, seen = sjParts(probe);
    const candidate = wall - (Date.parse(`${seen.date}T${seen.time}Z`) - probe);
    const back = sjParts(candidate);
    if (back.date === date && back.hour === hour && +back.time.slice(3) === minute) found.push(candidate);
  }
  return new Date(found.length ? Math.min(...found) : NaN);
}
