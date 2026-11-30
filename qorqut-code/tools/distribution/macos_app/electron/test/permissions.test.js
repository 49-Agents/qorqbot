'use strict';
const assert = require('node:assert/strict');
const { test } = require('node:test');
const { allowRequest, allowCheck, installPermissionHandlers } = require('../permissions');

const DASHBOARD = 'http://127.0.0.1:1049';

test('the dashboard may use the microphone for voice input', () => {
  const details = { requestingUrl: DASHBOARD + '/#/agents/ordubashy', mediaTypes: ['audio'] };
  assert.equal(allowRequest('media', details, DASHBOARD), true);
  assert.equal(allowCheck('media', DASHBOARD, { mediaType: 'audio' }, DASHBOARD), true);
});

test('the camera and the screen are refused even to the dashboard', () => {
  for (const mediaTypes of [['video'], ['audio', 'video'], [], undefined]) {
    assert.equal(allowRequest('media', { requestingUrl: DASHBOARD + '/', mediaTypes }, DASHBOARD), false, String(mediaTypes));
  }
  assert.equal(allowCheck('media', DASHBOARD, { mediaType: 'video' }, DASHBOARD), false);
  assert.equal(allowCheck('media', DASHBOARD, { mediaType: 'unknown' }, DASHBOARD), false);
  assert.equal(allowCheck('media', DASHBOARD, undefined, DASHBOARD), false);
});

test('the dashboard keeps its other permissions (notifications, clipboard)', () => {
  for (const permission of ['notifications', 'clipboard-sanitized-write', 'clipboard-read', 'fullscreen']) {
    assert.equal(allowRequest(permission, { requestingUrl: DASHBOARD + '/settings' }, DASHBOARD), true, permission);
    assert.equal(allowCheck(permission, DASHBOARD, {}, DASHBOARD), true, permission);
  }
});

test('other origins, local pages and a port the server does not use get nothing', () => {
  for (const url of ['https://example.com/', 'file:///Applications/Qorqbot.app/ui/status.html', 'http://127.0.0.1:1050/',
    'http://localhost:1049/', 'not a url', '']) {
    assert.equal(allowRequest('media', { requestingUrl: url, mediaTypes: ['audio'] }, DASHBOARD), false, url);
    assert.equal(allowRequest('notifications', { requestingUrl: url }, DASHBOARD), false, url);
    assert.equal(allowCheck('media', url, { mediaType: 'audio' }, DASHBOARD), false, url);
  }
});

test('before the server runs nothing is allowed', () => {
  assert.equal(allowRequest('media', { requestingUrl: DASHBOARD + '/', mediaTypes: ['audio'] }, null), false);
  assert.equal(allowCheck('notifications', DASHBOARD, {}, null), false);
});

test('the installed handlers read the dashboard origin each time', () => {
  const installed = {};
  const session = {
    setPermissionRequestHandler: (handler) => { installed.request = handler; },
    setPermissionCheckHandler: (handler) => { installed.check = handler; },
  };
  let origin = null;
  installPermissionHandlers(session, () => origin);
  const answers = [];
  installed.request(null, 'media', (granted) => answers.push(granted), { requestingUrl: DASHBOARD + '/', mediaTypes: ['audio'] });
  origin = DASHBOARD;
  installed.request(null, 'media', (granted) => answers.push(granted), { requestingUrl: DASHBOARD + '/', mediaTypes: ['audio'] });
  assert.deepEqual(answers, [false, true]);
  assert.equal(installed.check(null, 'media', DASHBOARD, { mediaType: 'audio' }), true);
});
