// `value` is an ISO text or epoch milliseconds; a time slightly ahead of this clock is "just now".
function ageText(value, now = Date.now()) {
  const time = typeof value === 'number' ? value : Date.parse(value || '');
  if (!Number.isFinite(time)) return '';
  const minutes = Math.max(0, Math.floor((now - time) / 60000));
  if (minutes < 60) return minutes < 1 ? 'just now' : `${minutes} min ago`;
  const [size, unit] = minutes < 1440 ? [60, 'hour'] : [1440, 'day'], count = Math.floor(minutes / size);
  return `${count} ${unit}${count === 1 ? '' : 's'} ago`;
}
function relativeDueTime(value, now = Date.now()) {
  const ahead = value ? new Date(value).getTime() - now : NaN;
  if (!Number.isFinite(ahead)) return '—';
  const amount = Math.abs(ahead);
  if (amount < 30000) return 'now';
  const [size, unit] = amount < 3600000 ? [60000, 'minute'] : amount < 86400000 ? [3600000, 'hour'] : [86400000, 'day'];
  const count = Math.max(1, Math.round(amount / size));
  const span = `${count} ${unit}${count === 1 ? '' : 's'}`;
  return ahead > 0 ? `in ${span}` : `${span} ago`;
}
if (typeof module !== 'undefined') module.exports = {ageText};
