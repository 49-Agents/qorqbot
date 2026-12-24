// What On-call's voice is given to say. Some written forms come out wrong or are left out ("$2.5M", "@", "Dec 22"), so
// they are put into words here, sentence by sentence, after the markdown is gone. The chat keeps what was written.
// Only spelling changes: no amount, number, name or recipient may come out different, and a form that could mean two
// things is left as it is. Unit tested with `node --test dashboard/tests/oncall-spoken.test.js`.
const onCallSpoken = (() => {
  const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
  const MONTH = '(Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)';
  const fullMonth = short => MONTHS.find(month => month.startsWith(short.slice(0, 3)));
  const DAYS = {Mon: 'Monday', Tue: 'Tuesday', Tues: 'Tuesday', Wed: 'Wednesday', Thu: 'Thursday', Thur: 'Thursday',
    Thurs: 'Thursday', Fri: 'Friday', Sat: 'Saturday', Sun: 'Sunday'};
  const CURRENCIES = {'$': ['dollar', 'dollars', 'cent', 'cents'], '€': ['euro', 'euros', 'cent', 'cents'], '£': ['pound', 'pounds', 'penny', 'pence']};
  const SCALES = {k: 'thousand', K: 'thousand', m: 'million', M: 'million', b: 'billion', B: 'billion', bn: 'billion'};
  // Endings that are said letter by letter.
  const SPELLED = new Set(['md', 'js', 'py', 'sh', 'ts', 'io', 'ai', 'uk', 'eu', 'de', 'csv']);
  const letters = text => [...text.toUpperCase()].join(' ');
  const part = text => SPELLED.has(text.toLowerCase()) || /^\p{L}$/u.test(text) ? letters(text) : /^readme$/i.test(text) ? 'read me' : text;
  const MARKS = {'.': ' dot ', '+': ' plus ', '-': ' dash ', _: ' underscore '};
  const address = text => text.split(/([.+_-])/).map(piece => MARKS[piece] || part(piece)).join('');
  // Digits one by one, with a pause between the groups they were written in.
  const digits = text => (text.startsWith('+') ? 'plus ' : '') + text.split(/[^\d]+/).filter(Boolean).map(group => [...group].join(' ')).join(', ');

  // The voice loses part of "178" and reads "$199" as "$19.99". In words, with "and", it says them right.
  const ONES = ['', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten', 'eleven', 'twelve', 'thirteen',
    'fourteen', 'fifteen', 'sixteen', 'seventeen', 'eighteen', 'nineteen'];
  const TENS = ['', '', 'twenty', 'thirty', 'forty', 'fifty', 'sixty', 'seventy', 'eighty', 'ninety'];
  const under100 = n => n < 20 ? ONES[n] : TENS[Math.floor(n / 10)] + (n % 10 ? `-${ONES[n % 10]}` : '');
  const under1000 = n => [n >= 100 ? `${ONES[Math.floor(n / 100)]} hundred` : '', under100(n % 100)].filter(Boolean).join(' and ');
  // `groups` are the comma groups of a written number: at most four, billions first.
  const inWords = groups => groups.map((group, i) => +group ? `${under1000(+group)} ${['', 'thousand', 'million', 'billion'][groups.length - 1 - i]}`.trim() : '')
    .filter(Boolean).join(' ');
  const commas = digits => digits.replace(/\B(?=(\d{3})+$)/g, ',');
  // Whether a number, written with its commas, is one of those: a group from 101 to 199.
  const misread = whole => commas(whole.replace(/,/g, '')).split(',').some(group => +group > 100 && +group < 200);
  const DIGITS = ['zero', ...ONES.slice(1, 10)];
  // The number in words; decimals digit by digit.
  const number = (whole, decimals) => inWords(commas(whole.replace(/,/g, '')).split(','))
    + (decimals ? ` point ${[...decimals.slice(1)].map(digit => DIGITS[digit]).join(' ')}` : '');
  const tooLong = whole => whole.replace(/,/g, '').length > 12;
  function amount(all, sign, whole, decimals, scale, percent, at, text) {
    if (tooLong(whole) || !misread(whole)) return all;
    if (decimals && /\b(?:version|v)\s*$/i.test(text.slice(0, at))) return all;
    const cents = sign && !scale && decimals?.length === 3;
    const small = cents ? +decimals.slice(1) : 0;
    return number(whole, cents ? '' : decimals) + (scale || '') + (percent ? ' percent' : '') + (sign ? ` ${CURRENCIES[sign][1]}` : '')
      + (small ? ` and ${small} ${CURRENCIES[sign][small === 1 ? 2 : 3]}` : '');
  }
  // "1.15 million" comes out as "115 million": two decimals beginning with 1 are said digit by digit. Cents are said right.
  function teen(all, sign, whole, decimals, scale, percent, unit, at, text) {
    if (tooLong(whole) || misread(whole) || (sign && !scale) || /\b(?:version|v)\s*$/i.test(text.slice(0, at))) return all;
    const said = +whole.replace(/,/g, '') ? number(whole, decimals) : `zero${number('0', decimals)}`;
    return said + (scale || '') + (percent ? ' percent' : '') + (sign ? ` ${CURRENCIES[sign][1]}` : '') + (unit ? ' ' : '');
  }
  // A number without commas or a sign: 1100 to 1199, or five and more digits ending in 101 to 199. Not an id.
  const ID_BEFORE = /(?:#|\bno\.|\b(?:order|invoice|ticket|room|port)(?:\s+(?:number|no\.))?)\s*:?\s*$/i;
  function bare(all, whole, decimals, percent, at, text) {
    const last = +whole.slice(-3);
    const hit = whole.length === 4 ? +whole >= 1100 && +whole <= 1199 : last > 100 && last < 200;
    if (!hit || whole.startsWith('0') || ID_BEFORE.test(text.slice(0, at))) return all;
    return number(whole, decimals) + (percent ? ' percent' : '');
  }
  // "$150-200": "to", and the currency once. A range that does not go up stays.
  function priced(all, sign, from, fromScale, other, to, toScale) {
    const value = written => +written.replace(/,/g, '');
    const [first, second] = [fromScale, toScale].map(scale => scale ? SCALES[scale.trim()] || scale.trim() : '');
    if ((other && other !== sign) || (first && !second) || tooLong(from) || tooLong(to)) return all;
    if ((!first || first === second) && value(from) >= value(to)) return all;
    if (!first && !second && (from.includes('.') || to.includes('.'))) return all;
    const inText = misread(from.split('.')[0]) || misread(to.split('.')[0]);
    const say = written => inText ? number(written.split('.')[0], written.includes('.') ? `.${written.split('.')[1]}` : '') : written;
    return `${say(from)}${first ? ` ${first}` : ''} to ${say(to)}${second ? ` ${second}` : ''} ${CURRENCIES[sign][1]}`;
  }
  // "10-15 days". Only before a unit: a bare pair can be a date, a score, an id or part of a phone number.
  const NOT_A_RANGE = /\b(?:call|phone|dial|text|ext\.?|extension|number|no\.|score[ds]?|won|lost|beat|tied|order|invoice|ticket|room|port|flight)\s*:?\s*$/i;
  function counted(all, from, to, percent, at, text) {
    if (from.length !== to.length || +from >= +to || tooLong(to) || NOT_A_RANGE.test(text.slice(0, at))) return all;
    if (!misread(from) && !misread(to)) return `${from} to ${to}${percent || ''}`;
    return `${number(from)} to ${number(to)}${percent ? ' percent' : ''}`;
  }
  const FIGURE = String.raw`(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)`;
  const SCALE = String.raw`(\s?(?:bn|[kKmMbB])(?![\p{L}\p{N}])| (?:thousand|million|billion)\b)?`;
  const PRICED = new RegExp(String.raw`(?<![\w.,-])([$€£])\s?${FIGURE}${SCALE}\s?[-–]\s?([$€£])?\s?${FIGURE}${SCALE}(?![\w%]|[.,]\d|\s?[-–]\s?[$€£]?\d)`, 'gu');
  const UNITS = 'people|persons|users|customers|seats|days|hours|minutes|seconds|weeks|months|years|files|emails|messages|items|units|lines|pages|tests|times|tokens|dollars|euros|pounds|percent|milliseconds|megabytes|gigabytes|ms|min|KB|MB|GB';
  const COUNTED = new RegExp(String.raw`(?<![\w.,:\/$€£#+-]|\d )([1-9]\d*)\s?[-–]\s?([1-9]\d*)(?:(%)|(?=\s(?:${UNITS})\b))`, 'g');

  const RULES = [
    // "$1150" as "$1,150".
    [/([$€£]\s?)(\d{4,12})(?!\d)/g, (all, sign, whole) => misread(whole) ? sign + commas(whole) : all],
    // E-mail addresses, numeric addresses, file and site names.
    [/(?<![\w.+-])([\w.+-]*\w)@([\w-]+(?:\.[\w-]+)+)/g, (_, name, domain) => `${address(name)} at ${address(domain)}`],
    [/(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?!\w|\.\d)/g, ip => ip.split('.').map(group => [...group].join(' ')).join(' dot ')],
    [/(?<![\w@.-])([A-Za-z][\w-]*(?:\.[\w-]+)*)\.(md|json|js|py|txt|pdf|csv|html|yaml|yml|toml|css|sh|ts|com|io|org|net|ai|png|jpg|zip|docx|xlsx)(?!\w|\.\w)/g,
      (all, stem, end) => end === 'js' && /^(node|next|vue|three|d3)$/i.test(stem) ? all : `${stem.split('.').map(part).join(' dot ')} dot ${part(end)}`],
    // Ids: a commit, or a ticket like INV-2026-0417.
    [/(-?)(?<![\w.])(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])([0-9a-f]{7,40})(?!\w|\.\w)/g, (_, dash, id) => (dash ? ' ' : '') + letters(id)],
    [/(?<![\w-])([A-Z]{2,5})-(\d{3,}(?:-\d{2,})+)(?![\w-])/g, (_, name, number) => `${letters(name)}, ${digits(number)}`],
    // Phone numbers. A bare 555-0199 is one only where a call is spoken of: it can also be a range.
    [/(?<![\w+])\+\d[\d ()-]{6,}\d(?![\d%])/g, number => number.replace(/\D/g, '').length < 8 ? number : digits(number)],
    [/(?<![\w-])(?:\(\d{3}\) ?|\d{3}-)\d{3}-\d{4}(?![\w-])/g, digits],
    [/(\b(?:call|phone|dial|ring)\b[^.?!]{0,30}?)(?<![\w$€£.,-])(\d{3}-\d{4})(?![\w-]|[.,]\d)/gi, (_, before, number) => before + digits(number)],
    // Dates. 3/4 may be a day or a share, so only a date that can be read one way is spelled out.
    [/(?<![\w./-])(20\d\d)-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?![\w-]|\.\d)/g, (_, year, month, day) => `${MONTHS[month - 1]} ${+day}, ${year}`],
    [/(?<![\w./-])(0?[1-9]|1[0-2])\/(1[3-9]|2\d|3[01])\/(20\d\d)(?![\w/]|\.\d)/g, (_, month, day, year) => `${MONTHS[month - 1]} ${+day}, ${year}`],
    [new RegExp(`\\b${MONTH}\\b\\.?(?=\\s+\\d)`, 'g'), (_, month) => fullMonth(month)],
    [new RegExp(`(?<=\\d(?:st|nd|rd|th)?\\s)${MONTH}\\b`, 'g'), (_, month) => fullMonth(month)],
    // "Loop in Jan?": Jan, Jun and Mar are people too, so after these words they are months only before a number (above).
    [new RegExp(`(?<=\\b(?:in|since|until)\\s)(?!(?:Jan|Jun|Mar)\\b)${MONTH}\\b(?!['’\\p{L}]|\\s+\\p{Lu})`, 'gu'), (_, month) => fullMonth(month)],
    [/(?<=\b(?:on|by|before|after|next|this|last|every|until)\s)(Mon|Tues|Tue|Wed|Thurs|Thur|Thu|Fri|Sat|Sun)\b(?!['’])/g, day => DAYS[day]],
    // A full hour.
    [/(?<![\d:.])([01]?\d|2[0-3]):00(?![\d:])(?:\s?([ap])(?:\.m\.|m\b))?/gi, (all, hour, half, at, text) => {
      if (!half) return +hour === 0 ? all : +hour > 12 ? `${+hour} hundred` : `${+hour} o'clock`;
      const ends = all.endsWith('.') && /^(\s+\p{Lu}|\s*$)/u.test(text.slice(at + all.length));
      return `${+hour} ${half.toUpperCase()}M${ends ? '.' : ''}`;
    }],
    [/~\s?(?=[$€£]?\d)/g, 'about '],
    [PRICED, priced],
    // Money with a short scale, and euros and pounds.
    [/([$€£])\s?(\d[\d,]*(?:\.\d+)?)\s?(bn|[kKmMbB])(?![\p{L}\p{N}])/gu, (_, sign, amount, scale) => `${amount} ${SCALES[scale]} ${CURRENCIES[sign][1]}`],
    [/([€£])\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(?![\d\p{L}]|[.,]\d|\s?[-–]\s?[€£]?\d|\s(?:thousand|million|billion))/gu, (_, sign, whole, fraction) => {
      const [one, many, small, smalls] = CURRENCIES[sign];
      if (fraction && fraction.length !== 3) return `${whole}${fraction} ${many}`;
      const cents = fraction ? +fraction.slice(1) : 0;
      return `${whole} ${whole === '1' ? one : many}` + (cents ? ` and ${cents} ${cents === 1 ? small : smalls}` : '');
    }],
    // Signoff is heard as "sin off".
    [/\b([Ss])ignoff(s?)\b/g, '$1ign-off$2'],
    // Units and signs.
    [/(?<![\w.])(\d+)h ?(\d+)m(?![\p{L}\p{N}])/gu, (_, hours, minutes) => `${hours} hour${hours === '1' ? '' : 's'} ${minutes} minute${minutes === '1' ? '' : 's'}`],
    [/(\d[\d,.]*) ?ms(?![\p{L}\p{N}])/gu, (_, number) => `${number} millisecond${number === '1' ? '' : 's'}`],
    [/(\d)x(?![\p{L}\p{N}])/gu, '$1 times'],
    [/(?<=^|[\s(])(?<!\d\s)[-−](?=\d+(?:\.\d+)?%)/g, 'minus '],
    [/(?<![\w./])(\d+\.\d+)\/(5|10|100)(?![\w/]|\.\d)/g, '$1 out of $2'],
    [COUNTED, counted],
    [/(?<![\w.,:\/$€£#+-])(\d{4,12})(\.\d+)?(%)?(?![\w\/:]|[.,]\d|\s?[-–]\s?\d)/g, bare],
    // "3/4" loses its 4 and "7/10" comes out as "710". "1/2" is said right.
    [/(?<![\w./])(?!1\/2(?!\d))(\d)\/(\d{1,2})(?![\w/]|\.\d)/g, '$1 slash $2'],
    [/ ?#(?=\d)/g, (mark, at, text) => at ? ' number ' : 'number '],
    [/(?<=\s)&(?=\s)/g, 'and'],
    [/\be\.g\./g, 'for example'],
    [/\bi\.e\./g, 'that is'],
    [/\bapprox\./gi, 'approximately'],
    [/(?<![\w.,:\/-])([$€£])?(\d{1,3}(?:,\d{3})*)(\.1\d)(?![\d:\/]|[.,]\d)( (?:thousand|million|billion)\b)?(%)?(?=(\p{L})?)/gu, teen],
    // Last, so that the rules above see digits.
    [/(?<![\w.,:\/$€£-]|\d[–])([$€£])?(\d{1,3}(?:,\d{3})+|\d{3})(\.\d+)?( (?:thousand|million|billion))?(%)?(?![\w\/:]|[.,]\d|\s?[-–]\s?[$€£]?\d)/g,
      amount],
  ];

  return text => RULES.reduce((said, [pattern, with_]) => said.replace(pattern, with_), String(text ?? ''));
})();

if (typeof module !== 'undefined') module.exports = onCallSpoken;
