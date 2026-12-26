// Only spelling may change: never an amount, number, name or recipient; an ambiguous form stays as written.
const onCallSpoken = (() => {
  const list = words => words.split(' ');
  const MONTHS = list('January February March April May June July August September October November December');
  const DAYS = list('Monday Tuesday Wednesday Thursday Friday Saturday Sunday');
  const full = (names, short) => names.find(name => name.startsWith(short.slice(0, 3)));
  const CURRENCIES = {$: list('dollar dollars cent cents'), '€': list('euro euros cent cents'), '£': list('pound pounds penny pence')};
  const SCALES = {k: 'thousand', K: 'thousand', m: 'million', M: 'million', b: 'billion', B: 'billion', bn: 'billion'};
  const spaced = text => [...text].join(' '); const letters = text => spaced(text.toUpperCase());
  const part = text => /^(\p{L}|md|js|py|sh|ts|io|ai|uk|eu|de|csv)$/iu.test(text) ? letters(text) : /^readme$/i.test(text) ? 'read me' : text;
  const MARKS = {'.': ' dot ', '+': ' plus ', '-': ' dash ', _: ' underscore '};
  const address = text => text.split(/([.+_-])/).map(piece => MARKS[piece] || part(piece)).join('');
  const digits = text => (text.startsWith('+') ? 'plus ' : '') + text.split(/\D+/).filter(Boolean).map(spaced).join(', ');
  const count = (number, unit) => `${number} ${unit}${number === '1' ? '' : 's'}`;

  // The voice gets numbers from 101 to 199 wrong ("$199" as "$19.99"); in words, with "and", it says them right.
  const ONES = ['', ...list('one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen')];
  const TENS = ['', '', ...list('twenty thirty forty fifty sixty seventy eighty ninety')];
  const under100 = n => n < 20 ? ONES[n] : TENS[Math.floor(n / 10)] + (n % 10 ? `-${ONES[n % 10]}` : '');
  const under1000 = n => [n >= 100 ? `${ONES[Math.floor(n / 100)]} hundred` : '', under100(n % 100)].filter(Boolean).join(' and ');
  const plain = whole => whole.replace(/,/g, ''); const commas = whole => whole.replace(/\B(?=(\d{3})+$)/g, ',');
  const groups = whole => commas(plain(whole)).split(',');
  const misread = whole => groups(whole).some(group => +group > 100 && +group < 200);
  // `decimals` starts with its dot and is said digit by digit.
  const number = (whole, decimals) => groups(whole).map((group, i, all) =>
    +group ? `${under1000(+group)} ${['', 'thousand', 'million', 'billion'][all.length - 1 - i]}`.trim() : '').filter(Boolean).join(' ')
    + (decimals ? ` point ${[...decimals.slice(1)].map(digit => ONES[digit] || 'zero').join(' ')}` : '');
  const tooLong = whole => plain(whole).length > 12; const versioned = (text, at) => /\b(?:version|v)\s*$/i.test(text.slice(0, at));
  const suffix = (scale, percent, sign) => (scale || '') + (percent ? ' percent' : '') + (sign ? ` ${CURRENCIES[sign][1]}` : '');

  function amount(all, sign, whole, decimals, scale, percent, at, text) {
    if (tooLong(whole) || !misread(whole) || (decimals && versioned(text, at))) return all;
    const cents = sign && !scale && decimals?.length === 3, small = cents ? +decimals.slice(1) : 0;
    return number(whole, cents ? '' : decimals) + suffix(scale, percent, sign)
      + (small ? ` and ${small} ${CURRENCIES[sign][small === 1 ? 2 : 3]}` : '');
  }
  // "1.15 million" is heard as "115 million": decimals .10 to .19 are spelled, except plain cents.
  function teen(all, sign, whole, decimals, scale, percent, followed, at, text) {
    if (tooLong(whole) || misread(whole) || (sign && !scale) || versioned(text, at)) return all;
    return (+plain(whole) ? '' : 'zero') + number(whole, decimals) + suffix(scale, percent, sign) + (followed ? ' ' : '');
  }
  // Without comma or sign: 1100-1199, or 5+ digits ending in 101-199, unless it looks like an id.
  function bare(all, whole, decimals, percent, at, text) {
    const end = +whole.slice(-3); const hit = whole.length === 4 ? +whole >= 1100 && +whole <= 1199 : end > 100 && end < 200;
    const id = /(?:#|\bno\.|\b(?:order|invoice|ticket|room|port)(?:\s+(?:number|no\.))?)\s*:?\s*$/i;
    if (!hit || whole.startsWith('0') || id.test(text.slice(0, at))) return all;
    return number(whole, decimals) + suffix('', percent);
  }
  // "$150-200": "to", and the currency once; a range that does not go up stays.
  function priced(all, sign, from, fromScale, other, to, toScale) {
    const [first, second] = [fromScale, toScale].map(scale => SCALES[scale?.trim()] || scale?.trim() || '');
    if ((other && other !== sign) || (first && !second) || tooLong(from) || tooLong(to)) return all;
    if ((!first || first === second) && +plain(from) >= +plain(to)) return all;
    if (!first && !second && (from + to).includes('.')) return all;
    const spell = [from, to].some(value => misread(value.split('.')[0]));
    const say = (value, scale) => {
      const [whole, cents] = value.split('.');
      return (spell ? number(whole, cents && `.${cents}`) : value) + (scale && ` ${scale}`);
    };
    return `${say(from, first)} to ${say(to, second)} ${CURRENCIES[sign][1]}`;
  }
  // "10-15 days": only before a unit, as a bare pair can be a date, score, id or phone number.
  function counted(all, from, to, percent, at, text) {
    const other = /\b(?:call|phone|dial|text|ext\.?|extension|number|no\.|score[ds]?|won|lost|beat|tied|order|invoice|ticket|room|port|flight)\s*:?\s*$/i;
    if (from.length !== to.length || +from >= +to || tooLong(to) || other.test(text.slice(0, at))) return all;
    if (!misread(from) && !misread(to)) return `${from} to ${to}${percent || ''}`;
    return `${number(from)} to ${number(to)}` + suffix('', percent);
  }

  const FIGURE = String.raw`(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)`;
  const SCALE = String.raw`(\s?(?:bn|[kKmMbB])(?![\p{L}\p{N}])| (?:thousand|million|billion)\b)?`;
  const PRICED = new RegExp(String.raw`(?<![\w.,-])([$€£])\s?${FIGURE}${SCALE}\s?[-–]\s?([$€£])?\s?${FIGURE}${SCALE}(?![\w%]|[.,]\d|\s?[-–]\s?[$€£]?\d)`, 'gu');
  const UNITS = 'people|persons|users|customers|seats|days|hours|minutes|seconds|weeks|months|years|files|emails|messages|items|units|lines|pages|tests|times|tokens|dollars|euros|pounds|percent|milliseconds|megabytes|gigabytes|ms|min|KB|MB|GB';
  const COUNTED = new RegExp(String.raw`(?<![\w.,:\/$€£#+-]|\d )([1-9]\d*)\s?[-–]\s?([1-9]\d*)(?:(%)|(?=\s(?:${UNITS})\b))`, 'g');
  const MONTH = '(?:Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)';
  // A month before a number, after one, or after "in" (not Jan, Jun or Mar there: people have those names).
  const MONTH_WRITTEN = new RegExp(String.raw`\b${MONTH}\b\.?(?=\s+\d)|(?<=\d(?:st|nd|rd|th)?\s)${MONTH}\b|(?<=\b(?:in|since|until)\s)(?!(?:Jan|Jun|Mar)\b)${MONTH}\b(?!['’\p{L}]|\s+\p{Lu})`, 'gu');
  const date = (month, day, year) => `${MONTHS[month - 1]} ${+day}, ${year}`;

  // Order matters: later rules read what earlier ones wrote.
  const RULES = [
    [/([$€£]\s?)(\d{4,12})(?!\d)/g, (all, sign, whole) => misread(whole) ? sign + commas(whole) : all],
    [/(?<![\w.+-])([\w.+-]*\w)@([\w-]+(?:\.[\w-]+)+)/g, (_, name, domain) => `${address(name)} at ${address(domain)}`],
    [/(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?!\w|\.\d)/g, ip => ip.split('.').map(spaced).join(' dot ')],
    [/(?<![\w@.-])([A-Za-z][\w-]*(?:\.[\w-]+)*)\.(md|json|js|py|txt|pdf|csv|html|yaml|yml|toml|css|sh|ts|com|io|org|net|ai|png|jpg|zip|docx|xlsx)(?!\w|\.\w)/g,
      (all, stem, end) => end === 'js' && /^(node|next|vue|three|d3)$/i.test(stem) ? all : `${stem.split('.').map(part).join(' dot ')} dot ${part(end)}`],
    [/(-?)(?<![\w.])(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])([0-9a-f]{7,40})(?!\w|\.\w)/g, (_, dash, id) => (dash ? ' ' : '') + letters(id)],
    [/(?<![\w-])([A-Z]{2,5})-(\d{3,}(?:-\d{2,})+)(?![\w-])/g, (_, name, serial) => `${letters(name)}, ${digits(serial)}`],
    [/(?<![\w+])\+\d[\d ()-]{6,}\d(?![\d%])/g, phone => phone.replace(/\D/g, '').length < 8 ? phone : digits(phone)],
    [/(?<![\w-])(?:\(\d{3}\) ?|\d{3}-)\d{3}-\d{4}(?![\w-])/g, digits],
    // a bare 555-0199 can be a range unless a call is spoken of
    [/(\b(?:call|phone|dial|ring)\b[^.?!]{0,30}?)(?<![\w$€£.,-])(\d{3}-\d{4})(?![\w-]|[.,]\d)/gi, (_, before, phone) => before + digits(phone)],
    [/(?<![\w./-])(20\d\d)-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?![\w-]|\.\d)/g, (_, year, month, day) => date(month, day, year)],
    // 3/4 may be a day or a share, so only a day above 12 makes a date
    [/(?<![\w./-])(0?[1-9]|1[0-2])\/(1[3-9]|2\d|3[01])\/(20\d\d)(?![\w/]|\.\d)/g, (_, month, day, year) => date(month, day, year)],
    [MONTH_WRITTEN, month => full(MONTHS, month)],
    [/(?<=\b(?:on|by|before|after|next|this|last|every|until)\s)(Mon|Tues|Tue|Wed|Thurs|Thur|Thu|Fri|Sat|Sun)\b(?!['’])/g, day => full(DAYS, day)],
    [/(?<![\d:.])([01]?\d|2[0-3]):00(?![\d:])(?:\s?([ap])(?:\.m\.|m\b))?/gi, (all, hour, half, at, text) => {
      if (!half) return +hour === 0 ? all : +hour > 12 ? `${+hour} hundred` : `${+hour} o'clock`;
      const stop = all.endsWith('.') && /^(\s+\p{Lu}|\s*$)/u.test(text.slice(at + all.length));
      return `${+hour} ${half.toUpperCase()}M${stop ? '.' : ''}`;
    }],
    [/~\s?(?=[$€£]?\d)/g, 'about '],
    [PRICED, priced],
    [/([$€£])\s?(\d[\d,]*(?:\.\d+)?)\s?(bn|[kKmMbB])(?![\p{L}\p{N}])/gu, (_, sign, figure, scale) => `${figure} ${SCALES[scale]} ${CURRENCIES[sign][1]}`],
    [/([€£])\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(?![\d\p{L}]|[.,]\d|\s?[-–]\s?[€£]?\d|\s(?:thousand|million|billion))/gu, (_, sign, whole, fraction) => {
      const [one, many, small, smalls] = CURRENCIES[sign];
      if (fraction && fraction.length !== 3) return `${whole}${fraction} ${many}`; const cents = +(fraction?.slice(1) || 0);
      return `${whole} ${whole === '1' ? one : many}` + (cents ? ` and ${cents} ${cents === 1 ? small : smalls}` : '');
    }],
    [/\b([Ss])ignoff(s?)\b/g, '$1ign-off$2'], // else heard as "sin off"
    [/(?<![\w.])(\d+)h ?(\d+)m(?![\p{L}\p{N}])/gu, (_, hours, minutes) => `${count(hours, 'hour')} ${count(minutes, 'minute')}`],
    [/(\d[\d,.]*) ?ms(?![\p{L}\p{N}])/gu, (_, figure) => count(figure, 'millisecond')],
    [/(\d)x(?![\p{L}\p{N}])/gu, '$1 times'],
    [/(?<=^|[\s(])(?<!\d\s)[-−](?=\d+(?:\.\d+)?%)/g, 'minus '],
    [/(?<![\w./])(\d+\.\d+)\/(5|10|100)(?![\w/]|\.\d)/g, '$1 out of $2'],
    [COUNTED, counted],
    [/(?<![\w.,:\/$€£#+-])(\d{4,12})(\.\d+)?(%)?(?![\w\/:]|[.,]\d|\s?[-–]\s?\d)/g, bare],
    [/(?<![\w./])(?!1\/2(?!\d))(\d)\/(\d{1,2})(?![\w/]|\.\d)/g, '$1 slash $2'], // "1/2" alone is said right
    [/ ?#(?=\d)/g, (_, at) => at ? ' number ' : 'number '],
    [/(?<=\s)&(?=\s)/g, 'and'],
    [/\be\.g\./g, 'for example'],
    [/\bi\.e\./g, 'that is'],
    [/\bapprox\./gi, 'approximately'],
    [/(?<![\w.,:\/-])([$€£])?(\d{1,3}(?:,\d{3})*)(\.1\d)(?![\d:\/]|[.,]\d)( (?:thousand|million|billion)\b)?(%)?(?=(\p{L})?)/gu, teen],
    // last, so that the rules above see digits
    [/(?<![\w.,:\/$€£-]|\d[–])([$€£])?(\d{1,3}(?:,\d{3})+|\d{3})(\.\d+)?( (?:thousand|million|billion))?(%)?(?![\w\/:]|[.,]\d|\s?[-–]\s?[$€£]?\d)/g, amount],
  ];

  return text => RULES.reduce((said, [pattern, replacement]) => said.replace(pattern, replacement), String(text ?? ''));
})();
if (typeof module !== 'undefined') module.exports = onCallSpoken;
