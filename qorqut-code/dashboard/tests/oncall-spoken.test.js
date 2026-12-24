const test = require('node:test');
const assert = require('node:assert');
const spoken = require('../js/oncall-spoken.js');

const says = pairs => pairs.forEach(([written, said]) => assert.strictEqual(spoken(written), said, written));

test('money keeps its amount and its currency', () => {
  says([
    ['The budget is $2.5M and we have spent $400k.', 'The budget is 2.5 million dollars and we have spent 400 thousand dollars.'],
    ['That costs €49.99 a month.', 'That costs 49 euros and 99 cents a month.'],
    ['Pay £1,200.00 or £1.01?', 'Pay 1,200 pounds or 1 pound and 1 penny?'],
  ]);
});

test('addresses, ids, numbers and file names are said piece by piece', () => {
  says([
    ['I will email jane.doe@example.com today.', 'I will email jane dot doe at example dot com today.'],
    ['From r.okafor@northwind.io.example.', 'From R dot okafor at northwind dot I O dot example.'],
    ['It is billing+eu@acme-robotics.co.uk.example.', 'It is billing plus E U at acme dash robotics dot co dot U K dot example.'],
    ['Their number is +1 (212) 555-0142.', 'Their number is plus 1, 2 1 2, 5 5 5, 0 1 4 2.'],
    ['Call 555-0199 and ask for Tom.', 'Call 5 5 5, 0 1 9 9 and ask for Tom.'],
    ['The service runs dev-1a2b3c4.', 'The service runs dev 1 A 2 B 3 C 4.'],
    ['The ticket is INV-2026-0417.', 'The ticket is I N V, 2 0 2 6, 0 4 1 7.'],
    ['It is at 192.168.1.20 on port 8080.', 'It is at 1 9 2 dot 1 6 8 dot 1 dot 2 0 on port 8080.'],
    ['README.md and config.json changed.', 'read me dot M D and config dot json changed.'],
    ['Ordubashy merged PR #101 into dev.', 'Ordubashy merged PR number one hundred and one into dev.'],
  ]);
});

test('dates, times, units and short forms', () => {
  says([
    ['On Dec 22, 2026 at 3:30 PM.', 'On December 22, 2026 at 3:30 PM.'],
    ['Leave on 2026-12-24, back by 1/15/2027.', 'Leave on December 24, 2026, back by January 15, 2027.'],
    ['Call before 9:00 a.m. on Tue.', 'Call before 9 AM on Tuesday.'],
    ['From 14:00 to 16:45, then 9:00 p.m.', 'From 14 hundred to 16:45, then 9 PM.'],
    ['It took 1h 20m, not 250 ms, e.g. 2x in Feb.', 'It took 1 hour 20 minutes, not 250 milliseconds, for example 2 times in February.'],
  // Jan, Jun and Mar are people too.
  ['Loop in Jan? Nothing since Mar, until Jun.', 'Loop in Jan? Nothing since Mar, until Jun.'],
  ['Due in Jan 2027 and since Mar 3.', 'Due in January 2027 and since March 3.'],
    ['~200 at -15%, rated 4.8/5, X & Y, approx. noon.', 'about 200 at minus 15%, rated 4.8 out of 5, X and Y, approximately noon.'],
  ]);
});

test('numbers the voice gets wrong are said in words, the same number', () => {
  says([
    ['Approve paying $199?', 'Approve paying one hundred and ninety-nine dollars?'],
    ['Pay $112.50, $2,178 or $150 million.', 'Pay one hundred and twelve dollars and 50 cents, two thousand one hundred and seventy-eight dollars or one hundred and fifty million dollars.'],
    ['There are 178 unread, up 115%, €168 due.', 'There are one hundred and seventy-eight unread, up one hundred and fifteen percent, one hundred and sixty-eight euros due.'],
    ['Signoff 7/10, 3/4 and #3.', 'Sign-off 7 slash 10, 3 slash 4 and number 3.'],
  ]);
});

test('amounts without commas, ranges and decimals', () => {
  says([
    ['Pay $1150, $12150 or €1150.', 'Pay one thousand one hundred and fifty dollars, twelve thousand one hundred and fifty dollars or one thousand one hundred and fifty euros.'],
    ['I found 1150 emails and 20150 lines.', 'I found one thousand one hundred and fifty emails and twenty thousand one hundred and fifty lines.'],
    ['Quotes of $150-200, $100-$150 and €40–50.', 'Quotes of one hundred and fifty to two hundred dollars, one hundred to one hundred and fifty dollars and 40 to 50 euros.'],
    ['A $1-2M round, $150k-200k each.', 'A 1 to 2 million dollars round, one hundred and fifty thousand to two hundred thousand dollars each.'],
    ['150-200 people, 10-15 days, 110-120%.', 'one hundred and fifty to two hundred people, 10 to 15 days, one hundred and ten to one hundred and twenty percent.'],
    ['It was 115.5 hours at 150.25.', 'It was one hundred and fifteen point five hours at one hundred and fifty point two five.'],
    ['Raise $115K or $150.5 million.', 'Raise one hundred and fifteen thousand dollars or one hundred and fifty point five million dollars.'],
  ]);
});

test('two decimals beginning with 1 are said digit by digit', () => {
  says([
    ['Pay $1.15M or $2.15 million.', 'Pay one point one five million dollars or two point one five million dollars.'],
    ['It grew 1.15% to 2.15GB, 0.12 more.', 'It grew one point one five percent to two point one five GB, zero point one two more.'],
  ]);
  for (const written of ['Pay $1.15 or $12.15.', 'Version 1.15, v1.15 and 1.15.2 at 0.125.']) assert.strictEqual(spoken(written), written);
});

test('what was heard right, and what could mean two things, stays as written', () => {
  for (const written of [
    'Approve paying $1,200 to Brightwater Labs?', 'The invoice from Halvorsen and Sons is $3,450.75.',
    'This goes to Dmitri Volkov, not Jan Kowalski.', 'I will message Jan now.', 'They sat in the sun on Saturday.',
    'Version 1.6.5 is live and v2.0 comes next.', 'About 40 to 50 on 1/2 and 12/31, 24/7.', 'Between 100-1500 users.',
    'Dr. Alvarez of St. Mary\'s Ltd. wants the Q3 report by EOD.', 'Node.js and PR 1042.', 'The order is 1234567 units.',
    'It is $1,200, not 100 or $3,450.75.', 'On 10-15 we ship; they won 150-200, score 10-15 hours, call 150-200 people.',
    'Order 1150, room 1150, port 11150, 1150px, the year 2150, v115.5 and version 115.5.',
  ]) assert.strictEqual(spoken(written), written);
});
