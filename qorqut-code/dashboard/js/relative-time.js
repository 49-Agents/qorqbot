// The one wording for how long ago something happened: "just now", "5 min ago", "2 hours ago", "3 days ago". `value` is an ISO
// text or a time in milliseconds; an unreadable one gives an empty text, and a time slightly ahead of this clock is "just now".
function ageText(value, now = Date.now()) {
  const time = typeof value === 'number' ? value : Date.parse(value || '');
  if (!Number.isFinite(time)) return '';
  const minutes = Math.max(0, Math.floor((now - time) / 60000));
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes} min ago`;
  const days = Math.floor(minutes / 1440), count = days || Math.floor(minutes / 60);
  return `${count} ${days ? 'day' : 'hour'}${count === 1 ? '' : 's'} ago`;
}
// Relative due times use elapsed minutes, hours and days in every review surface.
function relativeDueTime(value, now = Date.now()) {
  if (!value) return '—';
  const difference = new Date(value).getTime() - now;
  if (!Number.isFinite(difference)) return '—';
  const amount = Math.abs(difference);
  if (amount < 30000) return 'now';
  const divisor = amount < 3600000 ? 60000 : amount < 86400000 ? 3600000 : 86400000;
  const count = Math.max(1, Math.round(amount / divisor));
  const unit = divisor === 60000 ? 'minute' : divisor === 3600000 ? 'hour' : 'day';
  const duration = `${count} ${unit}${count === 1 ? '' : 's'}`;
  return difference > 0 ? `in ${duration}` : `${duration} ago`;
}
if (typeof module !== 'undefined') module.exports = {ageText};
